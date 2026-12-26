#!/usr/bin/env python3
"""Production deployment of Vairas on one Azure VM (Docker Compose).

Runs on the VM as root. Secrets come from Azure Key Vault through the VM's system-assigned managed identity; nothing
secret is stored in this repository. The topology mirrors Backend/local/stack.py: every API container shares one network
namespace and calls its owners on https://localhost:<port> with an internal CA, while Caddy terminates public TLS
(Let's Encrypt) for the VM's DNS name and forwards /api/* to the Gateway and everything else to the Frontend.

Commands:
  up                 clone/update sources, render config, provision databases, run migrations, start the stack
  operator <email>   record the registered platform operator (by login email) and import the verified reference data
  status             show container state and readiness
"""
from pathlib import Path
import base64, json, os, re, shutil, subprocess, sys, time, urllib.parse, urllib.request, uuid

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
SETTINGS = json.loads((HERE / 'settings.json').read_text(encoding='utf-8'))
BASE = Path(os.environ.get('VAIRAS_HOME', '/opt/vairas'))
SRC, STATE = BASE / 'src', BASE / 'state'
DOMAIN = SETTINGS['domain']
ORIGIN = f'https://{DOMAIN}'

SERVICES = [  # (repo suffix, compose name, port, connection-string key, role prefix, image)
    ('Authentication', 'authentication', 7100, 'Authentication', 'v_authentication', 'vairas-authentication'),
    ('UserManagement', 'user-management', 7001, 'UserManagement', 'v_user_management', 'vairas-user-management'),
    ('SchoolManagement', 'school-management', 7200, 'SchoolManagement', 'v_school_management', 'vairas-school-management'),
    ('Scheduling', 'scheduling', 7300, 'Scheduling', 'v_scheduling', 'vairas-scheduling'),
    ('VehicleManagement', 'vehicle-management', 7400, 'VehicleManagement', 'v_vehicle_management', 'vairas-vehicle-management'),
    ('LearningTracking', 'learning-tracking', 7500, 'LearningTracking', 'v_learning_tracking', 'vairas-learning-tracking'),
    ('Notifications', 'notifications', 7600, 'Notifications', 'v_notifications', 'vairas-notifications'),
    ('DocumentManagement', 'document-management', 7700, 'DocumentManagement', 'v_document_management', 'vairas-document-management'),
    ('ChatBackend', 'chat', 7800, 'Chat', 'vairas_chat', 'vairas-chat'),
    ('McpServer', 'mcp', 7900, None, None, 'vairas-mcp'),
    ('Gateway', 'gateway', 7000, None, None, 'vairas-gateway')]
DB_SERVICES = [s for s in SERVICES if s[3]]


def log(message):
    print(time.strftime('%H:%M:%S'), message, flush=True)


def run(args, **kwargs):
    kwargs.setdefault('check', True)
    return subprocess.run([str(a) for a in args], **kwargs)


def save(path, value, mode=0o600):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2) + '\n', encoding='utf-8')
    path.chmod(mode)


# ---------------------------------------------------------------- Key Vault through the managed identity (IMDS)
def vault_token():
    url = 'http://169.254.169.254/metadata/identity/oauth2/token?api-version=2018-02-01&resource=' + urllib.parse.quote('https://vault.azure.net')
    with urllib.request.urlopen(urllib.request.Request(url, headers={'Metadata': 'true'}), timeout=10) as r:
        return json.load(r)['access_token']


def secret(name, token=None):
    token = token or vault_token()
    url = f"https://{SETTINGS['keyVault']}.vault.azure.net/secrets/{name}?api-version=7.4"
    with urllib.request.urlopen(urllib.request.Request(url, headers={'Authorization': 'Bearer ' + token}), timeout=15) as r:
        return json.load(r)['value']


def load_secrets():
    token = vault_token(); names = SETTINGS['secrets']
    values = {key: secret(name, token) for key, name in names.items() if key != 'generated'}
    generated = json.loads(secret(names['generated'], token))
    return values, generated


# ---------------------------------------------------------------- sources
def sources():
    SRC.mkdir(parents=True, exist_ok=True)
    for repo in [s[0] for s in SERVICES]:
        target = SRC / f'Vairas.{repo}'
        url = f"https://github.com/{SETTINGS['githubOrg']}/Vairas.{repo}.git"
        if (target / '.git').exists():
            run(['git', '-C', target, 'fetch', '-q', '--depth', '1', 'origin', 'main'])
            run(['git', '-C', target, 'reset', '-q', '--hard', 'FETCH_HEAD'])
        else:
            run(['git', 'clone', '-q', '--depth', '1', url, target])
    log('sources updated')


# ---------------------------------------------------------------- certificates and credentials on disk
def materialize(generated):
    tls, signing = STATE / 'tls', STATE / 'signing'
    tls.mkdir(parents=True, exist_ok=True); signing.mkdir(parents=True, exist_ok=True)
    (tls / 'localhost.crt').write_bytes(base64.b64decode(generated['tlsCrt']))
    (tls / 'localhost.pfx').write_bytes(base64.b64decode(generated['tlsPfx']))
    (signing / 'auth.pfx').write_bytes(base64.b64decode(generated['signingPfx']))
    # .NET on Linux reads SSL_CERT_FILE instead of the system store, so the file must hold the public roots
    # (Azure PostgreSQL, Service Bus, Blob, OpenAI, Gmail) plus the internal CA of the service mesh.
    bundle = Path('/etc/ssl/certs/ca-certificates.crt').read_text(encoding='utf-8') + '\n' + (tls / 'localhost.crt').read_text(encoding='utf-8')
    (tls / 'ca-bundle.crt').write_text(bundle, encoding='utf-8')
    for path in [tls / 'localhost.pfx', tls / 'localhost.crt', tls / 'ca-bundle.crt', signing / 'auth.pfx']:
        path.chmod(0o644)  # read by the nonroot container user; the state directory itself is root-only


# ---------------------------------------------------------------- PostgreSQL (Azure Flexible Server)
def psql(database, user, password, script=None, query=None):
    # The password travels only through the environment, so it never appears in a command line, log or traceback.
    dsn = f"host={SETTINGS['postgres']['host']} port=5432 dbname={database} user={user} sslmode=require"
    args = ['docker', 'run', '--rm', '-i', '-e', 'PGPASSWORD', 'postgres:17', 'psql', dsn, '-X', '-q', '-v', 'ON_ERROR_STOP=1']
    env = {**os.environ, 'PGPASSWORD': password}
    try:
        if query is not None:
            return run(args + ['-tA', '-c', query], capture_output=True, text=True, env=env).stdout.strip()
        return run(args + ['-f', '-'], input=script, text=True, stdout=subprocess.DEVNULL, env=env)
    except subprocess.CalledProcessError as error:
        raise SystemExit(f'psql failed on {database} as {user} (exit {error.returncode}): {(error.stderr or "").strip()[-800:]}') from None


def connection(database, role, generated):
    pool = SETTINGS['postgres']['maxPoolSize']
    return (f"Host={SETTINGS['postgres']['host']};Database={database};Username={role};Password={generated['roles'][role]};"
            f"SSL Mode=VerifyFull;Maximum Pool Size={pool};Connection Idle Lifetime=60")


def roles_of(repo, name, prefix):
    bootstrap = SRC / f'Vairas.{repo}' / 'database/bootstrap-roles.sql'
    roles = set(re.findall(r'CREATE ROLE\s+(\w+)', bootstrap.read_text(encoding='utf-8-sig'))) if bootstrap.exists() else \
        {prefix + '_migration', prefix + '_runtime', prefix + ('_operator' if name == 'chat' else '_worker')}
    if name in ('learning-tracking', 'school-management', 'document-management'):
        roles.add(prefix + '_delivery')
    return sorted(roles)


def ef_script(repo, name):
    out = STATE / 'ef'; out.mkdir(exist_ok=True)
    # Services are being renamed from the misspelled '.Persistance' project to '.Persistence'; accept both.
    project = next(n for n in (f'Vairas.{repo}.Persistence', f'Vairas.{repo}.Persistance') if (SRC / f'Vairas.{repo}' / n).is_dir())
    run(['docker', 'run', '--rm', '-v', f'{SRC / ("Vairas." + repo)}:/src', '-v', f'{out}:/out', '-v', 'vairas-nuget:/root/.nuget/packages', '-w', '/src',
         '-e', 'DOTNET_CLI_TELEMETRY_OPTOUT=1', '-e', 'DOTNET_NOLOGO=1', 'mcr.microsoft.com/dotnet/sdk:10.0', 'sh', '-ec',
         f'dotnet tool restore >/dev/null && dotnet restore {project} >/dev/null && '
         f'dotnet ef migrations script --idempotent --project {project} --startup-project {project} --output /out/{name}.sql >/dev/null'])
    return (out / f'{name}.sql').read_text(encoding='utf-8-sig')


def provision_databases(values, generated):
    admin, admin_password = SETTINGS['postgres']['adminUser'], values['postgresAdminPassword']
    for repo, name, port, dbkey, prefix, image in DB_SERVICES:
        db = 'vairas_' + name.replace('-', '_')
        for role in roles_of(repo, name, prefix):
            password = generated['roles'][role]
            psql('postgres', admin, admin_password, script=(
                f"DO $$ BEGIN IF NOT EXISTS(SELECT FROM pg_roles WHERE rolname='{role}') THEN "
                f"CREATE ROLE {role} LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS NOINHERIT; END IF; END $$;\n"
                f"ALTER ROLE {role} PASSWORD '{password}';\n"
                # Azure admin is not a superuser: it needs SET on the owner role to create a database owned by it.
                f"GRANT {role} TO {admin} WITH INHERIT FALSE, SET TRUE;\n"))
        migration = prefix + '_migration'
        if psql('postgres', admin, admin_password, query=f"SELECT count(*) FROM pg_database WHERE datname='{db}'") == '0':
            psql('postgres', admin, admin_password, script=f'CREATE DATABASE {db} OWNER {migration};\n')
            log(f'created database {db}')
        marker = STATE / f'{name}.initialized'
        mpw = generated['roles'][migration]
        if not marker.exists():
            prepare = SRC / f'Vairas.{repo}' / 'database/prepare-schema.sql'
            # On Azure the public schema of a new database belongs to azure_pg_admin, so the server administrator
            # (a member of it, holding SET on the migration role) transfers it, as the file header prescribes.
            psql(db, admin, admin_password, script=prepare.read_text(encoding='utf-8-sig') if prepare.exists() else
                 f'ALTER SCHEMA public OWNER TO {migration}; REVOKE ALL ON SCHEMA public FROM PUBLIC;\n')
        if name == 'chat':
            container_command('chat', ['--initialize'], {'VAIRAS_CHAT_MIGRATION_CONNECTION': connection(db, migration, generated)})
        elif name == 'notifications':
            container_command('notifications', ['--migrate'], {'VAIRAS_MIGRATION_CONNECTION': connection(db, migration, generated)})
        else:
            psql(db, migration, mpw, script=ef_script(repo, name))
        base = SRC / f'Vairas.{repo}'
        if not marker.exists():
            files = {'user-management': ['database-roles.sql'], 'scheduling': ['database-roles.sql', 'reliability-grants.sql', 'review-grants.sql'],
                     'school-management': ['runtime-grants.sql', 'review-grants.sql'], 'learning-tracking': ['canonical-roles.sql', 'reliability-grants.sql'],
                     'chat': [], 'notifications': ['runtime-grants.sql']}.get(name, ['runtime-grants.sql'])
            for filename in files:
                # Document Management keeps its grants next to the migrations; the project was renamed from '.Persistance'.
                grants = next((base / n for n in ('Vairas.DocumentManagement.Persistence', 'Vairas.DocumentManagement.Persistance') if (base / n).is_dir()), base)
                file = grants / 'Migrations/Sql/runtime-grants.sql' if name == 'document-management' else base / 'database' / filename
                psql(db, migration, mpw, script='BEGIN;\n' + file.read_text(encoding='utf-8-sig') + '\nCOMMIT;\n')
            marker.write_text('initialized', encoding='ascii')
        else:  # re-runnable grant files after schema changes (as in stack.py)
            for filename in {'authentication': ['runtime-grants.sql'], 'scheduling': ['review-grants.sql'], 'school-management': ['review-grants.sql'],
                             'learning-tracking': ['upgrade-grants.sql']}.get(name, []):
                psql(db, migration, mpw, script='BEGIN;\n' + (base / 'database' / filename).read_text(encoding='utf-8-sig') + '\nCOMMIT;\n')
        if name == 'notifications':
            psql(db, migration, mpw, script='BEGIN;\n' + (base / 'database/worker-grants.sql').read_text(encoding='utf-8-sig') + '\nCOMMIT;\n')
        if name == 'school-management' and psql(db, migration, mpw, query="SELECT count(*) FROM pg_policies WHERE policyname='learning_delivery'") == '0':
            psql(db, migration, mpw, script=(base / 'database/learning-delivery.sql').read_text(encoding='utf-8-sig'))
        if name == 'school-management':
            existing = set(psql(db, migration, mpw, query='SELECT school_id FROM school').split())
            for school in SETTINGS['schools']:
                if school['id'] in existing: continue
                psql(db, migration, mpw, script=f"\\set school_id '{school['id']}'\n\\set school_name '{school['name']}'\n" +
                     (base / 'database/provision-school.sql').read_text(encoding='utf-8-sig'))
                log('school tenant provisioned: ' + school['name'])
        if name == 'chat':
            model = SETTINGS['model']
            container_command('chat', ['--initialize', '--register-model'], {
                'VAIRAS_CHAT_MIGRATION_CONNECTION': connection(db, migration, generated), 'Store__DeploymentId': model['deploymentId'],
                'Model__Deployment': model['deployment'], 'Model__Region': model['region'], 'Model__Name': model['name'], 'Model__Version': model['version']})
            psql(db, migration, mpw, script=f"UPDATE ai_model_deployment SET enabled=true WHERE id='{model['deploymentId']}';\n")
        log(f'database {db} ready')


# ---------------------------------------------------------------- per-school reference data
def school_uuid(school_id, value):
    """Stable per-school copy of an identifier from the reference files; the first school keeps the published values."""
    return value if school_id == SETTINGS['schools'][0]['id'] else str(uuid.uuid5(uuid.UUID(school_id), value))


def checklist_policies(operator_user_id):
    """The verified journal checklist (VMTA) for every provisioned school, each with its own version identifier."""
    template = json.loads((REPO / 'reference-data/learning-checklist-lt-b.json').read_text(encoding='utf-8'))['Policies']
    result = []
    for school in SETTINGS['schools']:
        for policy in template:
            policy = json.loads(json.dumps(policy).replace('${SCHOOL_ID}', school['id']).replace('${OPERATOR_USER_ID}', operator_user_id))
            policy['VersionId'] = school_uuid(school['id'], policy['VersionId'])
            result.append(policy)
    return result


# ---------------------------------------------------------------- configuration (appsettings.Production.json)
def default_scope(repo):
    folder = SRC / f'Vairas.{repo}' / f'Vairas.{repo}'
    files = [*(folder / 'Configuration' / 'Options').glob('*.cs'), *(folder / 'Integrations').glob('*.cs')]
    match = re.search(r'string Scope\s*\{[^}]+\}\s*=\s*"([^"]+)"', '\n'.join(p.read_text(encoding='utf-8-sig') for p in files))
    return match.group(1) if match else 'identity.validate'


def render(values, generated, operator):
    bus = values['serviceBusConnectionString']
    config, scopes = {}, {}
    for repo, name, port, dbkey, prefix, image in SERVICES:
        cfg = json.loads((SRC / f'Vairas.{repo}' / f'Vairas.{repo}' / 'appsettings.json').read_text(encoding='utf-8-sig'))
        dep = cfg.setdefault('Dependencies', {}) if dbkey or name == 'mcp' else {}
        if name == 'gateway':
            g = cfg.setdefault('Gateway', {})
            # Chat and MCP call the Gateway over loopback without X-Forwarded-For; Caddy is the only trusted proxy and
            # forwards the real client address for every browser request.
            g.update(WorkloadAddresses=['127.0.0.1', '::1'], TrustedProxies=['127.0.0.1'], ForwardedHosts=[DOMAIN, 'localhost'], BrowserOrigins=[ORIGIN])
        if name not in ('authentication', 'gateway'):
            dep.update(AuthBaseUrl='https://localhost:7100/', UserManagementBaseUrl='https://localhost:7001/', SchoolBaseUrl='https://localhost:7200/',
                       SchedulingBaseUrl='https://localhost:7300/', LearningBaseUrl='https://localhost:7500/')
            scope = dep.get('Scope') or default_scope(repo)
            if name == 'school-management': scope += ' scheduling.school-gate learning.programmes.read'
            scope = scope.replace('vehicle.eligibility.read', 'vehicles.eligibility.read').replace('scheduling.vehicle-blocks.write', 'scheduling.vehicle-gate')
            scopes[name] = scope.split()
            dep.update(ClientId='mcp-server' if name == 'mcp' else 'chat-backend' if name == 'chat' else name,
                       ClientSecret=generated['workload'][name], Scope=scope)
        cfg['AllowedHosts'] = f'localhost;{DOMAIN}' if name == 'gateway' else 'localhost'
        cfg['Kestrel'] = {'Endpoints': {'Https': {'Url': f'https://0.0.0.0:{port}', 'Certificate': {'Path': '/local/localhost.pfx', 'Password': generated['certificatePassword']}}}}
        if dbkey:
            db = 'vairas_' + name.replace('-', '_')
            cs = cfg.setdefault('ConnectionStrings', {})
            cs[dbkey] = connection(db, prefix + '_runtime', generated)
            if name == 'scheduling':
                cs['ReservationAuthority'] = connection(db, prefix + '_reservation_authority', generated)
                cs['Outbox'] = connection(db, prefix + '_outbox', generated)
            if name in ('learning-tracking', 'document-management'): cs['Delivery'] = connection(db, prefix + '_delivery', generated)
            if name == 'school-management': cs['LearningDelivery'] = connection(db, prefix + '_delivery', generated)
            if name == 'notifications': cs['Delivery'] = connection(db, prefix + '_worker', generated)
        if name == 'authentication':
            smtp = SETTINGS['smtp']
            cfg['Smtp'] = {'Host': smtp['host'], 'Port': smtp['port'], 'Security': smtp['security'], 'Sender': smtp['user'], 'Username': smtp['user'],
                           'Password': values['smtpPassword'], 'ChallengePage': ORIGIN + '/challenge', 'WorkerEnabled': True}
            cfg['Protection'] = {'KeyRingPath': '/keys', 'CertificatePath': '/local/localhost.pfx', 'CertificatePassword': generated['certificatePassword']}
            cfg['Authentication'].update(SigningCertificatePath='/signing/auth.pfx', SigningCertificatePassword=generated['certificatePassword'], BrowserOrigins=[ORIGIN])
        if name == 'user-management':
            cfg['Outbox'].update(Enabled=True, ConnectionString=bus)
            if operator: cfg['ProfileAccess']['PlatformOperatorIdentityIds'] = [operator['identityId']]
        if name == 'school-management':
            cfg['SchedulingDependency'] = {'Enabled': True, 'BaseUrl': 'https://localhost:7300/', 'LearningBaseUrl': 'https://localhost:7500/'}
            cfg['Inbox'] = {'Enabled': True, 'ConnectionString': bus}
            cfg['LearningServiceBus'] = {'Enabled': True, 'ConnectionString': bus, 'TopicName': 'vairas.school.events.v1'}
            if operator: cfg['Access']['PlatformOperatorUserIds'] = [operator['userId']]
        if name == 'scheduling':
            dep.update(VehicleBaseUrl='https://localhost:7400/', ChatBaseUrl='https://localhost:7800/', LearningBaseUrl='https://localhost:7500/')
            cfg['Outbox'].update(Enabled=True, ConnectionString=bus)
            cfg['Inbox'] = {'Enabled': True, 'ConnectionString': bus}
        if name == 'vehicle-management':
            cfg['Catalogue'] = {'Path': '/reference/vehicle-categories-lt.json'}
            cfg['Scheduling'] = {'Enabled': True}
            cfg['Workers'].update(Enabled=True, OutboxEnabled=True, ConnectionString=bus)
            dep['SchedulingBaseUrl'] = 'https://localhost:7300/'
        if name == 'learning-tracking':
            cfg['ServiceBus'].update(Enabled=True, ConnectionString=bus)
            cfg['Reconciliation']['Enabled'] = True
            if operator:
                cfg['Checklist'] = {'SyntheticMode': False, 'Policies': checklist_policies(operator['userId'])}
        if name == 'notifications':
            # External e-mail delivery (Gmail API) is switched off; in-app notifications stay available.
            cfg['ServiceBus'].update(Enabled=True, ConnectionString=bus)
            cfg['Delivery'].update(Enabled=False, ApplicationOrigin=ORIGIN)
        if name == 'document-management':
            cfg['Documents'].update(WorkersEnabled=True, PublicOrigin=ORIGIN)
            cfg['Blob'] = {'ServiceUri': SETTINGS['blobServiceUri'], 'Container': 'documents'}
            cfg['Scanner'].update(Host='clamav', Port=3310)
            cfg['ServiceBus'].update(Enabled=True, ConnectionString=bus)
        if name == 'chat':
            model = SETTINGS['model']
            cfg['Mcp']['Enabled'] = True
            cfg['Chat'].update(BrowserOrigins=[ORIGIN], ConfirmedLessonActionsEnabled=True)
            cfg['Store'] = {'DeploymentId': model['deploymentId']}
            # Managed identity (no ApiKey): the VM identity holds "Cognitive Services OpenAI User" on the resource.
            cfg['Model'] = {'Enabled': True, 'Endpoint': model['endpoint'], 'Deployment': model['deployment'], 'Region': model['region'],
                            'AllowSyntheticCloud': True, 'RealPersonalDataEnabled': False}
        if name == 'mcp':
            cfg['Mcp']['ConfirmedLessonActionsEnabled'] = True
        config[name] = cfg
    # Confirmed lesson actions (US-019) and the extra scopes they need, as in the local end-to-end profile.
    scopes['chat'].append('mcp.lesson-actions.reconcile'); scopes['mcp'].append('scheduling.lesson-actions.reconcile')
    scopes['scheduling'].append('chat.lesson-actions.authorize')
    config['scheduling']['Dependencies']['Scope'] = ' '.join(scopes['scheduling'])
    scopes['school-management'].append('profiles.names.read')
    auth = config['authentication']['Authentication']
    source = (SRC / 'Vairas.Authentication/Vairas.Authentication/Configuration/Options/AuthOptions.cs').read_text(encoding='utf-8-sig')
    audience = dict(re.findall(r'\["([\w.:-]+)"\]\s*=\s*\["([^"]+)"\]', source))
    for name, values_ in scopes.items():
        client = config[name]['Dependencies']['ClientId']
        for receiver, cfg in config.items():
            if receiver != 'authentication': cfg.setdefault('Authentication', {}).setdefault('WorkloadClients', {})[client] = values_
    clients = {}
    for name, values_ in scopes.items():
        client = config[name]['Dependencies']['ClientId']
        digest = run(['docker', 'run', '--rm', '-i', image_of('authentication'), 'hash-secret'], input=generated['workload'][name] + '\n',
                     text=True, capture_output=True).stdout.strip()
        clients[client] = {'SecretHash': digest, 'Scopes': values_, 'AllowTokenExchange': client in ('chat-backend', 'mcp-server')}
    auth['WorkloadClients'] = clients; auth['ScopeAudiences'] = {k: [v] for k, v in audience.items()}
    auth['Delegation'] = {'Enabled': True, 'ConfirmedLessonActionsEnabled': True}
    for name, cfg in config.items():
        save(STATE / 'config' / f'{name}.json', cfg, 0o644)
    log('configuration rendered')


# ---------------------------------------------------------------- compose
def image_of(name):
    image = next(s[5] for s in SERVICES if s[1] == name) if name != 'frontend' else 'vairas-frontend'
    return f"{SETTINGS['registry']}/{image}:{SETTINGS['imageTag']}"


def compose_file(values):
    common_env = {'ASPNETCORE_ENVIRONMENT': 'Production', 'ASPNETCORE_HTTP_PORTS': '', 'SSL_CERT_FILE': '/local/ca-bundle.crt',
                  'OTEL_EXPORTER_OTLP_ENDPOINT': 'http://localhost:4317', 'OTEL_EXPORTER_OTLP_PROTOCOL': 'grpc'}
    services = {
        # Owns the shared network namespace; only Caddy's ports 80/443 are published on the VM.
        'mesh': {'image': 'busybox:1.37', 'command': ['sleep', 'infinity'], 'restart': 'unless-stopped', 'ports': ['80:80', '443:443', '443:443/udp']},
        'caddy': {'image': 'caddy:2.8', 'network_mode': 'service:mesh', 'depends_on': ['mesh'], 'restart': 'unless-stopped',
                  'environment': {'VAIRAS_DOMAIN': DOMAIN, 'ACME_EMAIL': SETTINGS['acmeEmail']},
                  'volumes': [f'{REPO / "deploy/Caddyfile"}:/etc/caddy/Caddyfile:ro', f'{STATE / "tls"}:/local:ro', 'caddy-data:/data', 'caddy-config:/config']},
        'frontend': {'image': image_of('frontend'), 'network_mode': 'service:mesh', 'depends_on': ['mesh'], 'restart': 'unless-stopped',
                     'environment': {'GATEWAY_URL': 'https://localhost:7000'}},
        'otel-collector': {'image': 'otel/opentelemetry-collector-contrib:0.111.0', 'network_mode': 'service:mesh', 'depends_on': ['mesh'], 'restart': 'unless-stopped',
                           'command': ['--config=/etc/otel/config.yaml'], 'environment': {'APPLICATIONINSIGHTS_CONNECTION_STRING': values['appInsightsConnectionString']},
                           'volumes': [f'{REPO / "deploy/otel-collector.yaml"}:/etc/otel/config.yaml:ro']},
        'clamav': {'image': 'clamav/clamav:stable', 'restart': 'unless-stopped', 'volumes': ['antivirus:/var/lib/clamav']}}
    for repo, name, port, dbkey, prefix, image in SERVICES:
        svc = {'image': image_of(name), 'network_mode': 'service:mesh', 'depends_on': ['mesh'], 'restart': 'unless-stopped', 'environment': dict(common_env),
               'volumes': [f'{STATE / "tls"}:/local:ro', f'{STATE / "config" / (name + ".json")}:/app/appsettings.Production.json:ro']}
        if name == 'authentication': svc['volumes'] += ['keys:/keys', f'{STATE / "signing"}:/signing:ro']
        if name == 'vehicle-management': svc['volumes'].append(f'{REPO / "reference-data"}:/reference:ro')
        if name == 'document-management': svc['depends_on'].append('clamav')
        services[name] = svc
    save(STATE / 'compose.json', {'name': 'vairas', 'services': services, 'volumes': {k: {} for k in ['keys', 'antivirus', 'caddy-data', 'caddy-config']}})


def compose(*args, **kwargs):
    return run(['docker', 'compose', '-f', STATE / 'compose.json', *args], **kwargs)


def container_command(name, args, env):
    """One-off provisioning command of a service image (migrations, model registration); secrets go through the environment."""
    flags = []
    for key in env: flags += ['-e', key]
    compose('run', '--rm', '--no-deps', *flags, name, *args, env={**os.environ, **env}, stdout=subprocess.DEVNULL)


def wait_ready(seconds=240):
    pending = {s[1]: s[2] for s in SERVICES}
    deadline = time.monotonic() + seconds
    while pending and time.monotonic() < deadline:
        for name, port in list(pending.items()):
            try:
                # Readiness is probed from inside the mesh namespace: API ports are not published on the VM.
                out = run(['docker', 'compose', '-f', STATE / 'compose.json', 'exec', '-T', 'caddy', 'wget', '-q', '-O', '-', '--no-check-certificate',
                           '--header', 'Host: localhost', f'https://127.0.0.1:{port}/health/ready'], capture_output=True, text=True, check=False)
                if out.returncode == 0: del pending[name]
            except Exception:
                pass
        time.sleep(3)
    return pending


# ---------------------------------------------------------------- commands
def operator_state():
    path = STATE / 'operator.json'
    return json.loads(path.read_text(encoding='utf-8')) if path.exists() else None


def up():
    STATE.mkdir(parents=True, exist_ok=True); STATE.chmod(0o700)
    values, generated = load_secrets()
    sources(); materialize(generated); compose_file(values)
    compose('pull', '--quiet')
    render(values, generated, operator_state())
    # One-off provisioning containers join the shared network namespace, so its owner must be running first.
    compose('up', '-d', '--remove-orphans', 'mesh', 'clamav', 'otel-collector')
    provision_databases(values, generated)
    container_command('document-management', ['--provision-storage'], {})
    compose('run', '--rm', '--no-deps', '--user', '0', '--entrypoint', 'sh', 'authentication', '-c', 'chown 1654:1654 /keys', stdout=subprocess.DEVNULL)
    compose('up', '-d', '--remove-orphans', 'mesh', 'clamav', 'otel-collector')
    compose('up', '-d', '--force-recreate', *[s[1] for s in SERVICES], 'frontend', 'caddy')
    pending = wait_ready()
    if pending:
        log('restarting services that did not become ready: ' + ', '.join(pending))
        compose('restart', *pending); pending = wait_ready(120)
    save(STATE / 'verification.json', {'checkedAt': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()), 'notReady': sorted(pending)}, 0o644)
    log('ready' if not pending else 'NOT READY: ' + ', '.join(pending))
    return 0 if not pending else 1


def operator(email):
    """Bind the platform operator (a registered, verified account) and import the reference data it verified."""
    values, generated = load_secrets()
    def one(db, role, query):
        return psql(db, role, generated['roles'][role], query=query)
    identity = one('vairas_authentication', 'v_authentication_migration', f"SELECT identity_id FROM identity WHERE lower(login_email)=lower('{email}')")
    user = one('vairas_user_management', 'v_user_management_migration', f"SELECT user_id FROM user_profile WHERE identity_id='{identity}'") if identity else ''
    if not identity or not user:
        sys.exit(f'{email}: register and verify the account and open the profile first (identity={identity!r}, user={user!r}).')
    save(STATE / 'operator.json', {'email': email, 'identityId': identity, 'userId': user}, 0o600)
    catalogue = (REPO / 'reference-data/scheduling-legal-rules-lt.json').read_text(encoding='utf-8').replace('${OPERATOR_USER_ID}', user)
    added = one('vairas_scheduling', 'v_scheduling_migration', "SELECT scheduling_import_legal_rules($json$" + catalogue + "$json$::jsonb, false)")
    log(f'legal rules imported: {added} new')
    render(values, generated, operator_state())
    compose('up', '-d', '--force-recreate', 'user-management', 'school-management', 'learning-tracking')
    pending = wait_ready(180)
    log('operator bound' if not pending else 'NOT READY: ' + ', '.join(pending))


def status():
    compose('ps')
    print((STATE / 'verification.json').read_text(encoding='utf-8') if (STATE / 'verification.json').exists() else 'no verification yet')


if __name__ == '__main__':
    command = sys.argv[1] if len(sys.argv) > 1 else 'up'
    if command == 'up': sys.exit(up())
    if command == 'operator' and len(sys.argv) == 3: operator(sys.argv[2]); sys.exit(0)
    if command == 'status': status(); sys.exit(0)
    sys.exit(__doc__)

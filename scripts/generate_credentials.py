#!/usr/bin/env python3
"""Creates (or completes) the generated deployment credentials in Azure Key Vault.

Run once from an administrator machine that has the Azure CLI (logged in, Key Vault Secrets Officer on the vault) and
Docker (for openssl). Existing values are kept, so running it again never rotates anything that is already deployed.

  python scripts/generate_credentials.py --backend ../Backend

The secret "vairas-generated-credentials" (JSON) holds: database role passwords, workload client secrets, the internal
mesh TLS certificate (CA:TRUE, CN=localhost) and the Authentication token-signing certificate, both as PKCS#12.
"""
from pathlib import Path
import argparse, base64, json, re, secrets, shutil, subprocess, tempfile

SETTINGS = json.loads((Path(__file__).resolve().parents[1] / 'deploy/settings.json').read_text(encoding='utf-8'))
DB = [('Authentication', 'authentication', 'v_authentication'), ('UserManagement', 'user-management', 'v_user_management'),
      ('SchoolManagement', 'school-management', 'v_school_management'), ('Scheduling', 'scheduling', 'v_scheduling'),
      ('VehicleManagement', 'vehicle-management', 'v_vehicle_management'), ('LearningTracking', 'learning-tracking', 'v_learning_tracking'),
      ('Notifications', 'notifications', 'v_notifications'), ('DocumentManagement', 'document-management', 'v_document_management'),
      ('ChatBackend', 'chat', 'vairas_chat')]
WORKLOADS = ['user-management', 'school-management', 'scheduling', 'vehicle-management', 'learning-tracking', 'notifications',
             'document-management', 'chat', 'mcp']
AZ = shutil.which('az') or shutil.which('az.cmd')


def az(*args, **kwargs):
    return subprocess.run([AZ, *args], check=True, text=True, capture_output=True, **kwargs).stdout


def roles(backend):
    result = []
    for repo, name, prefix in DB:
        bootstrap = backend / f'Vairas.{repo}' / 'database/bootstrap-roles.sql'
        found = set(re.findall(r'CREATE ROLE\s+(\w+)', bootstrap.read_text(encoding='utf-8-sig'))) if bootstrap.exists() else \
            {prefix + '_migration', prefix + '_runtime', prefix + ('_operator' if name == 'chat' else '_worker')}
        if name in ('learning-tracking', 'school-management', 'document-management'): found.add(prefix + '_delivery')
        result += sorted(found)
    return result


def certificates(password):
    with tempfile.TemporaryDirectory() as work:
        Path(work, 'pfx-password').write_text(password, encoding='ascii')
        script = ('openssl req -x509 -newkey rsa:3072 -nodes -keyout /w/tls.key -out /w/tls.crt -days 365 -subj /CN=localhost '
                  '-addext subjectAltName=DNS:localhost,IP:127.0.0.1 -addext basicConstraints=critical,CA:TRUE && '
                  'openssl pkcs12 -export -out /w/tls.pfx -inkey /w/tls.key -in /w/tls.crt -passout file:/w/pfx-password && '
                  'openssl req -x509 -newkey rsa:3072 -nodes -keyout /w/sign.key -out /w/sign.crt -days 365 -subj /CN=vairas-signing && '
                  'openssl pkcs12 -export -out /w/sign.pfx -inkey /w/sign.key -in /w/sign.crt -passout file:/w/pfx-password')
        subprocess.run(['docker', 'run', '--rm', '-v', f'{work}:/w', 'postgres:17', 'sh', '-ec', script], check=True, capture_output=True)
        read = lambda name: base64.b64encode(Path(work, name).read_bytes()).decode()
        return {'tlsCrt': read('tls.crt'), 'tlsPfx': read('tls.pfx'), 'signingPfx': read('sign.pfx')}


def main():
    parser = argparse.ArgumentParser(); parser.add_argument('--backend', required=True, type=Path); args = parser.parse_args()
    vault, name = SETTINGS['keyVault'], SETTINGS['secrets']['generated']
    try:
        current = json.loads(az('keyvault', 'secret', 'show', '--vault-name', vault, '-n', name, '--query', 'value', '-o', 'tsv'))
    except subprocess.CalledProcessError:
        current = {}
    changed = False
    if 'certificatePassword' not in current:
        current['certificatePassword'] = secrets.token_hex(32); current.update(certificates(current['certificatePassword'])); changed = True
    for role in roles(args.backend):
        if role not in current.setdefault('roles', {}): current['roles'][role] = secrets.token_hex(32); changed = True
    for workload in WORKLOADS:
        if workload not in current.setdefault('workload', {}): current['workload'][workload] = secrets.token_hex(32); changed = True
    if changed:
        with tempfile.NamedTemporaryFile('w', suffix='.json', delete=False, encoding='utf-8') as f:
            json.dump(current, f); path = f.name
        try:
            az('keyvault', 'secret', 'set', '--vault-name', vault, '-n', name, '--file', path, '--encoding', 'utf-8', '--query', 'name', '-o', 'tsv')
        finally:
            Path(path).unlink()
    print(f"{name}: {len(current['roles'])} role passwords, {len(current['workload'])} workload secrets, certificates present; "
          + ('updated' if changed else 'unchanged'))


if __name__ == '__main__':
    main()

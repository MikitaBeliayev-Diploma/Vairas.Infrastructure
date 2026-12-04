#!/usr/bin/env python3
"""Fills the deployed Vairas with demonstration data through the public API, as real users would.

Runs on the VM as root after `vairas_deploy.py up`. Every business change goes through the Gateway at the public URL;
the only operator actions are the ones the product defines for the platform operator (binding the operator account and
importing the verified Lithuanian reference data, see vairas_deploy.py `operator`).

Every school in deploy/settings.json gets an Administrator, two Teachers (Assessors), four Students in two groups, a
branch, two vehicles, a published category B programme, practical lessons on the next eight working days and group
theory lessons. Accounts use plus-addresses of the system mailbox, e.g. vairas.noreply+s03-teacher@gmail.com, so the
verification e-mails arrive in a mailbox we control; the script reads them over IMAP with the same app password.
The generated passwords are written to /opt/vairas/state/demo-accounts.json (root-only); move them to Key Vault
(secret demo-accounts) and delete the file.

Idempotent: progress is kept in /opt/vairas/state/seed-state.json, so a re-run continues where it stopped.
"""
from pathlib import Path
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
import email, imaplib, json, random, re, secrets, sys, time, urllib.error, urllib.parse, urllib.request, uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'deploy'))
import vairas_deploy as deploy  # noqa: E402

S = deploy.SETTINGS
ORIGIN = deploy.ORIGIN
SCHOOLS = S['schools']
STATE_FILE = deploy.STATE / 'seed-state.json'
REFERENCE = deploy.REPO / 'reference-data'
VILNIUS = ZoneInfo('Europe/Vilnius')
case = json.loads(STATE_FILE.read_text(encoding='utf-8')) if STATE_FILE.exists() else {}

# Fictional demonstration people. The first school keeps the names it was seeded with.
FIRST_SCHOOL = {'operator': ('Platform', 'Operator'), 'administrator': ('Rasa', 'Petraitienė'), 'teacher': ('Jonas', 'Kazlauskas'),
                'student': ('Eglė', 'Jankauskaitė'), 'student2': ('Mantas', 'Vaitkus')}
MEN = ['Jonas', 'Mantas', 'Tomas', 'Lukas', 'Paulius', 'Darius', 'Andrius', 'Marius', 'Karolis', 'Vytautas', 'Dovydas', 'Justas', 'Rokas', 'Matas', 'Domantas']
WOMEN = ['Eglė', 'Rasa', 'Gintarė', 'Ieva', 'Austėja', 'Greta', 'Ugnė', 'Lina', 'Agnė', 'Rūta', 'Indrė', 'Kotryna', 'Milda', 'Simona', 'Neringa']
SURNAMES = [('Kazlauskas', 'Kazlauskienė'), ('Vaitkus', 'Vaitkutė'), ('Petrauskas', 'Petrauskaitė'), ('Jankauskas', 'Jankauskaitė'), ('Žukauskas', 'Žukauskienė'),
            ('Butkus', 'Butkutė'), ('Paulauskas', 'Paulauskaitė'), ('Urbonas', 'Urbonaitė'), ('Kavaliauskas', 'Kavaliauskienė'), ('Stankevičius', 'Stankevičiūtė'),
            ('Navickas', 'Navickaitė'), ('Balčiūnas', 'Balčiūnaitė'), ('Rimkus', 'Rimkutė'), ('Sakalauskas', 'Sakalauskienė'), ('Ramanauskas', 'Ramanauskaitė')]
PLATES = ['VRS', 'KNS', 'KLP', 'SLA', 'PNV', 'ALT', 'MRJ', 'MZK', 'JNV', 'UTN', 'KDN', 'TLS', 'TRG', 'UKM', 'VSG', 'PLN', 'PLG', 'KRT', 'SLT', 'DRS']
CARS = [('Toyota', 'Corolla'), ('Škoda', 'Octavia'), ('Volkswagen', 'Golf'), ('Hyundai', 'i30'), ('Kia', 'Ceed'), ('Renault', 'Clio'), ('Peugeot', '308')]
TEACHERS, STUDENTS = ['teacher', 'teacher2'], ['student', 'student2', 'student3', 'student4']
ROSTER = ['administrator', *TEACHERS, *STUDENTS]


def save():
    deploy.save(STATE_FILE, case, 0o600)


def step(name, fn):
    if name not in case:
        case[name] = fn(); save(); deploy.log('done: ' + name)
    return case[name]


def api(method, path, body=None, token=None, expected=200, key=None, tolerate=()):
    headers = {'Idempotency-Key': step('op:' + (key or path) + ':' + method, lambda: str(uuid.uuid4())), 'Origin': ORIGIN}
    if token: headers['Authorization'] = 'Bearer ' + token
    data = None
    if body is not None:
        headers['Content-Type'] = 'application/json'; data = json.dumps(body).encode()
    for attempt in range(12):
        request = urllib.request.Request(ORIGIN + path, data=data, method=method, headers=headers)
        try:
            with urllib.request.urlopen(request, timeout=60) as response: status, payload = response.status, response.read()
        except urllib.error.HTTPError as error:
            status, payload = error.code, error.read()
            if status == 429:  # Gateway rate limit: wait for the window and repeat with the same idempotency key
                wait = int(error.headers.get('Retry-After') or 30); deploy.log(f'rate limited, waiting {wait}s'); time.sleep(wait); continue
        break
    if status != expected:
        try: code = json.loads(payload).get('code', '')
        except Exception: code = ''
        if code in tolerate: return {'skipped': code}
        raise RuntimeError(f'{method} {path}: expected {expected}, got {status}: {payload[:400]!r}')
    return json.loads(payload) if payload else None


# ------------------------------------------------------------------ mailbox (verification codes)
def challenge_token(recipient, smtp_password, seconds=300):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        box = imaplib.IMAP4_SSL('imap.gmail.com')
        box.login(S['smtp']['user'], smtp_password)
        _, folders = box.list()
        every = next((f.decode().split(' "/" ')[-1] for f in folders if b'\\All' in f), 'INBOX')
        box.select(every, readonly=True)
        _, found = box.search(None, 'TO', f'"{recipient}"')
        for number in reversed(found[0].split()):
            _, parts = box.fetch(number, '(RFC822)')
            message = email.message_from_bytes(parts[0][1])
            texts = [p.get_payload(decode=True).decode(p.get_content_charset() or 'utf-8', 'replace') for p in message.walk() if p.get_content_maintype() == 'text']
            match = re.search(r'challengeToken=([^&\s"<]+)', '\n'.join(texts))
            if match:
                box.logout(); return urllib.parse.unquote(match.group(1))
        box.logout(); time.sleep(10)
    raise RuntimeError('No verification e-mail for ' + recipient)


def account(name, person, smtp_password):
    local, domain = S['smtp']['user'].split('@')
    credentials = step(name + ':credentials', lambda: {'email': f'{local}+{name}@{domain}', 'password': 'Vairas-' + secrets.token_urlsafe(18)})
    step(name + ':registered', lambda: api('POST', '/api/v1/auth/registrations', credentials, expected=202, key=name) or True)
    step(name + ':verified', lambda: api('POST', '/api/v1/auth/challenges/completion',
                                         {'challengeToken': challenge_token(credentials['email'], smtp_password), 'newPassword': None}, key=name) or True)
    token = relogin(name)
    step(name + ':profile', lambda: api('POST', '/api/v1/users/me', {'firstName': person[0], 'lastName': person[1], 'emailAddress': None, 'phoneNumber': None},
                                        token, 201, key=name) or True)
    return token, api('GET', '/api/v1/users/me', token=token)


def relogin(name):
    return api('POST', '/api/v1/auth/login', case[name + ':credentials'], key=name + ':login:' + uuid.uuid4().hex)['accessToken']


def local_slot(days, hour, minute=0, minutes=45):
    # The n-th working day from today (Vilnius), so distinct n never collapse onto the same Monday.
    day = datetime.now(VILNIUS).date()
    while days > 0:
        day += timedelta(days=1)
        if day.weekday() < 5: days -= 1
    start = datetime(day.year, day.month, day.day, hour, minute, tzinfo=VILNIUS).astimezone(timezone.utc)
    return start.isoformat(), (start + timedelta(minutes=minutes)).isoformat()


def people(index):
    rng = random.Random(f'vairas-school-{index}')
    result = {}
    for name in ROSTER:
        if index == 0 and name in FIRST_SCHOOL: result[name] = FIRST_SCHOOL[name]; continue
        woman = rng.random() < 0.5
        surname = rng.choice(SURNAMES)
        result[name] = (rng.choice(WOMEN), surname[1]) if woman else (rng.choice(MEN), surname[0])
    return result


def programme(school_id):
    """The verified category B programme with identifiers of its own for this school (the checklist version matches
    the one vairas_deploy.py renders into Learning Tracking for the school)."""
    version = json.loads((REFERENCE / 'training-programme-lt-b.json').read_text(encoding='utf-8'))
    text = json.dumps(version['version'])
    for value in set(re.findall(r'[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}', text)):
        text = text.replace(value, deploy.school_uuid(school_id, value))
    return version['name'], json.loads(text)


# ------------------------------------------------------------------ one school
def seed_school(index, school, smtp_password):
    p = '' if index == 0 else f's{index:02d}-'   # the first school keeps its original progress keys
    sid = school['id']
    names = people(index)
    operator = relogin('operator')
    deploy.log(f'school {index + 1}/{len(SCHOOLS)}: {school["name"]}')

    # Administrator: invited by the platform operator (configured-operator basis, no SQL).
    admin, admin_me = account(p + 'administrator', names['administrator'], smtp_password)
    invitation = step(p + 'adminInvitation', lambda: api('POST', f'/api/v1/schools/{sid}/invitations', {'targetUserId': admin_me['userId'], 'role': 'Administrator'},
                                                          operator, 201, key=p + 'administrator-invitation'))['resource']['invitationId']
    step(p + 'adminRole', lambda: api('POST', '/api/v1/users/me/administrator-profile', {'schoolId': sid, 'invitationId': invitation}, admin, 201,
                                      key=None if index == 0 else p + 'administrator-role') or True)
    step(p + 'adminMembership', lambda: api('POST', f'/api/v1/schools/{sid}/invitations/{invitation}/accept', {'expectedRevision': 1}, admin) or True)
    admin = relogin(p + 'administrator')

    teachers = {}
    for name in TEACHERS:
        token, me = account(p + name, names[name], smtp_password)
        inv = step(p + name + 'Invitation', lambda: api('POST', f'/api/v1/schools/{sid}/invitations', {'targetUserId': me['userId'], 'role': 'Teacher'},
                                                        admin, 201, key=p + name + '-invitation'))['resource']['invitationId']
        step(p + name + 'Role', lambda: api('POST', '/api/v1/users/me/teacher-profile', {'schoolId': sid, 'invitationId': inv}, token, 201,
                                            key=None if (index, name) == (0, 'teacher') else p + name + '-role') or True)
        step(p + name + 'Membership', lambda: api('POST', f'/api/v1/schools/{sid}/invitations/{inv}/accept', {'expectedRevision': 1}, token) or True)
        teachers[name] = (step(p + name + 'Id', lambda: api('GET', '/api/v1/users/me', token=relogin(p + name))['teacherId']), me['userId'])
    students = {}
    for name in STUDENTS:
        token, _ = account(p + name, names[name], smtp_password)
        step(p + name + 'Role', lambda: api('POST', '/api/v1/users/me/student-profile', {}, token, 201, key=p + name + '-role') or True)
        student_id = step(p + name + 'Id', lambda: api('GET', '/api/v1/users/me', token=relogin(p + name))['studentId'])
        enrollment = step(p + name + 'Enrollment', lambda: api('POST', f'/api/v1/schools/{sid}/enrollments', {'studentId': student_id, 'licenseCategory': 'B'},
                                                               admin, key=p + name + '-enrollment'))['resultId']
        students[name] = (student_id, enrollment)

    # Branch, two vehicles (one per teacher, activated by the asynchronous worker), two groups.
    branch = step(p + 'branch', lambda: api('POST', f'/api/v1/schools/{sid}/branches', {'name': school['branch']}, admin, 201))['resource']['branchId']
    vehicles_path = f'/api/v1/schools/{sid}/vehicles'
    vehicles = []
    rng = random.Random(f'vairas-cars-{index}')
    for k, teacher in enumerate(TEACHERS, start=1):
        suffix = '' if k == 1 else str(k)
        make, model = rng.choice(CARS)
        vehicle = step(p + 'vehicle' + suffix, lambda: api('POST', vehicles_path, {'branchId': branch, 'registrationCountryCode': 'LT',
                                                                                  'registrationNumber': f'{PLATES[index]}{k:03d}', 'manufacturer': make, 'model': model,
                                                                                  'manufactureYear': 2021 + k, 'transmission': 'Manual', 'categories': ['B']},
                                                       admin, 201, key=None if (index, k) == (0, 1) else f'{p}vehicle{k}'))['resource']['vehicleId']
        step(p + 'vehicleTeachers' + suffix, lambda: api('PUT', f'{vehicles_path}/{vehicle}/teacher-assignments', {'expectedRevision': 1, 'teacherIds': [teachers[teacher][0]]}, admin) or True)
        activation = step(p + 'vehicleActivation' + suffix, lambda: api('POST', f'/api/v1/vehicles/{vehicle}/state-change-operations?schoolId={sid}',
                                                                       {'operationType': 'Reactivate', 'expectedVehicleRevision': 2, 'reason': 'Initial activation'}, admin, 202))
        for _ in range(60):
            if api('GET', f'/api/v1/vehicles/{vehicle}/state-change-operations/{activation["operationId"]}?schoolId={sid}', token=admin)['status'] == 'Completed': break
            time.sleep(3)
        vehicles.append(vehicle)
    groups = []
    for k, teacher in enumerate(TEACHERS, start=1):
        suffix = '' if k == 1 else str(k)
        title = 'B kategorija, 2026 gruodis' if k == 1 else 'B kategorija, 2026 gruodis (vakarinė)'
        group = step(p + 'group' + suffix, lambda: api('POST', f'/api/v1/schools/{sid}/groups', {'name': title, 'branchId': branch, 'categoryCode': 'B'}, admin, 201,
                                                       key=None if (index, k) == (0, 1) else f'{p}group{k}'))['resource']['groupId']
        step(p + 'groupTeacher' + suffix, lambda: api('POST', f'/api/v1/schools/{sid}/groups/{group}/teacher-assignments', {'teacherId': teachers[teacher][0], 'expectedRevision': 1}, admin) or True)
        groups.append(group)
    memberships = api('GET', f'/api/v1/schools/{sid}/memberships', token=admin)
    for k, teacher in enumerate(TEACHERS, start=1):
        membership = next(m['membershipId'] for m in memberships if m['userId'] == teachers[teacher][1] and m['role'] == 'Teacher')
        # Only the platform operator grants the Assessor permission (SchoolManagement GrantPermission rule).
        step(p + 'assessor' + ('' if k == 1 else str(k)), lambda: api('POST', f'/api/v1/schools/{sid}/memberships/{membership}/permissions', {'permission': 'Assessor'}, operator) or True)

    # Category B programme from the verified Lithuanian sources (VMTA p. 9, Annex 1), published; each group pins it.
    title, version = programme(sid)
    program = step(p + 'program', lambda: api('POST', '/api/v1/training-programs', {'schoolId': sid, 'categoryCode': 'B', 'name': title}, admin, 201,
                                              key=None if index == 0 else p + 'program'))['programId']
    draft = step(p + 'programVersion', lambda: api('POST', f'/api/v1/training-programs/{program}/versions', {'schoolId': sid, 'expectedRevision': 1, **version}, admin, 201))
    step(p + 'programPublished', lambda: api('POST', f'/api/v1/training-program-versions/{draft["programVersionId"]}/publish?schoolId={sid}', {'expectedRevision': draft['revision']}, admin) or True)
    plan = {'student': (0, 0), 'student2': (0, 1), 'student3': (1, 0), 'student4': (1, 1)}   # (group/teacher/vehicle, morning slot)
    for name, (student_id, enrollment) in students.items():
        group = groups[plan[name][0]]
        def assign():
            current = api('GET', f'/api/v1/schools/{sid}/enrollments/{enrollment}', token=admin)
            return api('PUT', f'/api/v1/schools/{sid}/enrollments/{enrollment}/group-assignment',
                       {'groupId': group, 'programVersionId': draft['programVersionId'], 'expectedRevision': current['version']}, admin, key=p + name + '-group') or True
        step(p + name + 'Group', assign)
        step(p + name + 'Training', lambda: api('POST', '/api/v1/student-trainings', {'schoolId': sid, 'enrollmentId': enrollment, 'programVersionId': draft['programVersionId']},
                                                admin, 201, key=p + name + '-training') or True)

    # Lessons: each learner drives once per working day for the next eight working days (45 min, VMTA p. 12²), and each
    # group has a theory lesson every second working day. A slot the owner rejects (e.g. an earlier booking) is skipped.
    admin = relogin(p + 'administrator')
    for day in range(1, 9):
        for name, (student_id, enrollment) in students.items():
            group_index, slot = plan[name]
            teacher = TEACHERS[group_index]
            starts, ends = local_slot(day, 9 + slot)
            step(f'{p}lesson-{name}-{starts}', lambda: api('POST', '/api/v1/practical-lessons', {
                'schoolId': sid, 'branchId': branch, 'teacherId': teachers[teacher][0], 'enrollmentId': enrollment, 'studentId': student_id,
                'vehicleId': vehicles[group_index], 'category': 'B', 'startsAt': starts, 'endsAt': ends}, admin, 201, key=f'{p}lesson-{name}-{starts}', tolerate=('RESOURCE_UNAVAILABLE',)))
        if day % 2 == 0:
            for k, teacher in enumerate(TEACHERS):
                starts, ends = local_slot(day, 17 + k)
                step(f'{p}theory-{k}-{starts}', lambda: api('POST', '/api/v1/theory-lessons', {
                    'schoolId': sid, 'branchId': branch, 'teacherId': teachers[teacher][0], 'category': 'B', 'groupId': groups[k], 'startsAt': starts, 'endsAt': ends},
                    admin, 201, key=f'{p}theory-{k}-{starts}', tolerate=('RESOURCE_UNAVAILABLE',)))

    # Notification templates managed by the Administrator.
    for kind, subject, body in [('LessonScheduled', 'Naujas užsiėmimas', 'Jums suplanuotas vairavimo užsiėmimas.'),
                                ('LessonRescheduled', 'Užsiėmimas perkeltas', 'Jūsų užsiėmimo laikas pasikeitė.'),
                                ('LessonCancelled', 'Užsiėmimas atšauktas', 'Jūsų užsiėmimas atšauktas.')]:
        step(p + 'template' + kind, lambda: api('POST', f'/api/v1/schools/{sid}/notification-templates', {'type': kind, 'subjectTemplate': subject, 'bodyTemplate': body},
                                                admin, 201, key=p + 't-' + kind) or True)
    return {'school': school['name'], 'schoolId': sid, 'accounts': {name: case[p + name + ':credentials'] for name in ROSTER}}


def main():
    values, _ = deploy.load_secrets()
    smtp_password = values['smtpPassword']
    # Platform operator: registered like any user, then bound in configuration and used to import the reference data.
    account('operator', FIRST_SCHOOL['operator'], smtp_password)
    step('operatorBound', lambda: deploy.operator(case['operator:credentials']['email']) or True)
    only = int(sys.argv[1]) if len(sys.argv) > 1 else len(SCHOOLS)
    schools = [seed_school(i, school, smtp_password) for i, school in enumerate(SCHOOLS[:only])]
    deploy.save(deploy.STATE / 'demo-accounts.json', {'url': ORIGIN, 'operator': case['operator:credentials'], 'schools': schools}, 0o600)
    deploy.log('seed complete; accounts in ' + str(deploy.STATE / 'demo-accounts.json'))


if __name__ == '__main__':
    main()

#!/usr/bin/env python3
"""Fills the deployed Vairas with demonstration data through the public API, as real users would.

Runs on the VM as root after `vairas_deploy.py up`. Every business change goes through the Gateway at the public URL;
the only operator actions are the ones the product defines for the platform operator (binding the operator account and
importing the verified Lithuanian reference data, see vairas_deploy.py `operator`).

Accounts use plus-addresses of the system mailbox, e.g. vairas.noreply+teacher@gmail.com, so the e-mail verification
codes arrive in a mailbox we control; the script reads them over IMAP with the same app password. The generated
passwords are written to /opt/vairas/state/demo-accounts.json (root-only) for handing over to the reviewer.

Idempotent: progress is kept in /opt/vairas/state/seed-state.json, so a re-run continues where it stopped.
"""
from pathlib import Path
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
import email, imaplib, json, re, secrets, sys, time, urllib.error, urllib.parse, urllib.request, uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'deploy'))
import vairas_deploy as deploy  # noqa: E402

S = deploy.SETTINGS
ORIGIN = deploy.ORIGIN
SCHOOL = S['school']['id']
STATE_FILE = deploy.STATE / 'seed-state.json'
REFERENCE = deploy.REPO / 'reference-data'
VILNIUS = ZoneInfo('Europe/Vilnius')
case = json.loads(STATE_FILE.read_text(encoding='utf-8')) if STATE_FILE.exists() else {}

PEOPLE = {  # fictional demonstration people
    'operator': ('Platform', 'Operator'),
    'administrator': ('Rasa', 'Petraitienė'),
    'teacher': ('Jonas', 'Kazlauskas'),
    'student': ('Eglė', 'Jankauskaitė'),
    'student2': ('Mantas', 'Vaitkus'),
}


def save():
    deploy.save(STATE_FILE, case, 0o600)


def step(name, fn):
    if name not in case:
        case[name] = fn(); save(); deploy.log('done: ' + name)
    return case[name]


def api(method, path, body=None, token=None, expected=200, key=None):
    headers = {'Idempotency-Key': step('op:' + (key or path) + ':' + method, lambda: str(uuid.uuid4())), 'Origin': ORIGIN}
    if token: headers['Authorization'] = 'Bearer ' + token
    data = None
    if body is not None:
        headers['Content-Type'] = 'application/json'; data = json.dumps(body).encode()
    request = urllib.request.Request(ORIGIN + path, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=60) as response: status, payload = response.status, response.read()
    except urllib.error.HTTPError as error:
        status, payload = error.code, error.read()
    if status != expected:
        raise RuntimeError(f'{method} {path}: expected {expected}, got {status}: {payload[:400]!r}')
    return json.loads(payload) if payload else None


# ------------------------------------------------------------------ mailbox (verification codes)
def challenge_token(recipient, smtp_password, seconds=240):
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


def account(name, smtp_password):
    local, domain = S['smtp']['user'].split('@')
    credentials = step(name + ':credentials', lambda: {'email': f'{local}+{name}@{domain}', 'password': 'Vairas-' + secrets.token_urlsafe(18)})
    step(name + ':registered', lambda: api('POST', '/api/v1/auth/registrations', credentials, expected=202, key=name) or True)
    step(name + ':verified', lambda: api('POST', '/api/v1/auth/challenges/completion',
                                         {'challengeToken': challenge_token(credentials['email'], smtp_password), 'newPassword': None}, key=name) or True)
    token = api('POST', '/api/v1/auth/login', credentials, key=name + ':login:' + uuid.uuid4().hex)['accessToken']
    first, last = PEOPLE[name]
    step(name + ':profile', lambda: api('POST', '/api/v1/users/me', {'firstName': first, 'lastName': last, 'emailAddress': None, 'phoneNumber': None}, token, 201, key=name) or True)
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


def main():
    values, _ = deploy.load_secrets()
    smtp_password = values['smtpPassword']

    # 1. Platform operator: registered like any user, then bound in configuration and used to import the reference data.
    operator, operator_me = account('operator', smtp_password)
    step('operatorBound', lambda: deploy.operator(case['operator:credentials']['email']) or True)
    operator = relogin('operator')

    # 2. First Administrator, invited by the operator (configured-operator basis, no SQL).
    admin, admin_me = account('administrator', smtp_password)
    invitation = step('adminInvitation', lambda: api('POST', f'/api/v1/schools/{SCHOOL}/invitations',
                                                     {'targetUserId': admin_me['userId'], 'role': 'Administrator'}, operator, 201, key='administrator-invitation'))['resource']['invitationId']
    step('adminRole', lambda: api('POST', '/api/v1/users/me/administrator-profile', {'schoolId': SCHOOL, 'invitationId': invitation}, admin, 201) or True)
    step('adminMembership', lambda: api('POST', f'/api/v1/schools/{SCHOOL}/invitations/{invitation}/accept', {'expectedRevision': 1}, admin) or True)
    admin = relogin('administrator')

    # 3. Teacher and two students.
    teacher, teacher_me = account('teacher', smtp_password)
    t_inv = step('teacherInvitation', lambda: api('POST', f'/api/v1/schools/{SCHOOL}/invitations', {'targetUserId': teacher_me['userId'], 'role': 'Teacher'}, admin, 201, key='teacher-invitation'))['resource']['invitationId']
    step('teacherRole', lambda: api('POST', '/api/v1/users/me/teacher-profile', {'schoolId': SCHOOL, 'invitationId': t_inv}, teacher, 201) or True)
    step('teacherMembership', lambda: api('POST', f'/api/v1/schools/{SCHOOL}/invitations/{t_inv}/accept', {'expectedRevision': 1}, teacher) or True)
    teacher_id = step('teacherId', lambda: api('GET', '/api/v1/users/me', token=relogin('teacher'))['teacherId'])
    students = {}
    for name in ('student', 'student2'):
        token, _ = account(name, smtp_password)
        step(name + 'Role', lambda: api('POST', '/api/v1/users/me/student-profile', {}, token, 201, key=name + '-role') or True)
        student_id = step(name + 'Id', lambda: api('GET', '/api/v1/users/me', token=relogin(name))['studentId'])
        enrollment = step(name + 'Enrollment', lambda: api('POST', f'/api/v1/schools/{SCHOOL}/enrollments', {'studentId': student_id, 'licenseCategory': 'B'}, admin, key=name + '-enrollment'))['resultId']
        students[name] = (student_id, enrollment)

    # 4. Branch, vehicle (activated by the asynchronous worker), group with its teacher.
    branch = step('branch', lambda: api('POST', f'/api/v1/schools/{SCHOOL}/branches', {'name': 'Vilnius, Konstitucijos pr. 7'}, admin, 201))['resource']['branchId']
    vehicles = f'/api/v1/schools/{SCHOOL}/vehicles'
    vehicle = step('vehicle', lambda: api('POST', vehicles, {'branchId': branch, 'registrationCountryCode': 'LT', 'registrationNumber': 'VRS001', 'manufacturer': 'Toyota',
                                                             'model': 'Corolla', 'manufactureYear': 2022, 'transmission': 'Manual', 'categories': ['B']}, admin, 201))['resource']['vehicleId']
    step('vehicleTeachers', lambda: api('PUT', f'{vehicles}/{vehicle}/teacher-assignments', {'expectedRevision': 1, 'teacherIds': [teacher_id]}, admin) or True)
    activation = step('vehicleActivation', lambda: api('POST', f'/api/v1/vehicles/{vehicle}/state-change-operations?schoolId={SCHOOL}',
                                                       {'operationType': 'Reactivate', 'expectedVehicleRevision': 2, 'reason': 'Initial activation'}, admin, 202))
    for _ in range(60):
        if api('GET', f'/api/v1/vehicles/{vehicle}/state-change-operations/{activation["operationId"]}?schoolId={SCHOOL}', token=admin)['status'] == 'Completed': break
        time.sleep(3)
    group = step('group', lambda: api('POST', f'/api/v1/schools/{SCHOOL}/groups', {'name': 'B kategorija, 2026 gruodis', 'branchId': branch, 'categoryCode': 'B'}, admin, 201))['resource']['groupId']
    step('groupTeacher', lambda: api('POST', f'/api/v1/schools/{SCHOOL}/groups/{group}/teacher-assignments', {'teacherId': teacher_id, 'expectedRevision': 1}, admin) or True)
    membership = next(m['membershipId'] for m in api('GET', f'/api/v1/schools/{SCHOOL}/memberships', token=admin) if m['userId'] == teacher_me['userId'] and m['role'] == 'Teacher')
    # Only the platform operator grants the Assessor permission (SchoolManagement GrantPermission rule).
    step('assessor', lambda: api('POST', f'/api/v1/schools/{SCHOOL}/memberships/{membership}/permissions', {'permission': 'Assessor'}, relogin('operator')) or True)

    # 5. Category B programme from the verified Lithuanian sources (VMTA p. 9, Annex 1), published and pinned.
    definition = json.loads((REFERENCE / 'training-programme-lt-b.json').read_text(encoding='utf-8'))
    program = step('program', lambda: api('POST', '/api/v1/training-programs', {'schoolId': SCHOOL, 'categoryCode': 'B', 'name': definition['name']}, admin, 201))['programId']
    draft = step('programVersion', lambda: api('POST', f'/api/v1/training-programs/{program}/versions', {'schoolId': SCHOOL, 'expectedRevision': 1, **definition['version']}, admin, 201))
    step('programPublished', lambda: api('POST', f'/api/v1/training-program-versions/{draft["programVersionId"]}/publish?schoolId={SCHOOL}', {'expectedRevision': draft['revision']}, admin) or True)
    for name, (student_id, enrollment) in students.items():
        def assign():
            current = api('GET', f'/api/v1/schools/{SCHOOL}/enrollments/{enrollment}', token=admin)
            return api('PUT', f'/api/v1/schools/{SCHOOL}/enrollments/{enrollment}/group-assignment',
                       {'groupId': group, 'programVersionId': draft['programVersionId'], 'expectedRevision': current['version']}, admin, key=name + '-group') or True
        step(name + 'Group', assign)
        step(name + 'Training', lambda: api('POST', '/api/v1/student-trainings', {'schoolId': SCHOOL, 'enrollmentId': enrollment, 'programVersionId': draft['programVersionId']},
                                            admin, 201, key=name + '-training') or True)

    # 6. Lessons in the coming days: individual practical driving and one group theory lesson (Vilnius time).
    for index, (name, days, hour) in enumerate([('student', 2, 9), ('student2', 2, 11), ('student', 3, 9), ('student2', 4, 10)]):
        student_id, enrollment = students[name]
        starts, ends = local_slot(days, hour)
        step(f'practical{index}', lambda: api('POST', '/api/v1/practical-lessons', {'schoolId': SCHOOL, 'branchId': branch, 'teacherId': teacher_id, 'enrollmentId': enrollment,
                                                                                   'studentId': student_id, 'vehicleId': vehicle, 'category': 'B', 'startsAt': starts, 'endsAt': ends},
                                              admin, 201, key=f'practical{index}-{starts}'))
    starts, ends = local_slot(5, 17)
    step('theory0', lambda: api('POST', '/api/v1/theory-lessons', {'schoolId': SCHOOL, 'branchId': branch, 'teacherId': teacher_id, 'category': 'B', 'groupId': group,
                                                                  'startsAt': starts, 'endsAt': ends}, admin, 201, key='theory0-' + starts))

    # 7. Notification templates managed by the Administrator.
    for kind, subject, body in [('LessonScheduled', 'Naujas užsiėmimas', 'Jums suplanuotas vairavimo užsiėmimas.'),
                                ('LessonRescheduled', 'Užsiėmimas perkeltas', 'Jūsų užsiėmimo laikas pasikeitė.'),
                                ('LessonCancelled', 'Užsiėmimas atšauktas', 'Jūsų užsiėmimas atšauktas.')]:
        step('template' + kind, lambda: api('POST', f'/api/v1/schools/{SCHOOL}/notification-templates', {'type': kind, 'subjectTemplate': subject, 'bodyTemplate': body}, admin, 201, key='t-' + kind) or True)

    accounts = {name: case[name + ':credentials'] for name in PEOPLE}
    deploy.save(deploy.STATE / 'demo-accounts.json', {'url': ORIGIN, 'accounts': accounts}, 0o600)
    deploy.log('seed complete; accounts in ' + str(deploy.STATE / 'demo-accounts.json'))


if __name__ == '__main__':
    main()

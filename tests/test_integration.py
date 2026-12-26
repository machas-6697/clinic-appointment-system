"""Destructive tests ONLY against the explicitly selected disposable test DB.

Implementation notes:
Internal finalizer is tested with an already-verified mock provider result."""
import os
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from uuid import uuid4
import pytest
from fastapi.testclient import TestClient
from backend.app.main import app
from backend.app.core.config import settings
from backend.app.core.security import hash_password, token
from backend.app.db.session import tx, one, execute, many, engine
from backend.app.modules import booking, auth, notifications, payments
from backend.app import worker
pytestmark = pytest.mark.integration

@pytest.fixture
def world(monkeypatch):
    if os.getenv('CLINIC_INTEGRATION') != '1':
        pytest.skip('Set CLINIC_INTEGRATION=1 and DB_NAME=clinic_appointment_test')
    monkeypatch.setenv('EMAIL_PROVIDER', 'mailpit')
    settings.cache_clear()
    engine.cache_clear()
    assert settings().db_name == 'clinic_appointment_test', 'Refusing to truncate non-test database'
    monkeypatch.setattr(booking, 'limit', lambda *a: None)
    monkeypatch.setattr(auth, 'limit', lambda *a: None)
    monkeypatch.setattr(notifications, 'limit', lambda *a: None)
    with tx() as s:
        assert one(s, 'SELECT current_database() AS db')['db'] == 'clinic_appointment_test'
        execute(s, 'TRUNCATE users,patients,departments,doctors,services,doctor_services,appointment_slots,booking_checkouts,appointments,payment_transactions,slot_availability_requests,audit_logs,notification_outbox RESTART IDENTITY')

        def user(role):
            return one(s, 'INSERT INTO users(email,password_hash,role) VALUES(:e,:pw,:r) RETURNING id', e=f'{uuid4()}@example.com', pw=hash_password('test-password-123'), r=role)['id']
        admin = user('ADMIN')
        staff = user('STAFF')
        du = user('DOCTOR')
        du2 = user('DOCTOR')
        pu = user('PATIENT')
        pu2 = user('PATIENT')

        def patient(uid):
            return one(s, "INSERT INTO patients(user_id,first_name,last_name,date_of_birth) VALUES(:u,'Test','Patient','2000-01-01') RETURNING id", u=uid)['id']
        p = patient(pu)
        p2 = patient(pu2)
        dept = one(s, "INSERT INTO departments(name) VALUES('General medicine') RETURNING id")['id']
        sv = one(s, "INSERT INTO services(name,duration_minutes,price_minor) VALUES('Consultation',30,50000) RETURNING id")['id']

        def doctor(uid):
            d = one(s, "INSERT INTO doctors(user_id,department_id,first_name,last_name,license_number) VALUES(:u,:dep,'Demo','Doctor',:lic) RETURNING id", u=uid, dep=dept, lic=str(uuid4()))['id']
            execute(s, 'INSERT INTO doctor_services(doctor_id,service_id) VALUES(:d,:sv)', d=d, sv=sv)
            return d
        d = doctor(du)
        d2 = doctor(du2)
        start = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0) + timedelta(days=2)

        def slot(d, start):
            return one(s, 'INSERT INTO appointment_slots(doctor_id,service_id,start_at,end_at,duration_minutes) VALUES(:d,:sv,:start,:end,30) RETURNING id', d=d, sv=sv, start=start, end=start + timedelta(minutes=30))['id']
        sl = slot(d, start)
        sl2 = slot(d, start + timedelta(hours=1))
        sl3 = slot(d2, start)

    def headers(uid, key=None):
        h = {'Authorization': 'Bearer ' + token(uid)}
        if key:
            h['Idempotency-Key'] = key
        return h
    with TestClient(app) as client:
        yield dict(c=client, headers=headers, admin=admin, staff=staff, du=du, du2=du2, pu=pu, pu2=pu2, p=p, p2=p2, d=d, d2=d2, sv=sv, sl=sl, sl2=sl2, sl3=sl3, start=start)
    engine().dispose()
    engine.cache_clear()
    settings.cache_clear()

def req(w, method, path, who, body=None, key=None):
    return w['c'].request(method, '/api/v1' + path, json=body, headers=w['headers'](w[who], key))

def hold(w, who='pu', slot='sl', key=None):
    return req(w, 'POST', '/checkouts', who, {'slot_id': str(w[slot])}, key or str(uuid4()))

def capture(w, c):
    cid = c['id']
    with tx() as s:
        execute(s, "UPDATE payment_transactions SET status='PENDING',provider_link_id=:link WHERE checkout_id=:id", link='plink_' + cid, id=cid)
    return payments.finalize(cid, {'id': 'pay_' + cid})

def test_concurrent_hold(world):
    w = world
    with ThreadPoolExecutor(2) as ex:
        results = list(ex.map(lambda who: hold(w, who), ['pu', 'pu2']))
    assert sorted((r.status_code for r in results)) == [201, 409]
    with tx() as s:
        assert one(s, "SELECT count(*) AS n FROM booking_checkouts WHERE status='HELD'")['n'] == 1

def test_idempotency_and_ownership(world):
    w = world
    k = str(uuid4())
    r = hold(w, key=k)
    assert r.status_code == 201, r.text
    c = r.json()
    assert hold(w, key=k).json()['id'] == c['id']
    assert hold(w, slot='sl2', key=k).status_code == 409
    assert req(w, 'GET', '/checkouts/' + c['id'], 'pu2').status_code == 404
    assert hold(w, slot='sl2').status_code == 409
    assert req(w, 'POST', '/admin/staff', 'pu', {'email': 'x@example.com', 'temporary_password': 'test-password-123'}).status_code == 403

def test_booking_cancel_alert_refund(world, monkeypatch):
    w = world
    r = hold(w)
    assert r.status_code == 201, r.text
    c = r.json()
    a = capture(w, c)
    assert a['status'] == 'CONFIRMED'
    aid = a['appointment_id']
    assert payments.finalize(c['id'], {'id': 'pay_' + c['id']})['appointment_id'] == aid
    assert req(w, 'GET', '/appointments/' + str(aid), 'pu2').status_code == 404
    alert = req(w, 'POST', '/availability-alerts', 'pu2', {'slot_id': str(w['sl'])})
    assert alert.status_code == 201, alert.text
    r = req(w, 'POST', '/appointments/' + str(aid) + '/cancel', 'pu', {'reason': 'Test cancellation'})
    assert r.status_code == 200, r.text
    worker.evaluate_alerts()
    sent = []
    monkeypatch.setattr(worker, 'send_email', lambda *args: sent.append(args))
    worker.dispatch()
    with tx() as s:
        assert one(s, 'SELECT refund_status FROM payment_transactions WHERE checkout_id=:id', id=c['id'])['refund_status'] == 'REQUIRED'
        assert one(s, 'SELECT status FROM slot_availability_requests WHERE id=:id', id=alert.json()['id'])['status'] == 'NOTIFIED'
    assert any((x[1] == 'SLOT_AVAILABLE' for x in sent))

def test_expired_capture_requires_refund(world):
    w = world
    c = hold(w).json()
    with tx() as s:
        execute(s, "UPDATE booking_checkouts SET created_at=now()-interval '22 minutes',expires_at=now()-interval '1 minute' WHERE id=:id", id=c['id'])
    r = hold(w, 'pu2')
    assert r.status_code == 201, r.text
    out = capture(w, c)
    assert out['refund_status'] == 'REQUIRED' and out['appointment_id'] is None

def test_reschedule_and_patient_overlap(world):
    w = world
    c = hold(w).json()
    a = capture(w, c)
    aid = str(a['appointment_id'])
    assert hold(w, slot='sl3').status_code == 409
    body = {'slot_id': str(w['sl2']), 'expected_slot_id': str(w['sl']), 'reason': 'Test reschedule'}
    key = str(uuid4())
    r = req(w, 'POST', f'/appointments/{aid}/reschedule', 'pu', body, key)
    assert r.status_code == 200, r.text
    assert r.json()['id'] == aid
    assert req(w, 'POST', f'/appointments/{aid}/reschedule', 'pu', body, key).status_code == 200
    assert req(w, 'POST', f'/appointments/{aid}/reschedule', 'pu', {**body, 'reason': 'different'}, key).status_code == 409
    assert hold(w, 'pu2').status_code == 201

def test_slots_and_deactivation(world):
    w = world
    body = {'service_id': str(w['sv']), 'start_at': w['start'].isoformat()}
    assert req(w, 'POST', '/slots', 'du', body).status_code == 409
    adjacent = {**body, 'start_at': (w['start'] + timedelta(minutes=30)).isoformat()}
    assert req(w, 'POST', '/slots', 'du', adjacent).status_code == 201
    assert req(w, 'PATCH', '/slots/' + str(w['sl']), 'du2', {'start_at': w['start'].isoformat()}).status_code == 404
    assert hold(w).status_code == 201
    assert req(w, 'POST', '/admin/doctors/' + str(w['d']) + '/deactivate', 'admin').status_code == 409
    assert req(w, 'DELETE', '/slots/' + str(w['sl']), 'du').status_code == 409

def test_two_slots_one_patient(world):
    w = world
    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(lambda slot: hold(w, 'pu', slot), ['sl', 'sl2']))
    assert sorted((r.status_code for r in results)) == [201, 409]

def test_failed_reschedule_preserves_original(world):
    w = world
    c = hold(w).json()
    a = capture(w, c)
    aid = str(a['appointment_id'])
    assert hold(w, 'pu2', 'sl2').status_code == 201
    body = {'slot_id': str(w['sl2']), 'expected_slot_id': str(w['sl']), 'reason': 'Conflict'}
    assert req(w, 'POST', f'/appointments/{aid}/reschedule', 'pu', body, str(uuid4())).status_code == 409
    current = req(w, 'GET', f'/appointments/{aid}', 'pu').json()
    assert current['slot_id'] == str(w['sl']) and current['status'] == 'CONFIRMED'

def test_outbox_failure_and_retry(world, monkeypatch):
    w = world
    c = hold(w).json()
    a = capture(w, c)

    def fail(*args):
        raise OSError('SMTP offline')
    monkeypatch.setattr(worker, 'send_email', fail)
    worker.dispatch()
    with tx() as s:
        row = one(s, 'SELECT * FROM notification_outbox WHERE appointment_id=:id', id=a['appointment_id'])
        assert row['status'] == 'PENDING' and row['attempts'] == 1
        assert one(s, 'SELECT status FROM appointments WHERE id=:id', id=a['appointment_id'])['status'] == 'CONFIRMED'
        execute(s, 'UPDATE notification_outbox SET available_at=now() WHERE id=:id', id=row['id'])
    monkeypatch.setattr(worker, 'send_email', lambda *args: None)
    worker.dispatch()
    with tx() as s:
        assert one(s, 'SELECT status FROM notification_outbox WHERE id=:id', id=row['id'])['status'] == 'SENT'

def test_refund_claim_and_replay(world, monkeypatch):
    w = world
    c = hold(w).json()
    a = capture(w, c)
    aid = str(a['appointment_id'])
    assert req(w, 'POST', f'/appointments/{aid}/cancel', 'pu', {'reason': 'Refund test'}).status_code == 200
    with tx() as s:
        p = one(s, 'SELECT * FROM payment_transactions WHERE checkout_id=:id', id=c['id'])
    monkeypatch.setenv('RAZORPAY_KEY_ID', 'rzp_test_mock')
    monkeypatch.setenv('RAZORPAY_KEY_SECRET', 'mock')
    settings.cache_clear()
    calls = []

    def fake_refund(self, id, amount, reference):
        calls.append(id)
        return {'id': 'rfnd_mock', 'payment_id': id, 'amount': amount, 'currency': 'INR', 'status': 'processed'}
    monkeypatch.setattr(payments.Razorpay, 'refund', fake_refund)
    path = f"/admin/payments/{p['id']}/refund"
    r = req(w, 'POST', path, 'admin')
    assert r.status_code == 200, r.text
    assert r.json()['refund_status'] == 'REFUNDED'
    assert req(w, 'POST', path, 'admin').status_code == 200 and len(calls) == 1


def test_database_exclusion_independent_of_api(world):
    from sqlalchemy.exc import IntegrityError
    w = world
    with pytest.raises(IntegrityError) as err:
        with tx() as s:
            execute(s, '''INSERT INTO appointment_slots
                (doctor_id,service_id,start_at,end_at,duration_minutes)
                VALUES(:d,:sv,:start,:end,30)''', d=w['d'], sv=w['sv'],
                start=w['start']+timedelta(minutes=15), end=w['start']+timedelta(minutes=45))
    assert err.value.orig.sqlstate == '23P01'


def test_real_redis_atomic_limit(world):
    from backend.app.core.security import limit, redis_client
    from backend.app.core.errors import DomainError
    import hashlib
    identity = str(uuid4())
    key = 'clinic:rate:integration:' + hashlib.sha256(identity.encode()).hexdigest()
    try:
        limit('integration', identity, 2, 30)
        limit('integration', identity, 2, 30)
        with pytest.raises(DomainError) as err:
            limit('integration', identity, 2, 30)
        assert err.value.status == 429
        assert 0 < redis_client().ttl(key) <= 30
    finally:
        redis_client().delete(key)

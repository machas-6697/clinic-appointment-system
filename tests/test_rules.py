from datetime import datetime, timedelta, timezone
from uuid import uuid4
import pytest
from backend.app.core.errors import DomainError
from backend.app.core.rules import slot_time, transition_allowed, fingerprint
from backend.app.core.security import hash_password, verify_password
from backend.app.modules.payments import captured_payment
from backend.app.modules.schemas import Register, Service
from pydantic import ValidationError
NOW = datetime(2026, 12, 16, 10, tzinfo=timezone.utc)

@pytest.mark.parametrize('duration', [15, 30, 45, 60])
def test_slot_duration(duration):
    assert slot_time(NOW + timedelta(hours=1), duration, NOW) == NOW + timedelta(hours=1, minutes=duration)

@pytest.mark.parametrize('start,duration', [(NOW, 30), (NOW + timedelta(minutes=31), 30), (NOW + timedelta(days=31), 30), (NOW.replace(tzinfo=None), 30), (NOW + timedelta(hours=1), 20)])
def test_invalid_slot(start, duration):
    with pytest.raises(DomainError):
        slot_time(start, duration, NOW)

@pytest.mark.parametrize('action,status,actor,delta,expected', [('cancel', 'CONFIRMED', 'PATIENT', -120, True), ('cancel', 'CONFIRMED', 'PATIENT', -119, False), ('cancel', 'CHECKED_IN', 'ADMIN', -5, False), ('reschedule', 'CONFIRMED', 'ADMIN', -180, False), ('reschedule', 'CONFIRMED', 'STAFF', -1, True), ('check-in', 'CONFIRMED', 'STAFF', -30, True), ('check-in', 'CONFIRMED', 'STAFF', -31, False), ('start', 'CHECKED_IN', 'DOCTOR', -1, False), ('start', 'CHECKED_IN', 'DOCTOR', 0, True), ('complete', 'IN_PROGRESS', 'DOCTOR', 1, True), ('complete', 'CONFIRMED', 'DOCTOR', 1, False), ('no-show', 'CONFIRMED', 'STAFF', 29, False), ('no-show', 'CONFIRMED', 'STAFF', 30, True), ('start', 'CHECKED_IN', 'STAFF', 0, False)])
def test_transitions(action, status, actor, delta, expected):
    assert transition_allowed(action, status, actor, NOW, NOW + timedelta(minutes=30), NOW + timedelta(minutes=delta)) == expected

def test_fingerprint_stable():
    assert fingerprint({'a': 1, 'b': 2}) == fingerprint({'b': 2, 'a': 1})
    assert fingerprint({'a': 1}) != fingerprint({'a': 2})

def test_argon2():
    h = hash_password('correct-password-12')
    assert h.startswith('$argon2id$')
    assert verify_password('correct-password-12', h)
    assert not verify_password('wrong', h)

def test_registration_rejects_role():
    with pytest.raises(ValidationError):
        Register(email='test@example.com', password='test-password-123', first_name='Test', last_name='Person', date_of_birth='2000-01-01', role='ADMIN')

def test_service_minimum():
    with pytest.raises(ValidationError):
        Service(name='Test', duration_minutes=30, price_minor=99)

class Provider:

    def __init__(self, **changes):
        self.changes = changes

    def payment(self, id):
        return {'id': id, 'status': 'captured', 'captured': True, 'amount': 50000, 'currency': 'INR', 'order_id': 'order_1', 'amount_refunded': 0, **self.changes}
P = {'provider_reference': 'ref', 'provider_link_id': 'plink_1', 'amount_minor': 50000}
L = {'id': 'plink_1', 'reference_id': 'ref', 'amount': 50000, 'amount_paid': 50000, 'currency': 'INR', 'status': 'paid', 'order_id': 'order_1', 'payments': [{'payment_id': 'pay_1'}]}

def test_verified_payment():
    assert captured_payment(L, P, Provider())['id'] == 'pay_1'

@pytest.mark.parametrize('changes', [{'amount': 1}, {'currency': 'USD'}, {'captured': False}, {'status': 'authorized'}, {'order_id': 'order_wrong'}, {'amount_refunded': 1}])
def test_payment_rejected(changes):
    with pytest.raises(DomainError):
        captured_payment(L, P, Provider(**changes))

def test_pending_link():
    assert captured_payment({**L, 'status': 'created'}, P, Provider()) is None

@pytest.mark.parametrize('changes', [{'reference_id': 'wrong'}, {'id': 'wrong'}, {'amount_paid': 1}, {'accept_partial': True}])
def test_link_rejected(changes):
    with pytest.raises(DomainError):
        captured_payment({**L, **changes}, P, Provider())

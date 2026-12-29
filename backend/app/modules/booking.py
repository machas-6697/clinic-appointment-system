"""Implementation notes:
Sort checkout rows to avoid deadlocks when two requests cross expired holds."""
from uuid import UUID
from typing import Annotated
from fastapi import APIRouter, Depends, Header
from backend.app.core.security import principal, role, limit
from backend.app.core.errors import require
from backend.app.core.rules import fingerprint, HOLD, HORIZON
from backend.app.db.session import tx, one, many, execute, clock
from backend.app.modules.common import found, audit
from backend.app.modules.slots import lock_catalogue, lock_slot, state
from backend.app.modules.schemas import SlotRef, CheckoutOut
router = APIRouter(prefix='/checkouts', tags=['Checkout'])
Key = Annotated[str, Header(alias='Idempotency-Key', min_length=1, max_length=255)]

def lock_patient(s, id):
    return found(one(s, 'SELECT * FROM patients WHERE id=:id FOR UPDATE', id=id))

def owner_checkout(s, id, u):
    role(u, 'PATIENT')
    return found(one(s, 'SELECT * FROM booking_checkouts WHERE id=:id AND patient_id=:p', id=id, p=u['patient_id']))

def checkout_view(s, id):
    return found(one(s, 'SELECT c.*,p.status AS payment_status,p.refund_status,p.payment_link_url,p.last_error,a.id AS appointment_id,a.appointment_number FROM booking_checkouts c JOIN payment_transactions p ON p.checkout_id=c.id LEFT JOIN appointments a ON a.checkout_id=c.id WHERE c.id=:id', id=id))

def expire(s, pid, slot_id):
    rows = many(s, "SELECT id FROM booking_checkouts WHERE status='HELD' AND expires_at<=clock_timestamp() AND (patient_id=:p OR slot_id=:sl) ORDER BY id FOR UPDATE", p=pid, sl=slot_id)
    for r in rows:
        execute(s, "UPDATE booking_checkouts SET status='EXPIRED',updated_at=now() WHERE id=:id AND status='HELD' AND expires_at<=clock_timestamp()", id=r['id'])

def patient_overlap(s, p, slot, exclude=None):
    return one(s, "SELECT 1 FROM appointments WHERE patient_id=:p AND status<>'CANCELLED' AND start_at<:end AND end_at>:start AND (CAST(:exclude AS uuid) IS NULL OR id<>:exclude)", p=p, end=slot['end_at'], start=slot['start_at'], exclude=exclude)

@router.post('', status_code=201, response_model=CheckoutOut)
def create(data: SlotRef, key: Key, u=Depends(principal)):
    role(u, 'PATIENT')
    limit('checkout', u['id'], 10, 60)
    h = fingerprint(data.model_dump())
    pid = u['patient_id']
    with tx() as s:
        old = one(s, 'SELECT * FROM booking_checkouts WHERE patient_id=:p AND idempotency_key=:key', p=pid, key=key)
        if old:
            require(old['request_hash'] == h, 'Idempotency key reused with different input.')
            return checkout_view(s, old['id'])
        sl = found(one(s, 'SELECT * FROM appointment_slots WHERE id=:id', id=data.slot_id))
        sv = lock_catalogue(s, sl['doctor_id'], sl['service_id'])
        lock_patient(s, pid)
        sl = lock_slot(s, data.slot_id)
        old = one(s, 'SELECT * FROM booking_checkouts WHERE patient_id=:p AND idempotency_key=:key', p=pid, key=key)
        if old:
            require(old['request_hash'] == h, 'Idempotency key reused with different input.')
            return checkout_view(s, old['id'])
        expire(s, pid, sl['id'])
        now = clock(s)
        require(state(s, sl, now) == 'AVAILABLE' and sl['start_at'] <= now + HORIZON, 'Slot unavailable.')
        require(not one(s, "SELECT 1 FROM booking_checkouts WHERE patient_id=:p AND status='HELD'", p=pid), 'You already have a checkout.')
        require(not patient_overlap(s, pid, sl), 'Patient has overlapping appointment.')
        c = one(s, """INSERT INTO booking_checkouts(patient_id,slot_id,doctor_id,service_id,start_at_snapshot,end_at_snapshot,amount_minor,expires_at,idempotency_key,request_hash)
        VALUES(:p,:sl,:d,:sv,:start,:end,:amount,:expires,:key,:hash) RETURNING *""", p=pid, sl=sl['id'], d=sl['doctor_id'], sv=sl['service_id'], start=sl['start_at'], end=sl['end_at'], amount=sv['price_minor'], expires=now + HOLD, key=key, hash=h)
        execute(s, 'INSERT INTO payment_transactions(checkout_id,provider_reference,amount_minor) VALUES(:id,:ref,:amount)', id=c['id'], ref=str(c['id']), amount=c['amount_minor'])
        audit(s, u['id'], 'CHECKOUT_CREATED', 'checkout', c['id'])
        return checkout_view(s, c['id'])

@router.get('', response_model=list[CheckoutOut])
def list_checkouts(limit: int=20, offset: int=0, u=Depends(principal)):
    role(u, 'PATIENT')
    require(1 <= limit <= 100 and offset >= 0, 'Invalid pagination.', 422, 'INVALID_PAGE')
    with tx() as s:
        ids = many(s, 'SELECT id FROM booking_checkouts WHERE patient_id=:p ORDER BY created_at DESC,id LIMIT :lim OFFSET :off', p=u['patient_id'], lim=limit, off=offset)
        return [checkout_view(s, r['id']) for r in ids]

@router.get('/{id}', response_model=CheckoutOut)
def get(id: UUID, u=Depends(principal)):
    with tx() as s:
        owner_checkout(s, id, u)
        return checkout_view(s, id)

@router.delete('/{id}', response_model=CheckoutOut)
def release(id: UUID, u=Depends(principal)):
    with tx() as s:
        c = owner_checkout(s, id, u)
        lock_patient(s, c['patient_id'])
        lock_slot(s, c['slot_id'])
        c = found(one(s, 'SELECT * FROM booking_checkouts WHERE id=:id FOR UPDATE', id=id))
        if c['status'] == 'HELD':
            execute(s, "UPDATE booking_checkouts SET status='RELEASED',updated_at=now() WHERE id=:id", id=id)
            execute(s, "UPDATE payment_transactions SET next_check_at=now() WHERE checkout_id=:id AND status NOT IN ('CAPTURED','CLOSED_UNPAID')", id=id)
            audit(s, u['id'], 'CHECKOUT_RELEASED', 'checkout', id)
        return checkout_view(s, id)

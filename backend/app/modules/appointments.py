from uuid import UUID
from datetime import date, datetime, timedelta
from typing import Literal
from fastapi import APIRouter, Depends
from backend.app.core.security import principal, role
from backend.app.core.errors import require
from backend.app.core.rules import transition_allowed, fingerprint, TZ
from backend.app.db.session import tx, one, many, execute, clock
from backend.app.modules.common import found, audit, notify, patient_user
from backend.app.modules.booking import Key, lock_patient, patient_overlap
from backend.app.modules.slots import lock_catalogue, lock_slot, state
from backend.app.modules.schemas import Cancel, Reschedule, AppointmentOut, AppointmentPage
router = APIRouter(prefix='/appointments', tags=['Appointments'])
BASE = "SELECT a.*,d.first_name||' '||d.last_name AS doctor_name,p.first_name||' '||p.last_name AS patient_name,sv.name AS service_name FROM appointments a JOIN doctors d ON d.id=a.doctor_id JOIN patients p ON p.id=a.patient_id JOIN services sv ON sv.id=a.service_id"

def scope(u):
    if u['role'] == 'PATIENT':
        return ('a.patient_id=:owner', u['patient_id'])
    if u['role'] == 'DOCTOR':
        return ('a.doctor_id=:owner', u['doctor_id'])
    role(u, 'STAFF', 'ADMIN')
    return ('CAST(:owner AS uuid) IS NULL', None)

def visible(s, id, u):
    where, owner = scope(u)
    return found(one(s, BASE + ' WHERE a.id=:id AND ' + where, id=id, owner=owner))

@router.get('', response_model=AppointmentPage)
def list_appointments(status: Literal['CONFIRMED', 'CHECKED_IN', 'IN_PROGRESS', 'COMPLETED', 'CANCELLED', 'NO_SHOW'] | None=None, day: date | None=None, doctor_id: UUID | None=None, limit: int=20, offset: int=0, u=Depends(principal)):
    require(1 <= limit <= 100 and offset >= 0, 'Invalid pagination.', 422, 'INVALID_PAGE')
    where, owner = scope(u)
    start = datetime.combine(day, datetime.min.time(), TZ) if day else None
    where += ' AND (CAST(:status AS text) IS NULL OR a.status::text=:status) AND (CAST(:start AS timestamptz) IS NULL OR (a.start_at>=:start AND a.start_at<:end)) AND (CAST(:doctor AS uuid) IS NULL OR a.doctor_id=:doctor)'
    p = dict(owner=owner, status=status, start=start, end=start + timedelta(days=1) if start else None, doctor=doctor_id)
    with tx() as s:
        total = one(s, 'SELECT count(*) AS n FROM appointments a WHERE ' + where, **p)['n']
        rows = many(s, BASE + ' WHERE ' + where + ' ORDER BY a.start_at DESC,a.id LIMIT :lim OFFSET :off', **p, lim=limit, off=offset)
        return {'items': rows, 'total': total, 'limit': limit, 'offset': offset}

@router.get('/{id}', response_model=AppointmentOut)
def detail(id: UUID, u=Depends(principal)):
    with tx() as s:
        return visible(s, id, u)

def event(s, u, a, action, meta, key=None, h=None):
    name = 'APPOINTMENT_' + action
    audit(s, u['id'], name, 'appointment', a['id'], meta, key, h)
    if action in ('CANCELLED', 'RESCHEDULED'):
        notify(s, name, patient_user(s, a['patient_id']), appointment=a['id'], key=f"appointment:{a['id']}:{action}:{(fingerprint(key) if key else 'once')}", payload={'number': a['appointment_number'], 'start_at': a['start_at'], 'end_at': a['end_at'], 'reason': meta.get('reason')})

@router.post('/{id}/cancel', response_model=AppointmentOut)
def cancel(id: UUID, data: Cancel, u=Depends(principal)):
    role(u, 'PATIENT', 'STAFF', 'ADMIN')
    require(not data.withdraw_slot or u['role'] in ('STAFF', 'ADMIN'), 'Permission denied.', 403, 'FORBIDDEN')
    with tx() as s:
        old = visible(s, id, u)
        lock_patient(s, old['patient_id'])
        sl = lock_slot(s, old['slot_id'])
        a = found(one(s, 'SELECT * FROM appointments WHERE id=:id FOR UPDATE', id=id))
        require(a['slot_id'] == sl['id'], 'Appointment changed; retry.')
        if a['status'] == 'CANCELLED':
            return a
        require(transition_allowed('cancel', a['status'], u['role'], a['start_at'], a['end_at'], clock(s)), 'Cancellation not permitted.')
        r = one(s, "UPDATE appointments SET status='CANCELLED',cancellation_reason=:reason,updated_at=now() WHERE id=:id RETURNING *", id=id, reason=data.reason)
        if data.withdraw_slot:
            execute(s, 'UPDATE appointment_slots SET is_withdrawn=true,updated_at=now() WHERE id=:id', id=sl['id'])
        execute(s, "UPDATE payment_transactions SET refund_status='REQUIRED',updated_at=now() WHERE checkout_id=:id AND status='CAPTURED' AND refund_status='NOT_REQUIRED'", id=a['checkout_id'])
        event(s, u, r, 'CANCELLED', {'old_status': a['status'], 'new_status': 'CANCELLED', 'reason': data.reason, 'withdraw_slot': data.withdraw_slot})
        return r

@router.post('/{id}/reschedule', response_model=AppointmentOut)
def reschedule(id: UUID, data: Reschedule, key: Key, u=Depends(principal)):
    role(u, 'PATIENT', 'STAFF')
    h = fingerprint({'id': id, **data.model_dump()})
    with tx() as s:
        old = visible(s, id, u)
        lock_catalogue(s, old['doctor_id'], old['service_id'])
        lock_patient(s, old['patient_id'])
        prior = one(s, "SELECT * FROM audit_logs WHERE actor_user_id=:actor AND action='APPOINTMENT_RESCHEDULED' AND operation_key=:key", actor=u['id'], key=key)
        if prior:
            require(prior['request_hash'] == h, 'Idempotency key reused.')
            return prior['metadata']['result']
        require(data.slot_id != old['slot_id'], 'Choose a different slot.')
        slots = {sid: lock_slot(s, sid) for sid in sorted({old['slot_id'], data.slot_id})}
        target = slots[data.slot_id]
        a = found(one(s, 'SELECT * FROM appointments WHERE id=:id FOR UPDATE', id=id))
        require(a['slot_id'] == data.expected_slot_id == old['slot_id'], 'Appointment changed; refresh.')
        require(transition_allowed('reschedule', a['status'], u['role'], a['start_at'], a['end_at'], clock(s)), 'Rescheduling not permitted.')
        require(target['doctor_id'] == a['doctor_id'] and target['service_id'] == a['service_id'] and (target['duration_minutes'] == a['service_duration_minutes']), 'Same doctor, service and duration required.')
        require(state(s, target) == 'AVAILABLE' and (not patient_overlap(s, a['patient_id'], target, id)), 'Target unavailable or patient overlap.')
        r = one(s, 'UPDATE appointments SET slot_id=:sl,start_at=:start,end_at=:end,updated_at=now() WHERE id=:id RETURNING *', id=id, sl=target['id'], start=target['start_at'], end=target['end_at'])
        event(s, u, r, 'RESCHEDULED', {'old_slot': a['slot_id'], 'new_slot': target['id'], 'old_start': a['start_at'], 'new_start': r['start_at'], 'reason': data.reason, 'result': r}, key, h)
        return r

@router.post('/{id}/{action}', response_model=AppointmentOut)
def transition(id: UUID, action: Literal['check-in', 'start', 'complete', 'no-show'], u=Depends(principal)):
    role(u, 'STAFF' if action in ('check-in', 'no-show') else 'DOCTOR')
    with tx() as s:
        visible(s, id, u)
        a = found(one(s, 'SELECT * FROM appointments WHERE id=:id FOR UPDATE', id=id))
        require(transition_allowed(action, a['status'], u['role'], a['start_at'], a['end_at'], clock(s)), 'Invalid appointment transition.')
        status = {'check-in': 'CHECKED_IN', 'start': 'IN_PROGRESS', 'complete': 'COMPLETED', 'no-show': 'NO_SHOW'}[action]
        r = one(s, 'UPDATE appointments SET status=:status,updated_at=now() WHERE id=:id RETURNING *', status=status, id=id)
        event(s, u, r, 'STATUS_CHANGED', {'old_status': a['status'], 'new_status': status})
        return r

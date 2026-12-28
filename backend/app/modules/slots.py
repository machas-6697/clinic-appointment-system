"""Implementation notes:
Shared catalogue locks block admin changes while permitting parallel bookings.
All catalogue writers acquire department/service/doctor rows in this order."""
from datetime import date, datetime, timedelta
from uuid import UUID
from fastapi import APIRouter, Depends, Query
from backend.app.core.security import principal, role
from backend.app.core.errors import require
from backend.app.core.rules import slot_time, TZ, LEAD
from backend.app.db.session import tx, one, many, execute, clock
from backend.app.modules.common import found, audit
from backend.app.modules.schemas import SlotCreate, SlotUpdate, SlotOut
router = APIRouter(tags=['Catalogue and slots'])

def lock_catalogue(s, did, sid):
    d = found(one(s, 'SELECT department_id FROM doctors WHERE id=:id', id=did))
    dept = found(one(s, 'SELECT * FROM departments WHERE id=:id FOR SHARE', id=d['department_id']))
    service = found(one(s, 'SELECT * FROM services WHERE id=:id FOR SHARE', id=sid))
    doctor = found(one(s, 'SELECT * FROM doctors WHERE id=:id FOR SHARE', id=did))
    require(doctor['department_id'] == dept['id'], 'Catalogue changed; retry.')
    assignment = one(s, 'SELECT * FROM doctor_services WHERE doctor_id=:d AND service_id=:service_id', d=did, service_id=sid)
    require(dept['is_active'] and service['is_active'] and doctor['is_active'] and assignment and assignment['is_active'], 'Doctor or service is inactive.')
    return service

def lock_slot(s, slot_id):
    return found(one(s, 'SELECT * FROM appointment_slots WHERE id=:id FOR UPDATE', id=slot_id))

def state(s, slot, now=None):
    now = now or clock(s)
    if slot['is_withdrawn']:
        return 'WITHDRAWN'
    if one(s, "SELECT 1 FROM appointments WHERE slot_id=:id AND status<>'CANCELLED'", id=slot['id']):
        return 'BOOKED'
    if slot['start_at'] < now + LEAD:
        return 'EXPIRED'
    active = one(s, 'SELECT 1 FROM doctors d JOIN departments dp ON dp.id=d.department_id JOIN doctor_services ds ON ds.doctor_id=d.id JOIN services sv ON sv.id=ds.service_id WHERE d.id=:d AND sv.id=:sv AND d.is_active AND dp.is_active AND ds.is_active AND sv.is_active', d=slot['doctor_id'], sv=slot['service_id'])
    if not active:
        return 'WITHDRAWN'
    if one(s, "SELECT 1 FROM booking_checkouts WHERE slot_id=:id AND status='HELD' AND expires_at>:now", id=slot['id'], now=now):
        return 'HELD'
    return 'AVAILABLE'

def free_for_edit(s, slot):
    require(not slot['is_withdrawn'] and slot['start_at'] > clock(s), 'Slot not editable.')
    require(not one(s, "SELECT 1 FROM appointments WHERE slot_id=:id AND status<>'CANCELLED'", id=slot['id']), 'Slot booked.')
    require(not one(s, "SELECT 1 FROM booking_checkouts WHERE slot_id=:id AND status='HELD' AND expires_at>clock_timestamp()", id=slot['id']), 'Slot held.')

def list_slots(s, did, day, service_id=None, own=False):
    start = datetime.combine(day, datetime.min.time(), TZ)
    end = start + timedelta(days=1)
    rows = many(s, 'SELECT sl.*,sv.name AS service_name,sv.price_minor FROM appointment_slots sl JOIN services sv ON sv.id=sl.service_id WHERE sl.doctor_id=:d AND sl.start_at>=:start AND sl.start_at<:end AND (CAST(:sv AS uuid) IS NULL OR sl.service_id=:sv) ORDER BY sl.start_at', d=did, start=start, end=end, sv=service_id)
    for r in rows:
        r['availability'] = state(s, r)
    return rows if own else [r for r in rows if r['availability'] not in ('WITHDRAWN', 'EXPIRED') and r['start_at'] >= clock(s) + LEAD]

@router.get('/departments')
def departments(u=Depends(principal)):
    with tx() as s:
        return many(s, 'SELECT * FROM departments WHERE is_active ORDER BY name')

@router.get('/services')
def services(u=Depends(principal)):
    with tx() as s:
        return many(s, 'SELECT * FROM services WHERE is_active ORDER BY name')

@router.get('/services/{id}')
def service(id: UUID, u=Depends(principal)):
    with tx() as s:
        return found(one(s, 'SELECT * FROM services WHERE id=:id AND is_active', id=id))

@router.get('/doctors')
def doctors(service_id: UUID | None=None, u=Depends(principal)):
    with tx() as s:
        return many(s, 'SELECT d.id,d.first_name,d.last_name,d.specialization,d.license_number,dp.name AS department FROM doctors d JOIN departments dp ON dp.id=d.department_id WHERE d.is_active AND dp.is_active AND (CAST(:sv AS uuid) IS NULL OR EXISTS(SELECT 1 FROM doctor_services ds JOIN services sv ON sv.id=ds.service_id WHERE ds.doctor_id=d.id AND ds.service_id=:sv AND ds.is_active AND sv.is_active)) ORDER BY d.last_name,d.first_name,d.id', sv=service_id)

@router.get('/doctors/{id}')
def doctor(id: UUID, u=Depends(principal)):
    with tx() as s:
        return found(one(s, 'SELECT d.id,d.first_name,d.last_name,d.specialization,d.license_number,dp.name AS department FROM doctors d JOIN departments dp ON dp.id=d.department_id WHERE d.id=:id AND d.is_active AND dp.is_active', id=id))

@router.get('/doctors/{id}/services')
def doctor_services(id: UUID, u=Depends(principal)):
    with tx() as s:
        return many(s, 'SELECT sv.* FROM services sv JOIN doctor_services ds ON ds.service_id=sv.id JOIN doctors d ON d.id=ds.doctor_id JOIN departments dp ON dp.id=d.department_id WHERE d.id=:id AND sv.is_active AND ds.is_active AND d.is_active AND dp.is_active ORDER BY sv.name', id=id)

@router.get('/doctors/{id}/slots', response_model=list[SlotOut])
def availability(id: UUID, date: date, service_id: UUID | None=None, u=Depends(principal)):
    with tx() as s:
        return list_slots(s, id, date, service_id)

@router.get('/me/slots', response_model=list[SlotOut])
def my_slots(date: date, u=Depends(principal)):
    role(u, 'DOCTOR')
    with tx() as s:
        return list_slots(s, u['doctor_id'], date, own=True)

@router.post('/slots', status_code=201, response_model=SlotOut)
def create(data: SlotCreate, u=Depends(principal)):
    role(u, 'DOCTOR')
    with tx() as s:
        sv = lock_catalogue(s, u['doctor_id'], data.service_id)
        end = slot_time(data.start_at, sv['duration_minutes'], clock(s))
        row = one(s, 'INSERT INTO appointment_slots(doctor_id,service_id,start_at,end_at,duration_minutes) VALUES(:d,:sv,:start,:end,:duration) RETURNING *', d=u['doctor_id'], sv=data.service_id, start=data.start_at, end=end, duration=sv['duration_minutes'])
        audit(s, u['id'], 'SLOT_CREATED', 'slot', row['id'])
        return row

@router.patch('/slots/{id}', response_model=SlotOut)
def edit(id: UUID, data: SlotUpdate, u=Depends(principal)):
    role(u, 'DOCTOR')
    with tx() as s:
        old = found(one(s, 'SELECT * FROM appointment_slots WHERE id=:id AND doctor_id=:d', id=id, d=u['doctor_id']))
        sv = lock_catalogue(s, old['doctor_id'], old['service_id'])
        slot = lock_slot(s, id)
        free_for_edit(s, slot)
        end = slot_time(data.start_at, sv['duration_minutes'], clock(s))
        row = one(s, 'UPDATE appointment_slots SET start_at=:start,end_at=:end,duration_minutes=:duration,updated_at=now() WHERE id=:id RETURNING *', start=data.start_at, end=end, duration=sv['duration_minutes'], id=id)
        audit(s, u['id'], 'SLOT_UPDATED', 'slot', id, {'old_start': slot['start_at'], 'new_start': data.start_at})
        return row

@router.delete('/slots/{id}')
def withdraw(id: UUID, u=Depends(principal)):
    role(u, 'DOCTOR', 'ADMIN')
    with tx() as s:
        slot = lock_slot(s, id)
        require(u['role'] == 'ADMIN' or slot['doctor_id'] == u['doctor_id'], 'Resource not found.', 404, 'NOT_FOUND')
        if not slot['is_withdrawn']:
            free_for_edit(s, slot)
            execute(s, 'UPDATE appointment_slots SET is_withdrawn=true,updated_at=now() WHERE id=:id', id=id)
            audit(s, u['id'], 'SLOT_WITHDRAWN', 'slot', id)
        return {'withdrawn': True}

"""Implementation notes:
table names come exclusively from internal call sites.
Called after acquiring exclusive catalogue rows. Booking takes shared locks."""
from uuid import UUID
from fastapi import APIRouter, Depends
from backend.app.core.security import principal, role, hash_password
from backend.app.core.errors import require
from backend.app.db.session import tx, one, many, execute
from backend.app.modules.common import found, audit
from backend.app.modules.schemas import Department, Service, DoctorCreate, DoctorUpdate, StaffCreate, Active, Assignments, PasswordReset
router = APIRouter(prefix='/admin', tags=['Administration'])

def admin(u=Depends(principal)):
    role(u, 'ADMIN')
    return u

def lock(s, table, id):
    return found(one(s, f'SELECT * FROM {table} WHERE id=:id FOR UPDATE', id=id))

def resolve_free_slots(s, where, **p):
    require(not one(s, f"SELECT 1 FROM appointment_slots sl JOIN appointments a ON a.slot_id=sl.id WHERE ({where}) AND a.status IN ('CONFIRMED','CHECKED_IN','IN_PROGRESS') LIMIT 1", **p), 'Resolve outstanding appointments first.')
    require(not one(s, f"SELECT 1 FROM appointment_slots sl JOIN booking_checkouts c ON c.slot_id=sl.id WHERE ({where}) AND c.status='HELD' AND c.expires_at>clock_timestamp() LIMIT 1", **p), 'Resolve active checkouts first.')
    execute(s, f"UPDATE appointment_slots sl SET is_withdrawn=true,updated_at=now() WHERE ({where}) AND sl.start_at>clock_timestamp() AND NOT sl.is_withdrawn AND NOT EXISTS(SELECT 1 FROM appointments a WHERE a.slot_id=sl.id AND a.status<>'CANCELLED')", **p)

@router.get('/departments')
def departments(u=Depends(admin)):
    with tx() as s:
        return many(s, 'SELECT * FROM departments ORDER BY name')

@router.post('/departments', status_code=201)
def create_dept(data: Department, u=Depends(admin)):
    with tx() as s:
        r = one(s, 'INSERT INTO departments(name,description,is_active) VALUES(:name,:description,:is_active) RETURNING *', **data.model_dump())
        audit(s, u['id'], 'DEPARTMENT_CREATED', 'department', r['id'])
        return r

@router.patch('/departments/{id}')
def update_dept(id: UUID, data: Department, u=Depends(admin)):
    with tx() as s:
        lock(s, 'departments', id)
        if not data.is_active:
            resolve_free_slots(s, 'sl.doctor_id IN (SELECT id FROM doctors WHERE department_id=:id)', id=id)
        r = one(s, 'UPDATE departments SET name=:name,description=:description,is_active=:is_active,updated_at=now() WHERE id=:id RETURNING *', id=id, **data.model_dump())
        audit(s, u['id'], 'DEPARTMENT_UPDATED', 'department', id)
        return r

@router.get('/services')
def services(u=Depends(admin)):
    with tx() as s:
        return many(s, 'SELECT * FROM services ORDER BY name')

@router.post('/services', status_code=201)
def create_service(data: Service, u=Depends(admin)):
    with tx() as s:
        r = one(s, 'INSERT INTO services(name,description,is_active,duration_minutes,price_minor) VALUES(:name,:description,:is_active,:duration_minutes,:price_minor) RETURNING *', **data.model_dump())
        audit(s, u['id'], 'SERVICE_CREATED', 'service', r['id'])
        return r

@router.patch('/services/{id}')
def update_service(id: UUID, data: Service, u=Depends(admin)):
    with tx() as s:
        old = lock(s, 'services', id)
        if not data.is_active or old['duration_minutes'] != data.duration_minutes:
            resolve_free_slots(s, 'sl.service_id=:id', id=id)
        r = one(s, 'UPDATE services SET name=:name,description=:description,is_active=:is_active,duration_minutes=:duration_minutes,price_minor=:price_minor,updated_at=now() WHERE id=:id RETURNING *', id=id, **data.model_dump())
        audit(s, u['id'], 'SERVICE_UPDATED', 'service', id)
        return r

@router.get('/doctors')
def doctors(u=Depends(admin)):
    with tx() as s:
        rows = many(s, 'SELECT d.*,u.email,u.is_active AS account_active FROM doctors d JOIN users u ON u.id=d.user_id ORDER BY d.last_name,d.id')
        for r in rows:
            r['service_ids'] = [x['service_id'] for x in many(s, 'SELECT service_id FROM doctor_services WHERE doctor_id=:id AND is_active', id=r['id'])]
        return rows

@router.post('/doctors', status_code=201)
def create_doctor(data: DoctorCreate, u=Depends(admin)):
    pw = hash_password(data.temporary_password)
    with tx() as s:
        require(lock(s, 'departments', data.department_id)['is_active'], 'Department inactive.')
        ids = sorted(set(data.service_ids))
        for sid in ids:
            require(lock(s, 'services', sid)['is_active'], 'Service inactive.')
        uid = one(s, "INSERT INTO users(email,password_hash,role,must_change_password) VALUES(:email,:pw,'DOCTOR',true) RETURNING id", email=str(data.email).lower(), pw=pw)['id']
        r = one(s, 'INSERT INTO doctors(user_id,department_id,first_name,last_name,specialization,license_number) VALUES(:uid,:department_id,:first_name,:last_name,:specialization,:license_number) RETURNING *', uid=uid, **data.model_dump(exclude={'email', 'temporary_password', 'service_ids'}))
        for sid in ids:
            execute(s, 'INSERT INTO doctor_services(doctor_id,service_id) VALUES(:d,:sv)', d=r['id'], sv=sid)
        audit(s, u['id'], 'DOCTOR_CREATED', 'doctor', r['id'])
        return r

@router.patch('/doctors/{id}')
def update_doctor(id: UUID, data: DoctorUpdate, u=Depends(admin)):
    with tx() as s:
        old = found(one(s, 'SELECT * FROM doctors WHERE id=:id', id=id))
        for dep in sorted({old['department_id'], data.department_id}):
            r = lock(s, 'departments', dep)
            if dep == data.department_id:
                require(r['is_active'], 'Department inactive.')
        d = lock(s, 'doctors', id)
        require(d['department_id'] == old['department_id'], 'Doctor changed; retry.')
        r = one(s, 'UPDATE doctors SET department_id=:department_id,first_name=:first_name,last_name=:last_name,specialization=:specialization,license_number=:license_number,updated_at=now() WHERE id=:id RETURNING *', id=id, **data.model_dump())
        audit(s, u['id'], 'DOCTOR_UPDATED', 'doctor', id)
        return r

@router.put('/doctors/{id}/services')
def assignments(id: UUID, data: Assignments, u=Depends(admin)):
    with tx() as s:
        existing = {r['service_id'] for r in many(s, 'SELECT service_id FROM doctor_services WHERE doctor_id=:id AND is_active', id=id)}
        target = set(data.service_ids)
        for sid in sorted(existing | target):
            sv = lock(s, 'services', sid)
            if sid in target:
                require(sv['is_active'], 'Service inactive.')
        lock(s, 'doctors', id)
        require(existing == {r['service_id'] for r in many(s, 'SELECT service_id FROM doctor_services WHERE doctor_id=:id AND is_active', id=id)}, 'Assignments changed; retry.')
        for sid in sorted(existing - target):
            resolve_free_slots(s, 'sl.doctor_id=:d AND sl.service_id=:sv', d=id, sv=sid)
            execute(s, 'UPDATE doctor_services SET is_active=false,updated_at=now() WHERE doctor_id=:d AND service_id=:sv', d=id, sv=sid)
        for sid in sorted(target):
            execute(s, 'INSERT INTO doctor_services(doctor_id,service_id) VALUES(:d,:sv) ON CONFLICT(doctor_id,service_id) DO UPDATE SET is_active=true,updated_at=now()', d=id, sv=sid)
        audit(s, u['id'], 'DOCTOR_SERVICES_UPDATED', 'doctor', id, {'services': list(target)})
        return {'service_ids': list(target)}

def doctor_active(id, active, u):
    with tx() as s:
        old = found(one(s, 'SELECT * FROM doctors WHERE id=:id', id=id))
        lock(s, 'users', old['user_id'])
        dep = lock(s, 'departments', old['department_id'])
        d = lock(s, 'doctors', id)
        require(d['department_id'] == dep['id'], 'Doctor changed; retry.')
        if active:
            require(dep['is_active'], 'Department inactive.')
        else:
            resolve_free_slots(s, 'sl.doctor_id=:id', id=id)
        execute(s, 'UPDATE doctors SET is_active=:active,updated_at=now() WHERE id=:id', active=active, id=id)
        execute(s, 'UPDATE users SET is_active=:active,updated_at=now() WHERE id=:id', active=active, id=d['user_id'])
        audit(s, u['id'], 'DOCTOR_ACTIVATED' if active else 'DOCTOR_DEACTIVATED', 'doctor', id)
        return {'is_active': active}

@router.post('/doctors/{id}/activate')
def activate(id: UUID, u=Depends(admin)):
    return doctor_active(id, True, u)

@router.post('/doctors/{id}/deactivate')
def deactivate(id: UUID, u=Depends(admin)):
    return doctor_active(id, False, u)

@router.get('/staff')
def staff(u=Depends(admin)):
    with tx() as s:
        return many(s, "SELECT id,email,is_active,must_change_password,created_at FROM users WHERE role='STAFF' ORDER BY email")

@router.post('/staff', status_code=201)
def create_staff(data: StaffCreate, u=Depends(admin)):
    with tx() as s:
        r = one(s, "INSERT INTO users(email,password_hash,role,must_change_password) VALUES(:email,:pw,'STAFF',true) RETURNING id,email,is_active", email=str(data.email).lower(), pw=hash_password(data.temporary_password))
        audit(s, u['id'], 'STAFF_CREATED', 'user', r['id'])
        return r

@router.patch('/staff/{id}')
def update_staff(id: UUID, data: Active, u=Depends(admin)):
    with tx() as s:
        row = lock(s, 'users', id)
        require(row['role'] == 'STAFF', 'Resource not found.', 404, 'NOT_FOUND')
        execute(s, 'UPDATE users SET is_active=:active,updated_at=now() WHERE id=:id', active=data.is_active, id=id)
        audit(s, u['id'], 'STAFF_UPDATED', 'user', id, {'active': data.is_active})
        return {'is_active': data.is_active}

@router.post('/users/{id}/reset-password')
def reset(id: UUID, data: PasswordReset, u=Depends(admin)):
    with tx() as s:
        row = lock(s, 'users', id)
        require(row['role'] in ('DOCTOR', 'STAFF'), 'Permission denied.', 403, 'FORBIDDEN')
        execute(s, 'UPDATE users SET password_hash=:pw,must_change_password=true,updated_at=now() WHERE id=:id', pw=hash_password(data.temporary_password), id=id)
        audit(s, u['id'], 'PASSWORD_RESET', 'user', id)
        return {'changed': True}

@router.get('/audit-logs')
def audits(limit: int=20, offset: int=0, u=Depends(admin)):
    require(1 <= limit <= 100 and offset >= 0, 'Invalid pagination.', 422, 'INVALID_PAGE')
    with tx() as s:
        return many(s, 'SELECT * FROM audit_logs ORDER BY created_at DESC,id LIMIT :lim OFFSET :off', lim=limit, off=offset)

@router.get('/notifications')
def notifications(limit: int=20, offset: int=0, u=Depends(admin)):
    require(1 <= limit <= 100 and offset >= 0, 'Invalid pagination.', 422, 'INVALID_PAGE')
    with tx() as s:
        return many(s, 'SELECT id,notification_type,status,attempts,last_error,created_at FROM notification_outbox ORDER BY created_at DESC,id LIMIT :lim OFFSET :off', lim=limit, off=offset)

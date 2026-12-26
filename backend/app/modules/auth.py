from fastapi import APIRouter, Depends, Request
from backend.app.core.security import hash_password, verify_password, token, identity, limit, DUMMY_HASH
from backend.app.core.errors import require
from backend.app.db.session import tx, one, execute
from backend.app.modules.common import audit
from backend.app.modules.schemas import Login, Register, ChangePassword, PrincipalOut, TokenOut
router = APIRouter(prefix='/auth', tags=['Authentication'])

@router.post('/register', status_code=201)
def register(data: Register, request: Request):
    limit('register', request.client.host if request.client else 'local', 10, 3600)
    hashed = hash_password(data.password)
    with tx() as s:
        u = one(s, "INSERT INTO users(email,password_hash,role) VALUES(:email,:pw,'PATIENT') RETURNING id", email=str(data.email).lower(), pw=hashed)
        p = one(s, 'INSERT INTO patients(user_id,first_name,last_name,date_of_birth,phone) VALUES(:uid,:first_name,:last_name,:date_of_birth,:phone) RETURNING id', uid=u['id'], **data.model_dump(exclude={'email', 'password'}))
        audit(s, u['id'], 'PATIENT_REGISTERED', 'patient', p['id'])
    return {'id': u['id']}

@router.post('/login', response_model=TokenOut)
def login(data: Login, request: Request):
    email = str(data.email).lower()
    limit('login-account', email, 10, 300)
    limit('login-ip', request.client.host if request.client else 'local', 60, 300)
    with tx() as s:
        u = one(s, 'SELECT * FROM users WHERE lower(email)=:email', email=email)
    valid = verify_password(data.password, u['password_hash'] if u else DUMMY_HASH)
    require(valid and u and u['is_active'], 'Invalid credentials.', 401, 'INVALID_CREDENTIALS')
    return {'access_token': token(u['id']), 'token_type': 'bearer', 'must_change_password': u['must_change_password']}

@router.get('/me', response_model=PrincipalOut)
def me(u=Depends(identity)):
    return u

@router.post('/change-password')
def change(data: ChangePassword, u=Depends(identity)):
    limit('password', u['id'], 10, 300)
    with tx() as s:
        row = one(s, 'SELECT password_hash,is_active FROM users WHERE id=:id FOR UPDATE', id=u['id'])
        require(row['is_active'] and verify_password(data.current_password, row['password_hash']), 'Invalid current credentials.', 401, 'INVALID_CREDENTIALS')
        require(data.current_password != data.new_password, 'Choose a different password.', 422, 'INVALID_PASSWORD')
        execute(s, 'UPDATE users SET password_hash=:pw,must_change_password=false,updated_at=now() WHERE id=:id', pw=hash_password(data.new_password), id=u['id'])
        audit(s, u['id'], 'PASSWORD_CHANGED', 'user', u['id'])
    return {'changed': True}

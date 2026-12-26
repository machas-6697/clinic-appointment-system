from datetime import datetime, timedelta, timezone
from functools import lru_cache
import hashlib
import jwt
from argon2 import PasswordHasher
from argon2.exceptions import VerificationError, InvalidHashError
from fastapi import Depends
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from backend.app.core.config import settings
from backend.app.core.errors import require, DomainError
from backend.app.db.session import tx, one
hasher = PasswordHasher()
DUMMY_HASH = hasher.hash('dummy-password-not-a-user')
bearer = HTTPBearer(auto_error=False)

def hash_password(password):
    return hasher.hash(password)

def verify_password(password, encoded):
    try:
        return hasher.verify(encoded, password)
    except (VerificationError, InvalidHashError):
        return False

def token(user_id):
    now = datetime.now(timezone.utc)
    return jwt.encode({'sub': str(user_id), 'iss': 'clinic-api', 'aud': 'clinic-app', 'iat': now, 'exp': now + timedelta(minutes=30)}, settings().jwt_secret.get_secret_value(), algorithm='HS256')

def identity(credentials: HTTPAuthorizationCredentials | None=Depends(bearer)):
    try:
        if credentials is None:
            raise ValueError()
        from uuid import UUID
        uid = UUID(jwt.decode(credentials.credentials, settings().jwt_secret.get_secret_value(), algorithms=['HS256'], issuer='clinic-api', audience='clinic-app', options={'require': ['sub', 'iat', 'exp', 'iss', 'aud']})['sub'])
    except (jwt.PyJWTError, ValueError, TypeError):
        raise DomainError(401, 'UNAUTHENTICATED', 'Sign in again.') from None
    with tx() as s:
        u = one(s, """SELECT u.id,u.email,u.role,u.is_active,u.must_change_password,p.id AS patient_id,d.id AS doctor_id
        FROM users u LEFT JOIN patients p ON p.user_id=u.id LEFT JOIN doctors d ON d.user_id=u.id WHERE u.id=:id""", id=uid)
    require(u and u['is_active'], 'Account unavailable.', 401, 'UNAUTHENTICATED')
    return u

def principal(u=Depends(identity)):
    require(not u['must_change_password'], 'Change temporary password first.', 403, 'PASSWORD_CHANGE_REQUIRED')
    return u

def role(u, *roles):
    require(u['role'] in roles, 'Permission denied.', 403, 'FORBIDDEN')

@lru_cache
def redis_client():
    import redis
    s = settings()
    return redis.Redis(host=s.redis_host, port=s.redis_port, password=s.redis_password.get_secret_value() or None, db=s.redis_db, socket_connect_timeout=2, socket_timeout=2, decode_responses=True)

def limit(kind, identity_key, maximum, seconds):
    from redis.exceptions import RedisError
    key = 'clinic:rate:' + kind + ':' + hashlib.sha256(str(identity_key).encode()).hexdigest()
    try:
        n = redis_client().eval("local n=redis.call('INCR',KEYS[1]); if n==1 then redis.call('EXPIRE',KEYS[1],ARGV[1]) end; return n", 1, key, seconds)
    except RedisError:
        raise DomainError(503, 'RATE_LIMIT_UNAVAILABLE', 'Rate limiter unavailable.') from None
    if n > maximum:
        err = DomainError(429, 'RATE_LIMITED', 'Too many requests; retry later.')
        err.retry_after = seconds
        raise err

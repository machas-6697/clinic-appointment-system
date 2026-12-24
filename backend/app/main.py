"""Implementation notes:
Never echo input values: they may contain passwords."""
from contextlib import asynccontextmanager
import logging, time, uuid
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.exceptions import RequestValidationError
from sqlalchemy.exc import DBAPIError, IntegrityError, TimeoutError
from backend.app.core.config import settings
from backend.app.core.errors import DomainError
from backend.app.core.security import redis_client
from backend.app.db.session import tx, execute
from backend.app.modules import auth, slots, admin, booking, appointments, payments, notifications
log = logging.getLogger('clinic.api')

@asynccontextmanager
async def lifespan(app):
    settings()
    yield
app = FastAPI(title='Clinic Appointment API', version='1.0.0', lifespan=lifespan)

@app.middleware('http')
async def correlation(request: Request, call_next):
    request.state.request_id = str(uuid.uuid4())
    start = time.monotonic()
    try:
        response = await call_next(request)
    except Exception:
        log.error('Unhandled request error id=%s', request.state.request_id)
        response = error(request, 500, 'INTERNAL_ERROR', 'Unexpected application error.')
    response.headers['X-Request-ID'] = request.state.request_id
    response.headers['Cache-Control'] = 'no-store'
    log.info('request_id=%s method=%s status=%s duration_ms=%d', request.state.request_id, request.method, response.status_code, (time.monotonic() - start) * 1000)
    return response

def error(request, status, code, message, headers=None):
    return JSONResponse(status_code=status, content={'error': {'code': code, 'message': message, 'request_id': getattr(request.state, 'request_id', 'unknown')}}, headers=headers)

@app.exception_handler(DomainError)
async def domain(request, exc):
    return error(request, exc.status, exc.code, exc.message, {'Retry-After': str(exc.retry_after or 60)} if exc.status == 429 else {'WWW-Authenticate': 'Bearer'} if exc.status == 401 else None)

@app.exception_handler(RequestValidationError)
async def validation(request, exc):
    fields = ', '.join(('.'.join(map(str, e['loc'])) for e in exc.errors()))
    return error(request, 422, 'VALIDATION_ERROR', 'Invalid fields: ' + fields)

@app.exception_handler(DBAPIError)
async def database_error(request, exc):
    code = getattr(exc.orig, 'sqlstate', None)
    if code in ('23505', '23P01', '23503', '23514'):
        return error(request, 409, 'DATABASE_CONFLICT', 'Database integrity rule rejected the operation.')
    if code in ('40P01', '55P03', '40001'):
        return error(request, 409, 'RETRY_TRANSACTION', 'Concurrent change; retry safely.')
    log.error('Database failure sqlstate=%s request_id=%s', code, request.state.request_id)
    return error(request, 503, 'DATABASE_UNAVAILABLE', 'Database operation unavailable.')

@app.exception_handler(TimeoutError)
async def pool_timeout(request, exc):
    return error(request, 503, 'DATABASE_BUSY', 'Database connections unavailable.')

@app.get('/health/live')
def live():
    return {'status': 'ok'}

@app.get('/health/ready')
def ready():
    try:
        with tx() as s:
            execute(s, 'SELECT 1 FROM users LIMIT 1')
        redis_client().ping()
    except Exception:
        raise DomainError(503, 'NOT_READY', 'PostgreSQL schema or Redis unavailable.') from None
    return {'status': 'ready'}
for router in (auth.router, slots.router, admin.router, booking.router, appointments.router, payments.router, notifications.router):
    app.include_router(router, prefix='/api/v1')

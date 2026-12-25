import json
from backend.app.db.session import one, execute
from backend.app.core.errors import require

def found(row):
    require(row is not None, 'Resource not found.', 404, 'NOT_FOUND')
    return row

def audit(s, actor, action, kind, rid, meta=None, key=None, request_hash=None):
    execute(s, """INSERT INTO audit_logs(actor_user_id,action,resource_type,resource_id,metadata,operation_key,request_hash)
    VALUES(:actor,:action,:kind,:rid,CAST(:meta AS jsonb),:key,:hash)""", actor=actor, action=action, kind=kind, rid=rid, meta=json.dumps(meta or {}, default=str), key=key, hash=request_hash)

def notify(s, kind, recipient, appointment=None, alert=None, key=None, payload=None):
    execute(s, """INSERT INTO notification_outbox(notification_type,recipient_user_id,appointment_id,alert_id,payload,deduplication_key)
    VALUES(:kind,:recipient,:appointment,:alert,CAST(:payload AS jsonb),:key) ON CONFLICT(deduplication_key) DO NOTHING""", kind=kind, recipient=recipient, appointment=appointment, alert=alert, payload=json.dumps(payload or {}, default=str), key=key)

def patient_user(s, pid):
    return found(one(s, 'SELECT user_id FROM patients WHERE id=:id', id=pid))['user_id']

from datetime import timedelta, datetime, timezone
from zoneinfo import ZoneInfo
import hashlib, json
from backend.app.core.errors import require
TZ = ZoneInfo('Asia/Kolkata')
HOLD = timedelta(minutes=20)
LEAD = timedelta(minutes=30)
HORIZON = timedelta(days=30)

def fingerprint(data):
    return hashlib.sha256(json.dumps(data, sort_keys=True, separators=(',', ':'), default=str).encode()).hexdigest()

def slot_time(start, duration, now):
    require(start.tzinfo is not None and start.utcoffset() is not None, 'Timezone offset required.', 422, 'INVALID_TIME')
    require(start.timestamp() % 900 == 0 and duration in (15, 30, 45, 60), 'Use 15-minute grid.', 422, 'INVALID_TIME')
    require(now + LEAD <= start <= now + HORIZON, 'Slot outside booking window.')
    return start + timedelta(minutes=duration)

def transition_allowed(action, status, actor, start, end, now):
    if action in ('cancel', 'reschedule'):
        return status == 'CONFIRMED' and (actor == 'ADMIN' and action == 'cancel' or (actor == 'STAFF' and now < start) or (actor == 'PATIENT' and now <= start - timedelta(hours=2)))
    return {'check-in': status == 'CONFIRMED' and actor == 'STAFF' and (start - LEAD <= now < end), 'start': status == 'CHECKED_IN' and actor == 'DOCTOR' and (now >= start), 'complete': status == 'IN_PROGRESS' and actor == 'DOCTOR', 'no-show': status == 'CONFIRMED' and actor == 'STAFF' and (now >= end)}.get(action, False)

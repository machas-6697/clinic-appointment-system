"""Implementation notes:
External verification happened before this transaction. A savepoint lets us
record the capture and refund requirement even if appointment insertion fails.
Observe closed provider links for another 24 hours; a manual
verification may still discover a late capture afterwards."""
from datetime import datetime, timedelta, timezone
from urllib.parse import urlparse
from uuid import UUID
from fastapi import APIRouter, Depends
from sqlalchemy.exc import IntegrityError
from backend.app.core.security import principal, role
from backend.app.core.config import settings
from backend.app.core.errors import require, DomainError
from backend.app.db.session import tx, one, many, execute, clock
from backend.app.modules.common import found, audit, notify, patient_user
from backend.app.modules.booking import owner_checkout, checkout_view, lock_patient, patient_overlap
from backend.app.modules.slots import lock_slot, lock_catalogue
from backend.app.integrations.razorpay import Razorpay
from backend.app.modules.schemas import CheckoutOut
router = APIRouter(tags=['Payments'])

def payment_row(s, id, lock=False):
    return found(one(s, 'SELECT * FROM payment_transactions WHERE checkout_id=:id' + (' FOR UPDATE' if lock else ''), id=id))

def retry_later(id, message):
    with tx() as s:
        execute(s, "UPDATE payment_transactions SET next_check_at=now()+interval '30 seconds',last_error=:err,updated_at=now() WHERE checkout_id=:id", id=id, err=message)

def link_valid(link, p):
    require(link.get('reference_id') == p['provider_reference'] and link.get('amount') == p['amount_minor'] and (link.get('currency') == 'INR') and bool(link.get('id')) and (not p.get('provider_link_id') or p['provider_link_id'] == link['id']) and (link.get('accept_partial', False) is False), 'Provider link does not match checkout.', 502, 'PAYMENT_MISMATCH')

def save_link(id, link):
    with tx() as s:
        p = payment_row(s, id, True)
        link_valid(link, p)
        require(not p['provider_link_id'] or p['provider_link_id'] == link['id'], 'Provider identity conflict.', 502, 'PAYMENT_MISMATCH')
        if p['status'] in ('CAPTURED', 'CLOSED_UNPAID'):
            return
        url = link.get('short_url')
        parsed = urlparse(url or '')
        require(parsed.scheme == 'https' and parsed.hostname in ('rzp.io', 'razorpay.com', 'pay.razorpay.com', 'rzp.in'), 'Unexpected payment link URL.', 502, 'PAYMENT_MISMATCH')
        execute(s, "UPDATE payment_transactions SET provider_link_id=:link,payment_link_url=:url,link_expires_at=:expiry,status='PENDING',next_check_at=now(),last_error=NULL,updated_at=now() WHERE checkout_id=:id", id=id, link=link['id'], url=url, expiry=datetime.fromtimestamp(link['expire_by'], timezone.utc) if link.get('expire_by') else None)

@router.post('/checkouts/{id}/payment-link', response_model=CheckoutOut)
def create_link(id: UUID, u=Depends(principal)):
    config = settings()
    require(config.razorpay_key_id and config.razorpay_key_secret.get_secret_value(), 'Configure Razorpay Test Mode.', 503, 'PAYMENT_NOT_CONFIGURED')
    with tx() as s:
        c = owner_checkout(s, id, u)
        lock_patient(s, c['patient_id'])
        lock_slot(s, c['slot_id'])
        c = found(one(s, 'SELECT * FROM booking_checkouts WHERE id=:id FOR UPDATE', id=id))
        p = payment_row(s, id, True)
        require(c['status'] == 'HELD' and c['expires_at'] > clock(s), 'Checkout expired or closed.')
        if p['provider_link_id']:
            return checkout_view(s, id)
        if p['status'] != 'LINK_PENDING':
            return checkout_view(s, id)
        require(c['expires_at'] - clock(s) >= timedelta(minutes=16), 'Too little checkout time remains; release and start again.')
        execute(s, "UPDATE payment_transactions SET status='LINK_CREATING',next_check_at=now()+interval '60 seconds',updated_at=now() WHERE checkout_id=:id", id=id)
    try:
        link = Razorpay().create(c)
        save_link(id, link)
    except DomainError:
        retry_later(id, 'Link creation outcome uncertain. Do not retry creation blindly.')
        raise
    with tx() as s:
        return checkout_view(s, id)

def captured_payment(link, p, provider):
    link_valid(link, p)
    if link.get('status') != 'paid':
        return None
    require(link.get('amount_paid') == p['amount_minor'], 'Unexpected paid amount.', 502, 'PAYMENT_MISMATCH')
    candidates = link.get('payments') or []
    for entry in candidates:
        payment_id = entry.get('payment_id') or entry.get('id')
        if not payment_id:
            continue
        actual = provider.payment(payment_id)
        if actual.get('status') == 'captured' and actual.get('captured') is True:
            require(actual.get('id') == payment_id and actual.get('amount') == p['amount_minor'] and (actual.get('currency') == 'INR') and (actual.get('amount_refunded', 0) == 0) and (not link.get('order_id') or actual.get('order_id') == link['order_id']), 'Captured payment mismatch or already refunded.', 502, 'PAYMENT_MISMATCH')
            return actual
    raise DomainError(502, 'CAPTURE_NOT_VERIFIED', 'Paid link is not yet backed by a verified capture.')

def finalize(id, actual):
    with tx() as s:
        c = found(one(s, 'SELECT * FROM booking_checkouts WHERE id=:id', id=id))
        eligible = True
        try:
            lock_catalogue(s, c['doctor_id'], c['service_id'])
        except DomainError:
            eligible = False
        lock_patient(s, c['patient_id'])
        sl = lock_slot(s, c['slot_id'])
        c = found(one(s, 'SELECT * FROM booking_checkouts WHERE id=:id FOR UPDATE', id=id))
        p = payment_row(s, id, True)
        if p['status'] == 'CAPTURED':
            return checkout_view(s, id)
        now = clock(s)
        eligible = eligible and c['status'] == 'HELD' and (c['expires_at'] > now) and (sl['start_at'] > now) and (not sl['is_withdrawn']) and (sl['start_at'] == c['start_at_snapshot']) and (sl['end_at'] == c['end_at_snapshot']) and (not patient_overlap(s, c['patient_id'], sl)) and (not one(s, "SELECT 1 FROM appointments WHERE slot_id=:id AND status<>'CANCELLED'", id=sl['id']))
        a = None
        if eligible:
            try:
                with s.begin_nested():
                    a = one(s, """INSERT INTO appointments(checkout_id,patient_id,slot_id,doctor_id,service_id,start_at,end_at,service_duration_minutes,amount_minor)
                    VALUES(:id,:patient_id,:slot_id,:doctor_id,:service_id,:start_at_snapshot,:end_at_snapshot,:duration,:amount_minor) RETURNING *""", **{k: c[k] for k in ('id', 'patient_id', 'slot_id', 'doctor_id', 'service_id', 'start_at_snapshot', 'end_at_snapshot', 'amount_minor')}, duration=sl['duration_minutes'])
            except IntegrityError as e:
                if getattr(e.orig, 'sqlstate', None) not in ('23505', '23P01'):
                    raise
        execute(s, "UPDATE payment_transactions SET status='CAPTURED',provider_payment_id=:pay,captured_at=:now,refund_status=:refund,next_check_at=NULL,last_verified_at=:now,last_error=NULL,updated_at=now() WHERE checkout_id=:id", id=id, pay=actual['id'], now=now, refund='NOT_REQUIRED' if a else 'REQUIRED')
        if a:
            execute(s, "UPDATE booking_checkouts SET status='CONFIRMED',updated_at=now() WHERE id=:id", id=id)
            audit(s, patient_user(s, c['patient_id']), 'APPOINTMENT_CONFIRMED', 'appointment', a['id'])
            notify(s, 'APPOINTMENT_CONFIRMED', patient_user(s, c['patient_id']), appointment=a['id'], key=f"appointment:{a['id']}:confirmed", payload={'number': a['appointment_number'], 'start_at': a['start_at'], 'end_at': a['end_at']})
        else:
            execute(s, "UPDATE booking_checkouts SET status=CASE WHEN expires_at<=clock_timestamp() THEN 'EXPIRED'::checkout_status ELSE 'RELEASED'::checkout_status END,updated_at=now() WHERE id=:id AND status='HELD'", id=id)
            audit(s, None, 'CAPTURE_REFUND_REQUIRED', 'checkout', id)
        return checkout_view(s, id)

def reconcile(id):
    provider = Razorpay()
    with tx() as s:
        c = found(one(s, 'SELECT * FROM booking_checkouts WHERE id=:id', id=id))
        p = payment_row(s, id)
        if p['status'] == 'CAPTURED' or (p['status'] == 'CLOSED_UNPAID' and (not p['provider_link_id'])):
            return checkout_view(s, id)
        if p['status'] == 'LINK_PENDING':
            if c['status'] != 'HELD' or c['expires_at'] <= clock(s):
                execute(s, "UPDATE payment_transactions SET status='CLOSED_UNPAID',next_check_at=NULL,updated_at=now() WHERE checkout_id=:id AND status='LINK_PENDING'", id=id)
            return checkout_view(s, id)
    try:
        if not p['provider_link_id']:
            link = provider.lookup(p['provider_reference'])
            if not link:
                with tx() as s:
                    execute(s, "UPDATE payment_transactions SET status='RECONCILIATION_REQUIRED',next_check_at=now()+interval '60 seconds',last_error='No matching link found yet; never recreate blindly.',updated_at=now() WHERE checkout_id=:id AND provider_link_id IS NULL AND status<>'CAPTURED'", id=id)
                with tx() as s:
                    return checkout_view(s, id)
            save_link(id, link)
            with tx() as s:
                p = payment_row(s, id)
        link = provider.fetch(p['provider_link_id'])
        actual = captured_payment(link, p, provider)
        if actual:
            return finalize(id, actual)
        if (c['status'] != 'HELD' or c['expires_at'] <= datetime.now(timezone.utc)) and link.get('status') in ('created', 'partially_paid'):
            provider.cancel(p['provider_link_id'])
            link = provider.fetch(p['provider_link_id'])
            actual = captured_payment(link, p, provider)
            if actual:
                return finalize(id, actual)
        with tx() as s:
            p = payment_row(s, id, True)
            if p['status'] != 'CAPTURED':
                closed = link.get('status') in ('cancelled', 'expired') and link.get('amount_paid', 0) == 0
                delay = 300 if closed else 30
                stop = closed and clock(s) >= c['expires_at'] + timedelta(hours=24)
                execute(s, 'UPDATE payment_transactions SET status=:status,next_check_at=CASE WHEN :stop THEN NULL ELSE now()+make_interval(secs=>:delay) END,last_verified_at=now(),last_error=NULL,updated_at=now() WHERE checkout_id=:id', id=id, status='CLOSED_UNPAID' if closed else 'PENDING', stop=stop, delay=delay)
            return checkout_view(s, id)
    except DomainError:
        retry_later(id, 'Payment verification incomplete; retry scheduled.')
        raise

@router.post('/checkouts/{id}/verify-payment', response_model=CheckoutOut)
def verify(id: UUID, u=Depends(principal)):
    with tx() as s:
        owner_checkout(s, id, u)
    return reconcile(id)

@router.get('/admin/payments')
def payments(limit: int=20, offset: int=0, u=Depends(principal)):
    role(u, 'ADMIN')
    require(1 <= limit <= 100 and offset >= 0, 'Invalid pagination.', 422, 'INVALID_PAGE')
    with tx() as s:
        return many(s, 'SELECT * FROM payment_transactions ORDER BY created_at DESC,id LIMIT :lim OFFSET :off', lim=limit, off=offset)

def refund_result(id, provider_refund):
    with tx() as s:
        p = payment_row(s, id, True)
        require(provider_refund.get('payment_id') == p['provider_payment_id'] and provider_refund.get('amount') == p['amount_minor'] and (provider_refund.get('currency') == 'INR') and provider_refund.get('id'), 'Refund mismatch.', 502, 'PAYMENT_MISMATCH')
        if p['refund_status'] == 'REFUNDED':
            return checkout_view(s, id)
        state = {'processed': 'REFUNDED', 'failed': 'FAILED'}.get(provider_refund.get('status'), 'PENDING')
        execute(s, "UPDATE payment_transactions SET refund_status=:state,provider_refund_id=:rid,refunded_at=CASE WHEN :done THEN clock_timestamp() ELSE NULL END,next_check_at=CASE WHEN :pending THEN now()+interval '30 seconds' ELSE NULL END,updated_at=now(),last_error=NULL WHERE checkout_id=:id", id=id, state=state, rid=provider_refund['id'], done=state == 'REFUNDED', pending=state == 'PENDING')
        audit(s, None, 'REFUND_' + state, 'checkout', id)
        return checkout_view(s, id)

def reconcile_refund(id):
    with tx() as s:
        p = payment_row(s, id)
    if p['refund_status'] not in ('SUBMITTING', 'PENDING', 'RECONCILIATION_REQUIRED'):
        return None
    try:
        rows = Razorpay().refunds(p['provider_payment_id'])
        matches = [r for r in rows if r.get('id') == p['provider_refund_id'] or r.get('receipt') == str(id)]
        if len(matches) == 1:
            return refund_result(id, matches[0])
        with tx() as s:
            execute(s, "UPDATE payment_transactions SET refund_status='RECONCILIATION_REQUIRED',next_check_at=now()+interval '60 seconds',last_error='Refund not uniquely identified; do not resubmit blindly.' WHERE checkout_id=:id AND refund_status<>'REFUNDED'", id=id)
    except DomainError:
        retry_later(id, 'Refund verification incomplete.')
        raise

@router.post('/admin/payments/{id}/refund', response_model=CheckoutOut)
def refund(id: UUID, u=Depends(principal)):
    role(u, 'ADMIN')
    config = settings()
    require(config.razorpay_key_id and config.razorpay_key_secret.get_secret_value(), 'Configure Razorpay Test Mode.', 503, 'PAYMENT_NOT_CONFIGURED')
    with tx() as s:
        p = found(one(s, 'SELECT * FROM payment_transactions WHERE id=:id FOR UPDATE', id=id))
        cid = p['checkout_id']
        if p['refund_status'] in ('SUBMITTING', 'PENDING', 'REFUNDED', 'RECONCILIATION_REQUIRED'):
            return checkout_view(s, cid)
        require(p['status'] == 'CAPTURED' and p['refund_status'] == 'REQUIRED', 'Refund not eligible.')
        execute(s, "UPDATE payment_transactions SET refund_status='SUBMITTING',next_check_at=now()+interval '60 seconds',updated_at=now() WHERE id=:id", id=id)
        audit(s, u['id'], 'REFUND_SUBMITTED', 'payment', id)
    try:
        return refund_result(cid, Razorpay().refund(p['provider_payment_id'], p['amount_minor'], str(cid)))
    except DomainError:
        retry_later(cid, 'Refund submission uncertain.')
        raise

@router.post('/admin/payments/{id}/reconcile', response_model=CheckoutOut)
def admin_reconcile(id: UUID, u=Depends(principal)):
    role(u, 'ADMIN')
    with tx() as s:
        p = found(one(s, 'SELECT * FROM payment_transactions WHERE id=:id', id=id))
    if p['status'] == 'CAPTURED':
        reconcile_refund(p['checkout_id'])
        with tx() as s:
            return checkout_view(s, p['checkout_id'])
    return reconcile(p['checkout_id'])

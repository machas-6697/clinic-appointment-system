-- ============================================================================
-- CLINIC APPOINTMENT SYSTEM | appointmentdbv4.sql
-- PostgreSQL 18 | Single clinic | Local development | Razorpay Test Mode
-- ============================================================================
-- Fresh database baseline. Run once in an EMPTY database (not over v3).
-- psql -X -v ON_ERROR_STOP=1 -d clinic_appointment -f appointmentdbv4.sql
-- No Alembic, triggers, seed credentials, or destructive DROP statements.
-- Schema changes are maintained manually in Git; ORM models must match this DDL.
-- All money amounts are integer paise; clinic timezone is Asia/Kolkata.
-- Application must set updated_at on updates and enforce lifecycle/authorization.
-- See the implementation contract at the end of this file.
-- ============================================================================

BEGIN;

CREATE EXTENSION IF NOT EXISTS btree_gist;

-- 1. Domain types ------------------------------------------------------------
CREATE TYPE user_role AS ENUM ('PATIENT', 'DOCTOR', 'STAFF', 'ADMIN');
CREATE TYPE checkout_status AS ENUM ('HELD', 'CONFIRMED', 'EXPIRED', 'RELEASED');
CREATE TYPE appointment_status AS ENUM (
    'CONFIRMED', 'CHECKED_IN', 'IN_PROGRESS', 'COMPLETED', 'CANCELLED', 'NO_SHOW'
);
CREATE TYPE payment_status AS ENUM (
    'LINK_PENDING', 'LINK_CREATING', 'PENDING', 'CAPTURED',
    'CLOSED_UNPAID', 'RECONCILIATION_REQUIRED'
);
CREATE TYPE refund_status AS ENUM (
    'NOT_REQUIRED', 'REQUIRED', 'SUBMITTING', 'PENDING', 'REFUNDED',
    'FAILED', 'RECONCILIATION_REQUIRED'
);
CREATE TYPE availability_request_status AS ENUM (
    'WAITING', 'QUEUED', 'NOTIFIED', 'CANCELLED', 'EXPIRED'
);
CREATE TYPE notification_type AS ENUM (
    'APPOINTMENT_CONFIRMED', 'APPOINTMENT_RESCHEDULED',
    'APPOINTMENT_CANCELLED', 'SLOT_AVAILABLE'
);
CREATE TYPE outbox_status AS ENUM ('PENDING', 'PROCESSING', 'SENT', 'FAILED', 'CANCELLED');

-- 2. Identity and clinic catalogue -------------------------------------------
CREATE TABLE users (
    id                   uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    email                varchar(320) NOT NULL,
    password_hash        text NOT NULL,
    role                 user_role NOT NULL,
    is_active            boolean NOT NULL DEFAULT true,
    must_change_password boolean NOT NULL DEFAULT false,
    created_at           timestamptz NOT NULL DEFAULT now(),
    updated_at           timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT ck_users_email CHECK (email = btrim(email) AND email <> ''),
    CONSTRAINT ck_users_password_hash CHECK (btrim(password_hash) <> '')
);
CREATE UNIQUE INDEX uq_users_email_lower ON users (lower(email));

CREATE TABLE patients (
    id             uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id        uuid NOT NULL UNIQUE REFERENCES users(id) ON DELETE RESTRICT,
    first_name     varchar(100) NOT NULL,
    last_name      varchar(100) NOT NULL,
    phone          varchar(30),
    date_of_birth  date NOT NULL,
    created_at     timestamptz NOT NULL DEFAULT now(),
    updated_at     timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT ck_patients_names CHECK (btrim(first_name) <> '' AND btrim(last_name) <> '')
);

CREATE TABLE departments (
    id          uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    name        varchar(150) NOT NULL,
    description text,
    is_active   boolean NOT NULL DEFAULT true,
    created_at  timestamptz NOT NULL DEFAULT now(),
    updated_at  timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT ck_departments_name CHECK (name = btrim(name) AND name <> '')
);
CREATE UNIQUE INDEX uq_departments_name_lower ON departments (lower(name));

CREATE TABLE doctors (
    id             uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id        uuid NOT NULL UNIQUE REFERENCES users(id) ON DELETE RESTRICT,
    department_id  uuid NOT NULL REFERENCES departments(id) ON DELETE RESTRICT,
    first_name     varchar(100) NOT NULL,
    last_name      varchar(100) NOT NULL,
    specialization varchar(150),
    license_number varchar(100) NOT NULL,
    is_active      boolean NOT NULL DEFAULT true,
    created_at     timestamptz NOT NULL DEFAULT now(),
    updated_at     timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT ck_doctors_names CHECK (btrim(first_name) <> '' AND btrim(last_name) <> ''),
    CONSTRAINT ck_doctors_license CHECK (license_number = btrim(license_number) AND license_number <> '')
);
CREATE UNIQUE INDEX uq_doctors_license_lower ON doctors (lower(license_number));
CREATE INDEX ix_doctors_department ON doctors (department_id);

CREATE TABLE services (
    id               uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    name             varchar(150) NOT NULL,
    description      text,
    duration_minutes integer NOT NULL,
    price_minor      bigint NOT NULL,
    is_active        boolean NOT NULL DEFAULT true,
    created_at       timestamptz NOT NULL DEFAULT now(),
    updated_at       timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT ck_services_name CHECK (name = btrim(name) AND name <> ''),
    CONSTRAINT ck_services_duration CHECK (duration_minutes IN (15, 30, 45, 60)),
    CONSTRAINT ck_services_price CHECK (price_minor > 0)
);
CREATE UNIQUE INDEX uq_services_name_lower ON services (lower(name));

-- Keep inactive assignments for historical foreign keys; never hard-delete them.
CREATE TABLE doctor_services (
    doctor_id  uuid NOT NULL REFERENCES doctors(id) ON DELETE RESTRICT,
    service_id uuid NOT NULL REFERENCES services(id) ON DELETE RESTRICT,
    is_active  boolean NOT NULL DEFAULT true,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (doctor_id, service_id)
);
CREATE INDEX ix_doctor_services_service ON doctor_services (service_id, doctor_id);

-- 3. Explicit appointment slots ----------------------------------------------
CREATE TABLE appointment_slots (
    id               uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    doctor_id        uuid NOT NULL,
    service_id       uuid NOT NULL,
    start_at         timestamptz NOT NULL,
    end_at           timestamptz NOT NULL,
    duration_minutes integer NOT NULL,
    is_withdrawn     boolean NOT NULL DEFAULT false,
    created_at       timestamptz NOT NULL DEFAULT now(),
    updated_at       timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT fk_slots_doctor_service FOREIGN KEY (doctor_id, service_id)
        REFERENCES doctor_services(doctor_id, service_id) ON DELETE RESTRICT,
    -- Referenced by checkout and appointment identity FKs (not mutable times).
    CONSTRAINT uq_slots_identity UNIQUE (id, doctor_id, service_id),
    CONSTRAINT ck_slots_duration CHECK (duration_minutes IN (15, 30, 45, 60)),
    CONSTRAINT ck_slots_time CHECK (isfinite(start_at) AND isfinite(end_at)
        AND start_at < end_at AND end_at = start_at + make_interval(mins => duration_minutes)),
    CONSTRAINT ck_slots_grid CHECK (mod(extract(epoch FROM start_at), 900) = 0),
    CONSTRAINT ex_slots_doctor_overlap EXCLUDE USING gist (
        doctor_id WITH =,
        tstzrange(start_at, end_at, '[)') WITH &&
    ) WHERE (NOT is_withdrawn)
);
CREATE INDEX ix_slots_discovery ON appointment_slots (doctor_id, service_id, start_at)
    WHERE NOT is_withdrawn;
CREATE INDEX ix_slots_doctor_start ON appointment_slots (doctor_id, start_at);

-- 4. Durable checkout holds --------------------------------------------------
CREATE TABLE booking_checkouts (
    id                  uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    patient_id          uuid NOT NULL REFERENCES patients(id) ON DELETE RESTRICT,
    slot_id             uuid NOT NULL,
    doctor_id           uuid NOT NULL,
    service_id          uuid NOT NULL,
    start_at_snapshot   timestamptz NOT NULL,
    end_at_snapshot     timestamptz NOT NULL,
    amount_minor        bigint NOT NULL,
    currency            varchar(3) NOT NULL DEFAULT 'INR',
    status              checkout_status NOT NULL DEFAULT 'HELD',
    expires_at          timestamptz NOT NULL,
    idempotency_key     varchar(255) NOT NULL,
    request_hash        varchar(64) NOT NULL,
    created_at          timestamptz NOT NULL DEFAULT now(),
    updated_at          timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT fk_checkouts_slot FOREIGN KEY (slot_id, doctor_id, service_id)
        REFERENCES appointment_slots(id, doctor_id, service_id) ON DELETE RESTRICT,
    CONSTRAINT uq_checkouts_patient_key UNIQUE (patient_id, idempotency_key),
    -- Composite keys permit database-enforced immutable ownership/price linkage.
    CONSTRAINT uq_checkouts_booking_identity UNIQUE (id, patient_id, doctor_id, service_id, amount_minor, currency),
    CONSTRAINT uq_checkouts_payment_identity UNIQUE (id, amount_minor, currency),
    CONSTRAINT ck_checkouts_time CHECK (isfinite(start_at_snapshot) AND isfinite(end_at_snapshot)
        AND end_at_snapshot > start_at_snapshot
        AND extract(epoch FROM (end_at_snapshot - start_at_snapshot)) IN (900, 1800, 2700, 3600)
        AND mod(extract(epoch FROM start_at_snapshot), 900) = 0),
    CONSTRAINT ck_checkouts_expiry CHECK (isfinite(expires_at) AND expires_at > created_at
        AND expires_at <= start_at_snapshot),
    CONSTRAINT ck_checkouts_money CHECK (amount_minor > 0 AND currency = 'INR'),
    CONSTRAINT ck_checkouts_idempotency CHECK (btrim(idempotency_key) <> '' AND request_hash ~ '^[0-9a-f]{64}$')
);
-- Expired HELD rows must be transitioned under lock before replacement.
-- No time-dependent NOW() index predicate: expiration is checked at runtime.
CREATE UNIQUE INDEX uq_checkouts_held_slot ON booking_checkouts (slot_id) WHERE status = 'HELD';
CREATE UNIQUE INDEX uq_checkouts_held_patient ON booking_checkouts (patient_id) WHERE status = 'HELD';
CREATE INDEX ix_checkouts_expiry ON booking_checkouts (expires_at) WHERE status = 'HELD';
CREATE INDEX ix_checkouts_patient_history ON booking_checkouts (patient_id, created_at DESC);
CREATE INDEX ix_checkouts_slot_history ON booking_checkouts (slot_id);

-- 5. Confirmed appointments --------------------------------------------------
CREATE TABLE appointments (
    id                       uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    appointment_number       bigint GENERATED ALWAYS AS IDENTITY UNIQUE,
    checkout_id              uuid NOT NULL UNIQUE,
    patient_id               uuid NOT NULL,
    slot_id                  uuid NOT NULL,
    doctor_id                uuid NOT NULL,
    service_id               uuid NOT NULL,
    start_at                 timestamptz NOT NULL,
    end_at                   timestamptz NOT NULL,
    service_duration_minutes integer NOT NULL,
    amount_minor             bigint NOT NULL,
    currency                 varchar(3) NOT NULL DEFAULT 'INR',
    status                   appointment_status NOT NULL DEFAULT 'CONFIRMED',
    cancellation_reason      varchar(500),
    created_at               timestamptz NOT NULL DEFAULT now(),
    updated_at               timestamptz NOT NULL DEFAULT now(),
    -- Rescheduling changes slot and interval, not original checkout or price.
    CONSTRAINT fk_appointments_checkout FOREIGN KEY (checkout_id, patient_id, doctor_id, service_id, amount_minor, currency)
        REFERENCES booking_checkouts(id, patient_id, doctor_id, service_id, amount_minor, currency) ON DELETE RESTRICT,
    CONSTRAINT fk_appointments_slot FOREIGN KEY (slot_id, doctor_id, service_id)
        REFERENCES appointment_slots(id, doctor_id, service_id) ON DELETE RESTRICT,
    CONSTRAINT ck_appointments_duration CHECK (service_duration_minutes IN (15, 30, 45, 60)),
    CONSTRAINT ck_appointments_time CHECK (isfinite(start_at) AND isfinite(end_at)
        AND start_at < end_at AND end_at = start_at + make_interval(mins => service_duration_minutes)
        AND mod(extract(epoch FROM start_at), 900) = 0),
    CONSTRAINT ck_appointments_money CHECK (amount_minor > 0 AND currency = 'INR'),
    CONSTRAINT ck_appointments_cancellation CHECK (
        (status = 'CANCELLED' AND cancellation_reason IS NOT NULL AND btrim(cancellation_reason) <> '')
        OR (status <> 'CANCELLED' AND cancellation_reason IS NULL)),
    CONSTRAINT ex_appointments_patient_overlap EXCLUDE USING gist (
        patient_id WITH =,
        tstzrange(start_at, end_at, '[)') WITH &&
    ) WHERE (status <> 'CANCELLED'),
    -- Independent final safeguard for confirmed booking intervals, including
    -- historical occupied slots, even if publication state is changed incorrectly.
    CONSTRAINT ex_appointments_doctor_overlap EXCLUDE USING gist (
        doctor_id WITH =,
        tstzrange(start_at, end_at, '[)') WITH &&
    ) WHERE (status <> 'CANCELLED')
);
CREATE UNIQUE INDEX uq_appointments_occupied_slot ON appointments (slot_id) WHERE status <> 'CANCELLED';
CREATE INDEX ix_appointments_patient_start ON appointments (patient_id, start_at DESC, id);
CREATE INDEX ix_appointments_doctor_start ON appointments (doctor_id, start_at, id);
CREATE INDEX ix_appointments_start ON appointments (start_at, id);

-- 6. Razorpay test payments and full refunds ---------------------------------
CREATE TABLE payment_transactions (
    id                    uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    checkout_id           uuid NOT NULL UNIQUE,
    provider_reference    varchar(40) NOT NULL UNIQUE,
    provider_link_id      varchar(100) UNIQUE,
    provider_payment_id   varchar(100) UNIQUE,
    payment_link_url      text,
    link_expires_at       timestamptz,
    amount_minor          bigint NOT NULL,
    currency              varchar(3) NOT NULL DEFAULT 'INR',
    status                payment_status NOT NULL DEFAULT 'LINK_PENDING',
    captured_at           timestamptz,
    refund_status         refund_status NOT NULL DEFAULT 'NOT_REQUIRED',
    provider_refund_id    varchar(100) UNIQUE,
    refunded_at           timestamptz,
    last_verified_at      timestamptz,
    next_check_at         timestamptz,
    last_error            text,
    created_at            timestamptz NOT NULL DEFAULT now(),
    updated_at            timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT fk_payments_checkout FOREIGN KEY (checkout_id, amount_minor, currency)
        REFERENCES booking_checkouts(id, amount_minor, currency) ON DELETE RESTRICT,
    CONSTRAINT ck_payments_reference CHECK (provider_reference = checkout_id::text),
    CONSTRAINT ck_payments_money CHECK (amount_minor > 0 AND currency = 'INR'),
    CONSTRAINT ck_payments_link CHECK (status NOT IN ('PENDING', 'CAPTURED') OR provider_link_id IS NOT NULL),
    CONSTRAINT ck_payments_capture CHECK (
        (status = 'CAPTURED' AND provider_payment_id IS NOT NULL AND captured_at IS NOT NULL)
        OR (status <> 'CAPTURED' AND captured_at IS NULL)),
    CONSTRAINT ck_payments_refund_capture CHECK (refund_status = 'NOT_REQUIRED' OR status = 'CAPTURED'),
    CONSTRAINT ck_payments_refund_id CHECK (refund_status NOT IN ('PENDING', 'REFUNDED') OR provider_refund_id IS NOT NULL),
    CONSTRAINT ck_payments_refunded_at CHECK (
        (refund_status = 'REFUNDED' AND refunded_at IS NOT NULL)
        OR (refund_status <> 'REFUNDED' AND refunded_at IS NULL))
);
CREATE INDEX ix_payments_reconcile ON payment_transactions (next_check_at)
    WHERE next_check_at IS NOT NULL;
CREATE INDEX ix_payments_admin_status ON payment_transactions (status, created_at DESC);
CREATE INDEX ix_payments_refund_status ON payment_transactions (refund_status, created_at DESC)
    WHERE refund_status <> 'NOT_REQUIRED';

-- 7. One-time slot availability alerts ---------------------------------------
CREATE TABLE slot_availability_requests (
    id                 uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    patient_id         uuid NOT NULL REFERENCES patients(id) ON DELETE RESTRICT,
    slot_id            uuid NOT NULL REFERENCES appointment_slots(id) ON DELETE RESTRICT,
    requested_start_at timestamptz NOT NULL,
    requested_end_at   timestamptz NOT NULL,
    status             availability_request_status NOT NULL DEFAULT 'WAITING',
    notified_at        timestamptz,
    created_at         timestamptz NOT NULL DEFAULT now(),
    updated_at         timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT ck_alerts_time CHECK (isfinite(requested_start_at) AND isfinite(requested_end_at)
        AND requested_start_at < requested_end_at
        AND mod(extract(epoch FROM requested_start_at), 900) = 0
        AND extract(epoch FROM (requested_end_at - requested_start_at)) IN (900, 1800, 2700, 3600)),
    CONSTRAINT ck_alerts_notified CHECK (
        (status = 'NOTIFIED' AND notified_at IS NOT NULL)
        OR (status <> 'NOTIFIED' AND notified_at IS NULL))
);
CREATE UNIQUE INDEX uq_alerts_active_patient_slot ON slot_availability_requests (patient_id, slot_id)
    WHERE status IN ('WAITING', 'QUEUED');
CREATE INDEX ix_alerts_waiting ON slot_availability_requests (slot_id, created_at)
    WHERE status = 'WAITING';
CREATE INDEX ix_alerts_patient_history ON slot_availability_requests (patient_id, created_at DESC);

-- 8. Business audit and targeted reschedule idempotency ----------------------
CREATE TABLE audit_logs (
    id               uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    actor_user_id    uuid REFERENCES users(id) ON DELETE RESTRICT,
    action           varchar(80) NOT NULL,
    resource_type    varchar(80) NOT NULL,
    resource_id      uuid NOT NULL,
    metadata         jsonb NOT NULL DEFAULT '{}'::jsonb,
    operation_key    varchar(255),
    request_hash     varchar(64),
    created_at       timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT ck_audit_names CHECK (btrim(action) <> '' AND btrim(resource_type) <> ''),
    CONSTRAINT ck_audit_metadata CHECK (jsonb_typeof(metadata) = 'object'),
    CONSTRAINT ck_audit_idempotency CHECK (
        (operation_key IS NULL AND request_hash IS NULL)
        OR (operation_key IS NOT NULL AND btrim(operation_key) <> '' AND actor_user_id IS NOT NULL
            AND request_hash IS NOT NULL AND request_hash ~ '^[0-9a-f]{64}$'))
);
CREATE UNIQUE INDEX uq_audit_actor_operation ON audit_logs (actor_user_id, action, operation_key)
    WHERE operation_key IS NOT NULL;
CREATE INDEX ix_audit_resource_time ON audit_logs (resource_type, resource_id, created_at DESC);
CREATE INDEX ix_audit_actor_time ON audit_logs (actor_user_id, created_at DESC);

-- 9. Transactional email outbox ----------------------------------------------
CREATE TABLE notification_outbox (
    id                 uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    notification_type  notification_type NOT NULL,
    recipient_user_id  uuid NOT NULL REFERENCES users(id) ON DELETE RESTRICT,
    appointment_id     uuid REFERENCES appointments(id) ON DELETE RESTRICT,
    alert_id           uuid REFERENCES slot_availability_requests(id) ON DELETE RESTRICT,
    payload            jsonb NOT NULL,
    deduplication_key  varchar(255) NOT NULL UNIQUE,
    status             outbox_status NOT NULL DEFAULT 'PENDING',
    attempts           integer NOT NULL DEFAULT 0,
    available_at       timestamptz NOT NULL DEFAULT now(),
    locked_at          timestamptz,
    processed_at       timestamptz,
    last_error         text,
    created_at         timestamptz NOT NULL DEFAULT now(),
    updated_at         timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT ck_outbox_target CHECK (
        (notification_type = 'SLOT_AVAILABLE' AND alert_id IS NOT NULL AND appointment_id IS NULL)
        OR (notification_type <> 'SLOT_AVAILABLE' AND appointment_id IS NOT NULL AND alert_id IS NULL)),
    CONSTRAINT ck_outbox_payload CHECK (jsonb_typeof(payload) = 'object'),
    CONSTRAINT ck_outbox_key CHECK (btrim(deduplication_key) <> ''),
    CONSTRAINT ck_outbox_attempts CHECK (attempts >= 0),
    CONSTRAINT ck_outbox_lock CHECK (
        (status = 'PROCESSING' AND locked_at IS NOT NULL)
        OR (status <> 'PROCESSING' AND locked_at IS NULL)),
    CONSTRAINT ck_outbox_processed CHECK (status <> 'SENT' OR processed_at IS NOT NULL)
);
CREATE UNIQUE INDEX uq_outbox_alert ON notification_outbox (alert_id) WHERE alert_id IS NOT NULL;
CREATE INDEX ix_outbox_pending ON notification_outbox (available_at, created_at) WHERE status = 'PENDING';
CREATE INDEX ix_outbox_stale_claim ON notification_outbox (locked_at) WHERE status = 'PROCESSING';

COMMIT;

-- ============================================================================
-- APPLICATION IMPLEMENTATION CONTRACT (not executed SQL)
-- ============================================================================
-- 1. Authentication and administrative changes:
--    Patient registration always creates PATIENT; doctor/staff/admin onboarding
--    is privileged. Profile roles, doctor/user activation and department/service/
--    assignment eligibility are service-layer invariants. Preserve historical
--    records; deactivate instead of deleting. Reject deactivation/assignment
--    removal while unresolved bookings or holds exist, and withdraw free slots.
--    Service duration changes cannot invalidate future published slots.
--
-- 2. Locking:
--    READ COMMITTED and short SELECT ... FOR UPDATE transactions. Adopt one
--    global order for multi-row workflows: user(s) if being updated,
--    department(s), service(s), doctor(s),
--    patient(s), slot(s), checkout(s), appointment(s), payment(s), alert(s),
--    then outbox row(s), skipping unused categories. Sort IDs within categories.
--    Lock only relevant rows. Use shared locks for stable catalogue eligibility
--    reads when practical; admin changes must take conflicting locks. Discover
--    required rows before locking, then re-read/revalidate after locking; if the
--    required lock set changed, rollback/retry. Never acquire earlier-order locks
--    after later ones. For simple state transitions, lock the appointment alone
--    if no slot/checkout/payment changes are made. Bound lock wait, handle 40P01
--    (deadlock) and retry safe operations; map 23505/23P01 conflicts appropriately.
--    Never hold a transaction across Razorpay/Brevo/SMTP calls or user checkout.
--
-- 3. Slots and holds:
--    Doctor/service IDs are immutable for an existing slot. Edit free future
--    slot times only if there is no active hold or non-cancelled appointment.
--    Copy the configured service duration on creation/edit; validate active
--    catalogue, future dates, 15-minute grid, booking horizon and lead time.
--    Checkout amounts/times are immutable snapshots; compare slot and checkout
--    snapshots on finalization. Alert requests for changed intervals expire.
--    Availability is derived, never a second mutable slot-status field.
--    Use the database clock AFTER lock acquisition (clock_timestamp()) for
--    expiry decisions. Expired HELD rows must be marked EXPIRED under the same
--    locking protocol before replacement. Partial indexes are final safeguards.
--    Enforce one active hold per patient, 20-minute expiry, 30-minute booking
--    lead time and 30-day horizon in services. Worker cleanup is not required
--    for correctness. A cancelled appointment only reopens an eligible slot.
--
-- 4. Payment and booking:
--    Create local checkout + payment row atomically, before provider I/O. A
--    checkout has one provider reference (checkout UUID string) and one link.
--    Claim LINK_PENDING -> LINK_CREATING in a short transaction; do not repeat
--    an ambiguous provider request blindly. Recover using provider records or
--    admin reconciliation. Set next_check_at when claiming link creation or
--    refund submission so a crashed process leaves recoverable work. Store the
--    link and expiry; do not extend the hold.
--    Verify captured payment ID, amount, currency, link and reference using
--    authenticated Razorpay API calls. Finalize idempotently in a fresh locked
--    transaction, rechecking expiry, ownership, catalogue and availability.
--    Insert appointment + set checkout CONFIRMED + persist captured payment +
--    audit + outbox atomically. If booking cannot commit, record the verified
--    capture and refund REQUIRED in a separate recovery transaction; preserve
--    a confirmed appointment if another finalizer already succeeded. A capture
--    discovered after expiry/release never takes a newly occupied slot.
--    Full refunds only. Claim REQUIRED -> SUBMITTING before network I/O; if
--    outcome is ambiguous, reconcile before retry. CAPTURED remains payment
--    status throughout refund processing. A failed payment attempt does not
--    necessarily close a link. Do not stop checking unresolved provider states
--    solely because the hold expired; cancel/expire the link and verify outcome.
--
-- 5. Appointment lifecycle:
--    CONFIRMED -> CHECKED_IN -> IN_PROGRESS -> COMPLETED.
--    CONFIRMED -> CANCELLED or NO_SHOW. Enforce actor, timing and current state.
--    Patient cancel/reschedule >= 2h before original start; staff before start;
--    admin exceptional cancellation before check-in. Check-in from 30 min
--    before start until end; no-show after end; start after check-in and start
--    time. Reschedule same doctor, service, duration and original fee, retaining
--    appointment ID and checkout ID. Atomically update slot/time snapshots and
--    write audit (old/new slot/time, operation key, request hash, replay result)
--    plus outbox. Cancellation records refund REQUIRED and event atomically.
--    No automatic refund for no-show. No direct status mutation endpoints.
--    Display appointment_number as APT-<number> in UI; identity gaps are normal.
--
-- 6. Notifications and audit:
--    A single worker evaluates WAITING alerts, queues outbox and marks QUEUED in
--    one transaction. Recheck before send; if stale, cancel outbox and return
--    alert to WAITING (or EXPIRED if no longer eligible). Re-arm the same outbox
--    row/key for a still-waiting alert if it later becomes available, retaining
--    attempt accounting. Never re-arm a SENT alert. Mark NOTIFIED + SENT together
--    only after provider acceptance. Final failure ends that delivery attempt;
--    return the request to CANCELLED for explicit re-subscription. One active
--    alert per slot/patient, at most 10 per patient (patient lock). No priority.
--    Claim outbox rows in short transactions, optionally SKIP LOCKED; network
--    I/O happens after commit. Recover stale claims, bounded retries (5), and
--    sanitize error text. A single worker is assumed; at-least-once processing,
--    not exactly-once delivery. Use append-only audit records in application
--    code. Audit metadata contains no credentials, medical notes or secrets.
--
-- 7. Infrastructure:
--    Redis is only for rate limiting. SQLAlchemy manages pooling and sessions.
--    No ORM create_all() as an alternative schema authority. No automatic
--    migrations; run this baseline in a fresh DB, and keep future changes as
--    reviewed manual SQL scripts or recreate disposable local databases.
-- ============================================================================

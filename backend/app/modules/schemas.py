from datetime import date, datetime
from typing import Annotated, Literal
from uuid import UUID
from pydantic import BaseModel, ConfigDict, EmailStr, Field, StringConstraints, field_validator
Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
Password = Annotated[str, StringConstraints(min_length=12, max_length=128)]
Reason = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]

class Input(BaseModel):
    model_config = ConfigDict(extra='forbid')

class Login(Input):
    email: EmailStr
    password: Annotated[str, StringConstraints(min_length=1, max_length=128)]

class Register(Input):
    email: EmailStr
    password: Password
    first_name: Name
    last_name: Name
    date_of_birth: date
    phone: str | None = Field(None, max_length=30)

    @field_validator('date_of_birth')
    @classmethod
    def valid_birth(cls, v):
        if v > date.today() or v.year < 1900:
            raise ValueError('Invalid birth date')
        return v

class ChangePassword(Input):
    current_password: str = Field(min_length=1, max_length=128)
    new_password: Password

class Department(Input):
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=150)]
    description: str | None = Field(None, max_length=2000)
    is_active: bool = True

class Service(Department):
    duration_minutes: Literal[15, 30, 45, 60]
    price_minor: int = Field(ge=100, le=100000000)

class DoctorCreate(Input):
    email: EmailStr
    temporary_password: Password
    department_id: UUID
    first_name: Name
    last_name: Name
    specialization: str | None = Field(None, max_length=150)
    license_number: Name
    service_ids: list[UUID] = Field(min_length=1, max_length=50)

class DoctorUpdate(Input):
    department_id: UUID
    first_name: Name
    last_name: Name
    specialization: str | None = Field(None, max_length=150)
    license_number: Name

class StaffCreate(Input):
    email: EmailStr
    temporary_password: Password

class Active(Input):
    is_active: bool

class Assignments(Input):
    service_ids: list[UUID] = Field(max_length=50)

class SlotCreate(Input):
    service_id: UUID
    start_at: datetime

class SlotUpdate(Input):
    start_at: datetime

class SlotRef(Input):
    slot_id: UUID

class Cancel(Input):
    reason: Reason
    withdraw_slot: bool = False

class Reschedule(SlotRef):
    expected_slot_id: UUID
    reason: Reason

class PasswordReset(Input):
    temporary_password: Password

class PrincipalOut(BaseModel):
    id: UUID
    email: str
    role: Literal['PATIENT', 'DOCTOR', 'STAFF', 'ADMIN']
    is_active: bool
    must_change_password: bool
    patient_id: UUID | None
    doctor_id: UUID | None

class TokenOut(BaseModel):
    access_token: str
    token_type: Literal['bearer']
    must_change_password: bool

class SlotOut(BaseModel):
    id: UUID
    doctor_id: UUID
    service_id: UUID
    start_at: datetime
    end_at: datetime
    duration_minutes: int
    is_withdrawn: bool
    created_at: datetime
    updated_at: datetime
    service_name: str | None = None
    price_minor: int | None = None
    availability: str | None = None

class CheckoutOut(BaseModel):
    id: UUID
    patient_id: UUID
    slot_id: UUID
    doctor_id: UUID
    service_id: UUID
    start_at_snapshot: datetime
    end_at_snapshot: datetime
    amount_minor: int
    currency: str
    status: str
    expires_at: datetime
    created_at: datetime
    updated_at: datetime
    payment_status: str
    refund_status: str
    payment_link_url: str | None
    last_error: str | None
    appointment_id: UUID | None
    appointment_number: int | None

class AppointmentOut(BaseModel):
    id: UUID
    appointment_number: int
    checkout_id: UUID
    patient_id: UUID
    slot_id: UUID
    doctor_id: UUID
    service_id: UUID
    start_at: datetime
    end_at: datetime
    service_duration_minutes: int
    amount_minor: int
    currency: str
    status: str
    cancellation_reason: str | None
    created_at: datetime
    updated_at: datetime
    doctor_name: str | None = None
    patient_name: str | None = None
    service_name: str | None = None

class AppointmentPage(BaseModel):
    items: list[AppointmentOut]
    total: int
    limit: int
    offset: int

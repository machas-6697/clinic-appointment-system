from functools import lru_cache
from pathlib import Path
from typing import Literal
from pydantic import SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
ROOT = Path(__file__).resolve().parents[3]

class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=ROOT / '.env', extra='ignore')
    db_host: str = '127.0.0.1'
    db_port: int = 5400
    db_name: str = 'clinic_appointment'
    db_user: str = 'clinic_app'
    db_password: SecretStr = SecretStr('')
    redis_host: str = '127.0.0.1'
    redis_port: int = 6000
    redis_password: SecretStr = SecretStr('')
    redis_db: int = 0
    jwt_secret: SecretStr = SecretStr('')
    payment_mode: Literal['razorpay'] = 'razorpay'
    razorpay_key_id: str = ''
    razorpay_key_secret: SecretStr = SecretStr('')
    email_provider: Literal['mailpit', 'brevo'] = 'mailpit'
    mailpit_host: str = '127.0.0.1'
    mailpit_port: int = 1025
    brevo_api_key: SecretStr = SecretStr('')
    brevo_allowed_recipient: str = ''
    email_from: str = 'clinic@example.test'
    api_base_url: str = 'http://127.0.0.1:8000/api/v1'
    app_url: str = 'http://127.0.0.1:8501'

    @model_validator(mode='after')
    def validate_secrets(self):
        if len(self.jwt_secret.get_secret_value()) < 32 or self.jwt_secret.get_secret_value().startswith('replace-'):
            raise ValueError('JWT_SECRET must be a generated random secret of at least 32 characters')
        if self.razorpay_key_id and (not self.razorpay_key_id.startswith('rzp_test_')):
            raise ValueError('Only Razorpay Test Mode keys are allowed')
        if self.email_provider == 'brevo' and (not self.brevo_api_key.get_secret_value() or not self.brevo_allowed_recipient):
            raise ValueError('Brevo needs an API key and one controlled BREVO_ALLOWED_RECIPIENT')
        return self

@lru_cache
def settings() -> Settings:
    return Settings()

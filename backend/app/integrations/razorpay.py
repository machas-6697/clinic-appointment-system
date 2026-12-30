from datetime import datetime, timezone
import httpx
from backend.app.core.config import settings
from backend.app.core.errors import DomainError

class Razorpay:

    def request(self, method, path, **kwargs):
        s = settings()
        if not s.razorpay_key_id.startswith('rzp_test_') or not s.razorpay_key_secret.get_secret_value():
            raise DomainError(503, 'PAYMENT_NOT_CONFIGURED', 'Configure Razorpay Test Mode credentials.')
        try:
            with httpx.Client(base_url='https://api.razorpay.com/v1/', auth=(s.razorpay_key_id, s.razorpay_key_secret.get_secret_value()), timeout=10.0) as client:
                r = client.request(method, path, **kwargs)
                r.raise_for_status()
                return r.json()
        except (httpx.HTTPError, ValueError):
            raise DomainError(502, 'PAYMENT_PROVIDER_ERROR', 'Provider outcome unavailable; reconciliation required.') from None

    def create(self, checkout):
        return self.request('POST', 'payment_links', json={'amount': checkout['amount_minor'], 'currency': 'INR', 'accept_partial': False, 'reference_id': str(checkout['id']), 'description': 'Clinic appointment (TEST)', 'expire_by': int(checkout['expires_at'].timestamp()), 'notify': {'sms': False, 'email': False}, 'reminder_enable': False})

    def lookup(self, reference):
        data = self.request('GET', 'payment_links', params={'reference_id': reference})
        rows = data.get('payment_links', data.get('items', []))
        matches = [r for r in rows if r.get('reference_id') == reference]
        if len(matches) > 1:
            raise DomainError(502, 'PAYMENT_AMBIGUOUS', 'Multiple provider links require manual investigation.')
        return matches[0] if matches else None

    def fetch(self, id):
        return self.request('GET', f'payment_links/{id}')

    def cancel(self, id):
        return self.request('POST', f'payment_links/{id}/cancel')

    def payment(self, id):
        return self.request('GET', f'payments/{id}')

    def refund(self, id, amount, reference):
        return self.request('POST', f'payments/{id}/refund', json={'amount': amount, 'receipt': reference})

    def refunds(self, id):
        return self.request('GET', f'payments/{id}/refunds', params={'count': 100}).get('items', [])

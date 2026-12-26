from fastapi.testclient import TestClient
from backend.app.main import app
from backend.app.core.config import settings

def test_api_contract(monkeypatch):
    monkeypatch.setenv('JWT_SECRET', 'test-only-secret-' * 4)
    monkeypatch.setenv('EMAIL_PROVIDER', 'mailpit')
    monkeypatch.setenv('RAZORPAY_KEY_ID', '')
    settings.cache_clear()
    try:
        with TestClient(app) as c:
            assert c.get('/health/live').status_code == 200
            r = c.get('/api/v1/appointments')
            assert r.status_code == 401 and 'X-Request-ID' in r.headers
            r = c.post('/api/v1/auth/register', json={'password': 'private-value'})
            assert r.status_code == 422 and 'private-value' not in r.text
            r = c.get('/api/v1/appointments', headers={'Authorization': 'Bearer invalid'})
            assert r.status_code == 401
            assert '/api/v1/checkouts/{id}/verify-payment' in c.get('/openapi.json').json()['paths']
    finally:
        settings.cache_clear()

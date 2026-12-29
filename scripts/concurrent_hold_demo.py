"""Two competing authenticated HTTP requests; no payment call is made."""
from concurrent.futures import ThreadPoolExecutor
from getpass import getpass
from uuid import UUID, uuid4
import httpx

def main():
    slot = str(UUID(input('Eligible slot UUID: ').strip()))
    tokens = [getpass('Patient A bearer token: ').strip(), getpass('Patient B bearer token: ').strip()]

    def reserve(token):
        with httpx.Client(timeout=30) as client:
            response = client.post('http://127.0.0.1:8000/api/v1/checkouts', json={'slot_id': slot}, headers={'Authorization': 'Bearer ' + token, 'Idempotency-Key': str(uuid4())})
        body = response.json()
        return (response.status_code, body.get('id') or body.get('error', {}).get('code'), response.headers.get('X-Request-ID'))
    with ThreadPoolExecutor(2) as executor:
        results = list(executor.map(reserve, tokens))
    for i, result in enumerate(results):
        print('Patient', i + 1, result)
    print('Expected one 201 and one 409 with eligible accounts/slot. Release winning hold through its owner.')
if __name__ == '__main__':
    main()

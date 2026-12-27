from getpass import getpass
from email_validator import validate_email, EmailNotValidError
from backend.app.core.security import hash_password
from backend.app.db.session import tx, one
from backend.app.modules.common import audit

def main():
    email = validate_email(input('Admin email: ').strip(), check_deliverability=False).normalized.lower()
    password = getpass('Admin password (12+ characters): ')
    if not 12 <= len(password) <= 128 or password != getpass('Repeat password: '):
        raise SystemExit('Password length or confirmation invalid.')
    with tx() as s:
        if one(s, "SELECT 1 FROM users WHERE role='ADMIN'"):
            raise SystemExit('An administrator already exists; bootstrap only once.')
        r = one(s, "INSERT INTO users(email,password_hash,role) VALUES(:email,:pw,'ADMIN') RETURNING id", email=email, pw=hash_password(password))
        audit(s, r['id'], 'ADMIN_BOOTSTRAPPED', 'user', r['id'])
    print('Administrator created.')
if __name__ == '__main__':
    main()

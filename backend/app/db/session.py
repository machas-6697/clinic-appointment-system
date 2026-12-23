from contextlib import contextmanager
from functools import lru_cache
from sqlalchemy import create_engine, text, URL
from sqlalchemy.orm import Session
from backend.app.core.config import settings

@lru_cache
def engine():
    s = settings()
    url = URL.create('postgresql+psycopg', username=s.db_user, password=s.db_password.get_secret_value(), host=s.db_host, port=s.db_port, database=s.db_name)
    return create_engine(url, pool_pre_ping=True, pool_size=5, max_overflow=10, pool_timeout=5, connect_args={'connect_timeout': 5, 'options': '-c lock_timeout=5000 -c statement_timeout=15000 -c timezone=UTC'})

@contextmanager
def tx():
    with Session(engine()) as session, session.begin():
        yield session

def execute(s, sql, **params):
    return s.execute(text(sql), params)

def one(s, sql, **params):
    row = execute(s, sql, **params).mappings().first()
    return dict(row) if row is not None else None

def many(s, sql, **params):
    return [dict(r) for r in execute(s, sql, **params).mappings()]

def clock(s):
    return execute(s, 'SELECT clock_timestamp()').scalar_one()

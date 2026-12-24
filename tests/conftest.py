"""Runs against a throwaway Postgres, never the real one: every table is emptied before each test.

TEST_DATABASE_URL=postgresql+psycopg2://user:pass@host/scratch python -m pytest tests
"""

import os
import sys
import types

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

url = os.environ["TEST_DATABASE_URL"]
if "grades_db" in url:
    raise RuntimeError("TEST_DATABASE_URL points at the application database.")

# database.py builds its engine for the production host at import time.
database = types.ModuleType("database")
database.engine = create_engine(url)
database.SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=database.engine)
sys.modules["database"] = database

import models


@pytest.fixture
def db():
    models.Base.metadata.create_all(bind=database.engine)
    models.ensure_schema_upgrades(database.engine)
    with database.engine.begin() as conn:
        for table in reversed(models.Base.metadata.sorted_tables):
            conn.execute(table.delete())
    session = database.SessionLocal()
    yield session
    session.close()

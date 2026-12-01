from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
from uuid import uuid4

import psycopg
from psycopg import sql
import pytest

from app.storage.postgres import CONNECTION_ENV
from tests.history_test_helpers import load_postgres_schema


_connect = psycopg.connect


@pytest.fixture(scope="session")
def postgres_test_server():
    if not all(shutil.which(binary) for binary in ("initdb", "pg_ctl", "postgres")):
        pytest.skip("PostgreSQL server binaries must be available on PATH")
    # Keep the socket path short and private. The server does not listen on TCP.
    with TemporaryDirectory(prefix="dota-test-pg-", dir="/tmp") as directory:
        data = Path(directory) / "data"
        subprocess.run(
            ["initdb", "-D", str(data), "-U", "test_user", "--auth=trust", "--no-locale", "-E", "UTF8"],
            check=True, stdout=subprocess.DEVNULL, timeout=30,
        )
        try:
            subprocess.run(
                ["pg_ctl", "-D", str(data), "-l", str(Path(directory) / "postgres.log"),
                 "-o", f"-h '' -k {directory} -p 5432", "-w", "start"],
                check=True, stdout=subprocess.DEVNULL, timeout=30,
            )
            yield dict(host=directory, port=5432, user="test_user", dbname="postgres", connect_timeout=5)
        finally:
            if (data / "postmaster.pid").exists():
                subprocess.run(
                    ["pg_ctl", "-D", str(data), "-m", "fast", "-w", "stop"],
                    check=True, stdout=subprocess.DEVNULL, timeout=30,
                )


@pytest.fixture
def postgres_db(postgres_test_server, monkeypatch):
    for name in ("PGHOSTADDR", "PGSERVICE", "PGOPTIONS"):
        monkeypatch.delenv(name, raising=False)
    database = "test_" + uuid4().hex
    with _connect(**postgres_test_server, autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(database)))
    options = dict(postgres_test_server, dbname=database)
    queries, calls = [], []

    class RecordingCursor(psycopg.Cursor):
        def execute(self, query, params=None, **kwargs):
            queries.append(query if isinstance(query, str) else query.as_string(self))
            return super().execute(query, params, **kwargs)

        def executemany(self, query, params_seq, **kwargs):
            queries.append(query if isinstance(query, str) else query.as_string(self))
            return super().executemany(query, params_seq, **kwargs)

    def connect(**kwargs):
        calls.append(kwargs)
        # All importer connections stay on the disposable database, including
        # calls that request read-only transactions or an owned transaction.
        return _connect(**(kwargs | options), cursor_factory=RecordingCursor)

    for key, name in CONNECTION_ENV.items():
        monkeypatch.setenv(name, str(options.get(key, "test-socket")))
    monkeypatch.setattr(psycopg, "connect", connect)
    with _connect(**options, autocommit=True, cursor_factory=RecordingCursor) as connection:
        load_postgres_schema(connection, "postgres_schema.sql")
        connection.events = queries
        connection.calls = calls
        queries.clear()
        yield connection

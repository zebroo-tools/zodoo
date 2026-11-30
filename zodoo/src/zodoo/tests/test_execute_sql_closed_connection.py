"""`_execute_sql` must report the real error when the server drops the connection.

Background: on a hosting setup `db reset` aborted with
"psycopg2.InterfaceError: connection already closed". That message came from
the `conn.rollback()` in the except branch: the server had closed the
connection while the statement ran, so the rollback failed as well and its
InterfaceError replaced the error that actually explains the abort.
"""

from __future__ import annotations

import psycopg2
import pytest

from .. import tools

ORIGINAL = "server closed the connection unexpectedly"


class _ClosingCursor:
    def __init__(self, conn):
        self.conn = conn

    def execute(self, sql, params=None):
        # psycopg2 marks the connection as broken (closed=2) when the
        # server goes away during a statement
        self.conn.closed = 2
        raise psycopg2.OperationalError(ORIGINAL)

    def close(self):
        pass


class _Connection:
    def __init__(self):
        self.closed = 0
        self.autocommit = False

    def cursor(self):
        return _ClosingCursor(self)

    def commit(self):
        raise AssertionError("commit must not be reached")

    def rollback(self):
        if self.closed:
            raise psycopg2.InterfaceError("connection already closed")

    def close(self):
        self.closed = 1


@pytest.fixture
def dropped_connection(monkeypatch):
    conn = tools.DBConnection("postgres", "localhost", 5432, "odoo", "secret")
    fake = _Connection()
    monkeypatch.setattr(conn, "get_psyco_connection", lambda db=None: fake)
    return conn, fake


def test_original_error_is_raised(dropped_connection):
    conn, _ = dropped_connection
    with pytest.raises(psycopg2.OperationalError, match=ORIGINAL):
        tools._execute_sql(conn, "select 1", fetchone=True, no_try=True)


def test_exists_db_reports_original_error(dropped_connection, monkeypatch):
    """The call chain from the abort: aggressive_drop_db -> _exists_db."""
    conn, fake = dropped_connection
    monkeypatch.setattr(
        tools.DBConnection, "get_psyco_connection", lambda self, db=None: fake
    )
    monkeypatch.setattr(tools, "_try_connect", lambda connection: None)
    with pytest.raises(psycopg2.OperationalError, match=ORIGINAL):
        tools._exists_db(conn, "odoo")

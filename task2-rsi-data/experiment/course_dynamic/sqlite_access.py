"""Read-only SQLite access shared by workflow runtimes."""

from contextlib import closing
from functools import lru_cache
from pathlib import Path
import sqlite3
import time

ROOT = Path(__file__).resolve().parents[3]


def ident(value):
    return '"' + value.replace('"', '""') + '"'


def read_connection(database):
    connection = sqlite3.connect((ROOT / database).resolve().as_uri() + '?mode=ro', uri=True)
    connection.execute('PRAGMA query_only=ON')
    started = time.monotonic()
    connection.set_progress_handler(lambda: int(time.monotonic() - started > 8), 1000)
    return connection


@lru_cache(maxsize=256)
def columns_for(database):
    with closing(read_connection(database)) as db:
        names = db.execute("SELECT name FROM sqlite_schema WHERE type='table' "
                           "AND name NOT LIKE 'sqlite_%' ORDER BY name").fetchall()
        return {row[0]: {column[1]: column[2] for column in
                         db.execute(f'PRAGMA table_info({ident(row[0])})')} for row in names}


def execute_sql(database, sql):
    allowed = {t.lower() for t in columns_for(database)}

    def authorize(action, arg1, arg2, db, view):
        if action in {sqlite3.SQLITE_SELECT, sqlite3.SQLITE_RECURSIVE}:
            return sqlite3.SQLITE_OK
        if action == sqlite3.SQLITE_READ and arg1 and arg1.lower() in allowed and db in ('main', None):
            return sqlite3.SQLITE_OK
        if action == sqlite3.SQLITE_FUNCTION and (arg2 or '').lower() not in {'load_extension', 'readfile', 'writefile'}:
            return sqlite3.SQLITE_OK
        return sqlite3.SQLITE_DENY

    try:
        with closing(read_connection(database)) as connection:
            connection.set_authorizer(authorize)
            cursor = connection.execute(sql)
            rows = cursor.fetchmany(50001)
            if len(rows) > 50000:
                raise ValueError('Query returned more than 50,000 rows')
            return {'status': 'executed', 'sql': sql, 'rows': rows,
                    'columns': [col[0] for col in cursor.description]}
    except (sqlite3.Error, ValueError) as error:
        return {'status': 'execution_error', 'sql': sql, 'reason': str(error)}


@lru_cache(maxsize=512)
def column_values(database, table, column, limit):
    t, c = ident(table), ident(column)
    with closing(read_connection(database)) as db:
        return db.execute(f'SELECT {c}, typeof({c}), COUNT(*) FROM {t} '
                          f'GROUP BY {c}, typeof({c}) ORDER BY 3 DESC, 2, 1 LIMIT ?', (limit,)).fetchall()

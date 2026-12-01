"""Explicit HR migrations. Never executed by importing or starting the web app."""
from datetime import datetime, timezone
from pathlib import Path
import re
import sqlite3

VERSION = '20261201_hr_staff_payroll'
ROOT = Path(__file__).resolve().parents[1]


def statements(direction='up'):
    suffix = '_down' if direction == 'down' else ''
    sql = (ROOT / 'migrations' / f'{VERSION}{suffix}.sql').read_text(encoding='utf-8')
    sql = re.sub(r'--[^\n]*', '', sql)
    return [s.strip() for s in sql.split(';') if s.strip()]


def migrate(conn, direction='up'):
    """Use the raw MySQL connection: the legacy wrapper deliberately skips DDL."""
    raw = getattr(conn, '_conn', conn)
    cursor = raw.cursor()
    if direction == 'down':
        # Do not allow rollback to silently destroy employment/payroll records.
        for statement in statements():
            match = re.search(r'CREATE TABLE IF NOT EXISTS (\w+)', statement)
            if not match:
                continue
            table = match[1]
            if table == 'hr_schema_versions':
                continue
            cursor.execute(f'SELECT COUNT(*) FROM {table}')
            row = cursor.fetchone()
            count = next(iter(row.values())) if isinstance(row, dict) else row[0]
            if count:
                raise ValueError('Rollback refused: HR records exist. Disable HR and retain the records.')
    for statement in statements(direction):
        index = re.match(r'CREATE INDEX (\w+) ON (\w+)', statement)
        if index:
            if isinstance(raw, sqlite3.Connection):
                statement = statement.replace('CREATE INDEX ', 'CREATE INDEX IF NOT EXISTS ', 1)
            else:
                cursor.execute('SELECT INDEX_NAME FROM information_schema.STATISTICS WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME=%s AND INDEX_NAME=%s', (index[2], index[1]))
                if cursor.fetchone():
                    continue
        if not isinstance(raw, sqlite3.Connection) and statement.startswith('CREATE TABLE'):
            statement += ' ENGINE=InnoDB DEFAULT CHARSET=utf8mb4'
        cursor.execute(statement)
    if direction == 'up':
        conn.execute('DELETE FROM hr_schema_versions WHERE version = ?', (VERSION,))
        conn.execute('INSERT INTO hr_schema_versions (version,applied_at) VALUES (?,?)',
                     (VERSION, datetime.now(timezone.utc).isoformat()))
    conn.commit()


def ready(conn):
    try:
        return bool(conn.execute('SELECT version FROM hr_schema_versions WHERE version = ?', (VERSION,)).fetchone())
    except Exception:
        conn.rollback()
        return False

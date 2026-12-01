"""Daily HR accrual/reconciliation entry point for Cloud Run Jobs or cron.

Schedule once daily after midnight Asia/Kolkata. Retries are safe. No app import
and no schema creation. Use the deployment's existing database credentials.
"""
import argparse
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from db import get_conn
from services import hr
from services.hr_schema import ready


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--institute-id', required=True, type=int)
    parser.add_argument('--date', type=hr.day, default=None)
    args = parser.parse_args()
    conn = get_conn()
    try:
        if not ready(conn):
            raise SystemExit('Apply the HR migration first.')
        if not conn.execute('SELECT id FROM institutes WHERE id=?', (args.institute_id,)).fetchone():
            raise SystemExit('Institute not found.')
        conn.commit()
        with hr.transaction(conn):
            count = hr.run_jobs(conn, args.institute_id, args.date)
        print(f'HR entitlement processing completed for {count} employees.')
    finally:
        conn.close()

"""Explicit, additive HR migration; down is allowed only while tables are empty."""
import argparse
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from db import get_conn
from services.hr_schema import migrate


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('direction', choices=['up', 'down'])
    args = parser.parse_args()
    conn = get_conn()
    try:
        migrate(conn, args.direction)
        print('HR schema ' + args.direction + ' completed.')
    finally:
        conn.close()

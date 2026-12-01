"""Exercise real MySQL DDL, the legacy SQL wrapper and row-level locking."""
from datetime import date
import threading
from uuid import uuid4

import pymysql
import pytest
from mysql_fixture import mysql_server
from db import MySQLConnectionWrapper
from services import hr
from services.hr_schema import migrate
from test_hr_module import employee_data, slip_data, leave_data


def test_mysql_schema_payroll_and_concurrent_leave(mysql_server,monkeypatch):
    monkeypatch.setattr(hr,'today',lambda:date(2026,12,1))
    database='hr_test_'+uuid4().hex[:16]
    admin=pymysql.connect(**mysql_server)
    with admin.cursor() as cur: cur.execute('CREATE DATABASE '+database+' CHARACTER SET utf8mb4')
    def connect():
        return MySQLConnectionWrapper(pymysql.connect(**mysql_server,database=database))
    conn=connect()
    try:
        with conn._conn.cursor() as cur:
            cur.execute('CREATE TABLE users (id BIGINT PRIMARY KEY,institute_id BIGINT,full_name VARCHAR(100),role VARCHAR(20),is_active INT)')
            cur.execute('CREATE TABLE branches (id BIGINT PRIMARY KEY,institute_id BIGINT,branch_name VARCHAR(100),address TEXT,is_active INT)')
            cur.execute('CREATE TABLE tenant_attendance_holidays (id BIGINT PRIMARY KEY,institute_id BIGINT,holiday_date VARCHAR(10),title VARCHAR(100))')
            cur.execute("INSERT INTO users VALUES (1,7,'Admin','admin',1),(10,7,'Staff','staff',1)")
            cur.execute("INSERT INTO branches VALUES (1,7,'Main','Bengaluru',1)")
        conn.commit()
        migrate(conn);migrate(conn)
        with hr.transaction(conn):
            hr.save_policy(conn,7,1,{'effective_from':'2020-01-01','policy_name':'KA','terms':'Statutory benefits'})
            hr.save_establishment(conn,7,1,{'branch_id':1,'employer_name':'Global IT','address':'Bengaluru',
                'employer_address':'Bengaluru','registration_number':'KA-TEST','signatory':'Director'})
            hr.add_employee(conn,7,1,employee_data(10))
            hr.sync_entitlements(conn,7,10)
            identifier=hr.create_slip(conn,7,1,slip_data())
            hr.publish_slip(conn,7,1,identifier,'2026-11-30','BANK-TEST')
        assert conn.execute('SELECT net_paise FROM hr_payroll_slips WHERE id=?',(identifier,)).fetchone()['net_paise']==2800000
        conn.commit()
        results=[]
        barrier=threading.Barrier(2)
        def submit(on):
            thread_conn=connect()
            barrier.wait()
            try:
                with hr.transaction(thread_conn): hr.request_leave(thread_conn,7,10,leave_data('ML',on))
                results.append('ok')
            except ValueError: results.append('insufficient')
            finally: thread_conn.close()
        workers=[threading.Thread(target=submit,args=(on,)) for on in ('2026-12-02','2026-12-04')]
        for worker in workers: worker.start()
        for worker in workers: worker.join(timeout=15)
        assert sorted(results)==['insufficient','ok']
        pending=conn.execute("SELECT id FROM hr_leave_requests WHERE institute_id=7 AND status='pending'").fetchone()['id']
        conn.commit()
        results.clear()
        def approve():
            thread_conn=connect()
            barrier.wait()
            try:
                with hr.transaction(thread_conn): hr.review_leave(thread_conn,7,1,pending,'approved','Independent approval')
                results.append('ok')
            except ValueError: results.append('already_reviewed')
            finally: thread_conn.close()
        workers=[threading.Thread(target=approve) for _ in range(2)]
        for worker in workers: worker.start()
        for worker in workers: worker.join(timeout=15)
        assert sorted(results)==['already_reviewed','ok']
        assert hr.balance(conn,7,10,'ML','2026-12')==0
    finally:
        conn.close()
        with admin.cursor() as cur: cur.execute('DROP DATABASE '+database)
        admin.close()

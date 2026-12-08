"""Improvement approval preserves results, isolation, audit and single-use exams."""
from datetime import date, timedelta
from pathlib import Path
import sqlite3
import threading

import pytest
from flask import Flask
from jinja2 import ChoiceLoader, DictLoader
from services.final_exam_improvement import allow_improvement, exam_history


@pytest.fixture
def database(tmp_path):
    path=tmp_path/'exam.db'
    def connect():
        c=sqlite3.connect(path,timeout=10,check_same_thread=False)
        c.row_factory=sqlite3.Row
        return c
    c=connect()
    c.executescript("""
        CREATE TABLE users(id INTEGER PRIMARY KEY,institute_id INTEGER,role TEXT,is_active INTEGER);
        CREATE TABLE students(id INTEGER PRIMARY KEY,institute_id INTEGER,student_code TEXT,full_name TEXT,phone TEXT,date_of_birth TEXT,branch_id INTEGER);
        CREATE TABLE courses(id INTEGER PRIMARY KEY,institute_id INTEGER,course_name TEXT);
        CREATE TABLE lms_programs(id INTEGER PRIMARY KEY,institute_id INTEGER,course_id INTEGER,program_name TEXT);
        CREATE TABLE certificates(id INTEGER PRIMARY KEY,institute_id INTEGER,student_id INTEGER,course_id INTEGER,status TEXT,certificate_number TEXT);
        CREATE TABLE certificate_settings(id INTEGER PRIMARY KEY,default_pass_percentage REAL);
        CREATE TABLE lms_final_exam_applications(id INTEGER PRIMARY KEY AUTOINCREMENT,institute_id INTEGER,student_id INTEGER,course_id INTEGER,verified_name TEXT,verified_phone TEXT,verified_dob TEXT,requested_exam_date TEXT,status TEXT,applied_on TEXT);
        CREATE TABLE lms_final_exam_attempts(id INTEGER PRIMARY KEY,application_id INTEGER UNIQUE,institute_id INTEGER,student_id INTEGER,course_id INTEGER,score_percent REAL,correct_count INTEGER,total_questions INTEGER,question_ids_json TEXT,submitted_answers_json TEXT,correct_answers_json TEXT,submitted_at TEXT);
        CREATE TABLE activity_logs(id INTEGER PRIMARY KEY,institute_id INTEGER,user_id INTEGER,branch_id INTEGER,action_type TEXT,module_name TEXT,record_id INTEGER,description TEXT,created_at TEXT);
        INSERT INTO users VALUES(1,7,'admin',1),(2,7,'staff',1),(3,8,'admin',1),(4,7,'admin',0);
        INSERT INTO students VALUES(10,7,'1516687','Test Student','555','2000-01-01',1),(20,8,'OTHER','Other Student','555','2000-01-01',2);
        INSERT INTO courses VALUES(1,7,'Course'),(2,8,'Foreign Course');
        INSERT INTO lms_programs VALUES(1,7,1,'Program'),(2,8,2,'Foreign Program');
        INSERT INTO certificate_settings VALUES(1,50);
        INSERT INTO lms_final_exam_applications VALUES(135,7,10,1,'Test Student','555','2000-01-01','2026-01-01','APPROVED','2026-01-01'),(136,8,20,2,'Other Student','555','2000-01-01','2026-01-01','APPROVED','2026-01-01');
        INSERT INTO lms_final_exam_attempts VALUES(1,135,7,10,1,10,1,10,'[]','{}','{}','2026-01-01'),(2,136,8,20,2,90,9,10,'[]','{}','{}','2026-01-01');
    """)
    c.close()
    return connect


def approve(c,**kw):
    return allow_improvement(c,kw.get('tenant',7),kw.get('actor',1),kw.get('source',135),kw.get('day',date.today().isoformat()),kw.get('reason','Requested improvement'))


def test_approval_retains_original_and_records_reason(database):
    c=database(); before=dict(c.execute('SELECT * FROM lms_final_exam_attempts WHERE id=1').fetchone())
    ident=approve(c)
    row=c.execute('SELECT * FROM lms_final_exam_applications WHERE id=?',(ident,)).fetchone()
    assert row['status']=='APPROVED' and row['institute_id']==7 and row['student_id']==10
    assert dict(c.execute('SELECT * FROM lms_final_exam_attempts WHERE id=1').fetchone())==before
    audit=c.execute('SELECT * FROM activity_logs').fetchone()
    assert audit['user_id']==1 and audit['record_id']==ident and '135' in audit['description'] and 'Requested improvement' in audit['description']
    assert len(exam_history(c.cursor(),7,10,1))==2
    assert not exam_history(c.cursor(),8,10,1)


@pytest.mark.parametrize('changes', [{'actor':2},{'actor':3},{'actor':4},{'source':136},{'tenant':8}, {'day':'bad'},{'day':(date.today()-timedelta(days=1)).isoformat()},{'reason':''},{'reason':'a'*1001}])
def test_invalid_approval_makes_no_changes(database,changes):
    c=database()
    with pytest.raises((ValueError,PermissionError)): approve(c,**changes)
    assert c.execute('SELECT COUNT(*) FROM lms_final_exam_applications').fetchone()[0]==2
    assert c.execute('SELECT COUNT(*) FROM activity_logs').fetchone()[0]==0


def test_duplicate_approval_and_unsubmitted_source_blocked(database):
    c=database(); ident=approve(c)
    with pytest.raises(ValueError,match='uncompleted'): approve(c)
    with pytest.raises(ValueError,match='complete the original'): approve(c,source=ident)
    assert c.execute('SELECT COUNT(*) FROM activity_logs').fetchone()[0]==1


def test_existing_certificate_blocks_approval(database):
    c=database(); c.execute("INSERT INTO certificates VALUES(1,7,10,1,'Active','CERT-1')"); c.commit()
    with pytest.raises(ValueError,match='certificate'): approve(c)


def test_audit_failure_rolls_back_application(database):
    c=database(); c.execute('DROP TABLE activity_logs'); c.commit()
    with pytest.raises(sqlite3.OperationalError): approve(c)
    assert c.execute('SELECT COUNT(*) FROM lms_final_exam_applications').fetchone()[0]==2


def test_concurrent_approval_creates_one_new_application(database):
    results=[]
    def run():
        c=database()
        try: results.append(approve(c))
        except ValueError: results.append(None)
        finally: c.close()
    threads=[threading.Thread(target=run) for _ in range(2)]
    for t in threads:t.start()
    for t in threads:t.join()
    assert sum(r is not None for r in results)==1


@pytest.fixture
def web(database,monkeypatch):
    from modules.exams import routes
    app=Flask(__name__,template_folder=str(Path(__file__).resolve().parents[1]/'templates'))
    app.config.update(TESTING=True,SECRET_KEY='test')
    app.register_blueprint(routes.exams_bp)
    app.add_url_rule('/login',endpoint='core.login',view_func=lambda:'login')
    app.add_url_rule('/dashboard',endpoint='core.dashboard',view_func=lambda:'dashboard')
    app.add_url_rule('/student/dashboard',endpoint='students.dashboard',view_func=lambda:'dashboard')
    app.add_url_rule('/certificate/<int:cert_id>',endpoint='certificates.student_certificate_view',view_func=lambda cert_id:'certificate')
    shell='{% for m in get_flashed_messages() %}{{ m }}{% endfor %}{% block content %}{% endblock %}'
    app.jinja_loader=ChoiceLoader([DictLoader({'base.html':shell,'students/base.html':shell}),app.jinja_loader])
    app.jinja_env.globals['csrf_token']=lambda:'test-token'
    app.jinja_env.filters['format_ist_datetime']=str
    monkeypatch.setattr(routes,'get_conn',database)
    if hasattr(routes,'requires_staff_grading'):
        monkeypatch.setattr(routes,'requires_staff_grading',lambda *args:False)
    monkeypatch.setattr(routes,'get_current_institute_id',lambda default=1:7)
    monkeypatch.setattr(routes,'_build_mock_review_items',lambda *args:[])
    from modules.certificates.services import EligibilityService
    monkeypatch.setattr(EligibilityService,'check_eligibility',lambda *args:(False,dict(has_passed_exam=False,syllabus_completed=True,assignments_completed=True,is_profile_verified=True,no_dues=True,is_invoiced=True),dict(exam_threshold=50,syllabus=dict(completed=1,total=1),assignments=dict(submitted=1,total=1),dues=dict(balance=0))))
    client=app.test_client()
    with client.session_transaction() as s:s.update(user_id=1,institute_id=7,role='admin')
    return app,client,routes


def test_admin_workflow_and_staff_denial(web,database):
    _,client,_=web
    page=client.get('/lms_admin/final-exam/applications/135/result')
    assert page.status_code==200 and b'Allow Improvement Exam' in page.data and b'10.0%' in page.data
    assert client.get('/lms_admin/final-exam/applications/135/improvement').status_code==405
    response=client.post('/lms_admin/final-exam/applications/135/improvement',data={'requested_exam_date':date.today().isoformat(),'reason':'Retake requested'},follow_redirects=True)
    assert b'Improvement exam approved' in response.data and b'has not been submitted' in response.data
    assert b'Allow Improvement Exam' not in response.data
    with client.session_transaction() as s:s['role']='staff';s['user_id']=2
    assert client.post('/lms_admin/final-exam/applications/135/improvement',data={}).status_code==302
    assert database().execute('SELECT COUNT(*) FROM activity_logs').fetchone()[0]==1


def test_student_can_take_improvement_and_keeps_old_result(web,database,monkeypatch):
    _,client,routes=web
    c=database(); ident=approve(c); c.close()
    monkeypatch.setattr(routes,'_student_required_redirect',lambda **kwargs:None)
    monkeypatch.setattr(routes,'_get_student_programs',lambda *args:[dict(id=1,course_id=1,program_name='Program')])
    monkeypatch.setattr(routes,'_final_exam_checks',lambda *args:dict(all_passed=True,syllabus=dict(passed=True,completed=1,total=1),assignments=dict(passed=True,submitted=1,total=1),dues=dict(passed=True,balance=0),profile=dict(passed=True,score=100)))
    with client.session_transaction() as s:s.clear();s.update(student_id=10,institute_id=7)
    page=client.get('/student/final-exam/apply?program_id=1')
    assert page.status_code==200 and f'/student/final-exam/take/{ident}'.encode() in page.data
    assert b'10.0%' in page.data and b'/student/final-exam/result/135' in page.data
    assert client.get('/student/final-exam/result/135').status_code==200
    # A completed application remains single-use, even after improvement approval.
    page=client.get('/student/final-exam/take/135')
    assert page.status_code==302


def test_improvement_submission_is_single_use_and_preserves_previous_score(web,database,monkeypatch):
    _,client,routes=web
    c=database(); ident=approve(c); c.close()
    monkeypatch.setattr(routes,'_student_required_redirect',lambda **kwargs:None)
    with client.session_transaction() as s:
        s.clear();s.update(student_id=10,institute_id=7,final_exam_answers=dict(
            application_id=ident,course_id=1,question_ids=[1,2],answers={'1':'A','2':'B'}))
    response=client.post('/student/final-exam/submit',data={'answer_1':'A','answer_2':'B'})
    assert response.status_code==302
    c=database()
    assert c.execute('SELECT score_percent FROM lms_final_exam_attempts WHERE application_id=?',(ident,)).fetchone()[0]==100
    assert c.execute('SELECT score_percent FROM lms_final_exam_attempts WHERE application_id=135').fetchone()[0]==10
    with client.session_transaction() as s:
        s['final_exam_answers']=dict(application_id=ident,course_id=1,question_ids=[1,2],answers={'1':'A','2':'B'})
    client.post('/student/final-exam/submit',data={})
    assert c.execute('SELECT COUNT(*) FROM lms_final_exam_attempts WHERE application_id=?',(ident,)).fetchone()[0]==1
    assert c.execute('SELECT score_percent FROM lms_final_exam_attempts WHERE application_id=?',(ident,)).fetchone()[0]==100


def test_foreign_student_cannot_take_or_submit_improvement(web,database,monkeypatch):
    _,client,routes=web
    c=database(); ident=approve(c); c.close()
    monkeypatch.setattr(routes,'_student_required_redirect',lambda **kwargs:None)
    with client.session_transaction() as s:
        s.clear();s.update(student_id=20,institute_id=7,final_exam_answers=dict(
            application_id=ident,course_id=1,question_ids=[1],answers={'1':'A'}))
    assert client.get(f'/student/final-exam/take/{ident}').status_code==302
    assert client.post('/student/final-exam/submit',data={'answer_1':'A'}).status_code==302
    assert database().execute('SELECT COUNT(*) FROM lms_final_exam_attempts').fetchone()[0]==2


def test_improvement_date_window(web,database):
    _,_,routes=web
    for offset,expected in [(-2,False),(-1,True),(0,True),(1,False)]:
        assert routes._is_final_exam_unlocked(dict(status='APPROVED',requested_exam_date=(date.today()+timedelta(days=offset)).isoformat())) is expected


from mysql_fixture import mysql_server


@pytest.fixture
def mysql_database(database,mysql_server):
    import pymysql
    import uuid
    from db import MySQLConnectionWrapper
    options=dict(mysql_server)
    name='test_improvement_'+uuid.uuid4().hex[:12]
    admin=pymysql.connect(**options)
    with admin.cursor() as cur:cur.execute('CREATE DATABASE '+name)
    admin.commit()
    options['database']=name
    raw=pymysql.connect(**options)
    source=database()
    with raw.cursor() as cur:
        for sql in source.iterdump():
            if sql.startswith(('BEGIN','COMMIT','DELETE FROM "sqlite_sequence"','INSERT INTO "sqlite_sequence"')):continue
            sql=sql.replace('INTEGER PRIMARY KEY AUTOINCREMENT','INTEGER PRIMARY KEY').replace('INTEGER PRIMARY KEY','INTEGER PRIMARY KEY AUTO_INCREMENT')
            sql=sql.replace('INSERT INTO "','INSERT INTO `').replace('" VALUES','` VALUES')
            cur.execute(sql)
    raw.commit();raw.close();source.close()
    connections=[]
    def connect():
        c=MySQLConnectionWrapper(pymysql.connect(**options));connections.append(c)
        return c
    try:yield connect
    finally:
        for c in connections:
            if c._conn.open:c.close()
        with admin.cursor() as cur:cur.execute('DROP DATABASE '+name)
        admin.close()


def test_mysql_approval_audit_and_preservation(mysql_database):
    test_approval_retains_original_and_records_reason(mysql_database)
    c=mysql_database()
    with pytest.raises(ValueError,match='uncompleted'):approve(c)
    c.close()


def test_mysql_serializes_parallel_approvals(mysql_database):
    test_concurrent_approval_creates_one_new_application(mysql_database)

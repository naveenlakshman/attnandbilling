"""HR invariants against disposable databases; never use configured ERP data."""
from datetime import date, datetime, timedelta, timezone
from io import BytesIO
import json
import re
import sqlite3
import threading

import pytest
from flask import Flask
from jinja2 import DictLoader, ChoiceLoader

from services import hr
from services.hr_schema import migrate, ready


@pytest.fixture
def connect(tmp_path, monkeypatch):
    monkeypatch.setattr(hr, 'today', lambda:date(2026,12,1))
    database = tmp_path/'hr.db'
    def factory():
        conn = sqlite3.connect(database, timeout=10, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        return conn
    conn = factory()
    conn.executescript('''
        CREATE TABLE users (id INTEGER PRIMARY KEY,institute_id INTEGER,full_name TEXT,role TEXT,is_active INTEGER);
        CREATE TABLE branches (id INTEGER PRIMARY KEY,institute_id INTEGER,branch_name TEXT,address TEXT,is_active INTEGER);
        CREATE TABLE tenant_attendance_holidays (id INTEGER PRIMARY KEY,institute_id INTEGER,holiday_date TEXT,title TEXT);
        CREATE TABLE batches (id INTEGER PRIMARY KEY,branch_id INTEGER,batch_name TEXT,trainer_id INTEGER,
          start_date TEXT,end_date TEXT,start_time TEXT,end_time TEXT,status TEXT);
        INSERT INTO users VALUES (1,7,'HR Admin','admin',1),(10,7,'Anita Trainer','staff',1),
          (11,7,'Rahul Trainer','staff',1),(12,7,'HR Officer','staff',1),(20,16,'Foreign Staff','admin',1);
        INSERT INTO branches VALUES (1,7,'Global IT Main','Bengaluru',1),(2,16,'Other Institute','Foreign',1);
        INSERT INTO batches VALUES (1,1,'Python Morning',10,'2026-01-01','2026-12-31','09:00','10:00','active'),
          (2,2,'Foreign Batch',20,'2026-01-01','2026-12-31','09:00','10:00','active');
    ''')
    migrate(conn)
    for tenant, branch, actor in [(7,1,1),(16,2,20)]:
        with hr.transaction(conn):
            hr.save_policy(conn, tenant, actor, {'effective_from':'2020-01-01','policy_name':'Karnataka policy',
                'slcl_days':12,'carry_days':45,'terms':'Statutory and contractual benefits preserved.'})
            hr.save_establishment(conn, tenant, actor, {'branch_id':branch,'employer_name':'Global IT Education' if tenant==7 else 'Foreign employer',
                'address':'Bengaluru','employer_address':'Bengaluru','registration_number':'KA-TEST','signatory':'Director'})
    for staff_id, tenant, branch, gender in [(1,7,1,'male'),(10,7,1,'female'),(11,7,1,'male'),(12,7,1,'female'),(20,16,2,'female')]:
        with hr.transaction(conn):
            hr.add_employee(conn, tenant, 1 if tenant==7 else 20, employee_data(staff_id,branch,gender))
            hr.sync_entitlements(conn, tenant, staff_id)
    conn.close()
    return factory


def employee_data(staff_id, branch=1, gender='female'):
    return {'user_id':staff_id,'branch_id':branch,'employee_number':f'EMP-{staff_id}','joined_on':'2026-01-01',
        'birth_date':'1995-02-15','gender':gender,'employment_type':'permanent','designation':'Trainer',
        'nature_of_work':'Classroom teaching','wage_scale':'Monthly','monthly_basic':'25000',
        'working_days':'0,1,2,3,4,5','shift_start':'09:00','shift_end':'18:00','break_minutes':60,
        'terms':'Paid monthly. Statutory leave and weekly rest apply.','postal_address':'Bengaluru',
        'permanent_address':'Mysuru','parent_name':'Parent Name'}


def slip_data(staff_id=10, month='2026-11'):
    return {'user_id':staff_id,'salary_month':month,'paid_days':28,'lop_days':2,
        'earnings':[{'name':'Basic','amount':'25000.10'},{'name':'HRA','amount':'5000'}],
        'deductions':[{'name':'PF','amount':'1800.10'},{'name':'Professional tax','amount':'200'}]}


def leave_data(kind='SLCL', start='2026-12-02', end=None):
    return {'leave_type':kind,'from_date':start,'to_date':end or start,'reason':'Personal leave','days_per_date':1}


@pytest.mark.parametrize('worked,expected',[(0,0),(18,0),(20,2),(38,2),(40,2),(58,2),(60,4),(80,4),(480,24)])
def test_earned_leave_rounds_cumulative_days_once(worked, expected):
    assert hr.earned_units(worked)==expected


def test_migration_is_repeatable_and_empty_rollback_is_reversible(tmp_path):
    conn=sqlite3.connect(tmp_path/'migration.db')
    migrate(conn); migrate(conn)
    assert ready(conn)
    migrate(conn,'down')
    assert not ready(conn)
    migrate(conn)
    assert ready(conn)
    conn.close()


def test_rollback_preserves_employment_records(connect):
    conn=connect()
    with pytest.raises(ValueError,match='records exist'):
        migrate(conn,'down')
    assert ready(conn)
    assert conn.execute('SELECT COUNT(*) FROM hr_employees').fetchone()[0]==5


def test_holidays_weekly_rest_and_half_day_leave_are_charged_correctly(connect):
    conn=connect()
    conn.execute("INSERT INTO tenant_attendance_holidays VALUES (1,7,'2026-12-03','Holiday')")
    conn.commit()
    with hr.transaction(conn):
        identifier=hr.request_leave(conn,7,10,leave_data(start='2026-12-02',end='2026-12-07'))
    # Wed/Fri/Sat/Mon; Thursday is holiday and Sunday is rest.
    assert conn.execute('SELECT SUM(units) FROM hr_leave_days WHERE request_id=?',(identifier,)).fetchone()[0]==8
    assert hr.reserved(conn,7,10,'SLCL','2026-01-01')==8
    assert hr.balance(conn,7,10,'SLCL','2026-01-01')==24
    with hr.transaction(conn):
        hr.review_leave(conn,7,1,identifier,'approved','Approved')
    assert hr.balance(conn,7,10,'SLCL','2026-01-01')==16
    with hr.transaction(conn):
        hr.review_leave(conn,7,10,identifier,'cancelled','Changed plans')
    assert hr.balance(conn,7,10,'SLCL','2026-01-01')==24
    with hr.transaction(conn):
        half=hr.request_leave(conn,7,10,{**leave_data(),'days_per_date':'0.5'})
    assert hr.reserved(conn,7,10,'SLCL','2026-01-01')==1


def test_insufficient_overlap_and_self_approval_are_rejected(connect):
    conn=connect()
    with hr.transaction(conn):
        identifier=hr.request_leave(conn,7,10,leave_data())
    for action in [lambda:hr.request_leave(conn,7,10,leave_data()),
                   lambda:hr.review_leave(conn,7,10,identifier,'approved','Self approval')]:
        with pytest.raises(ValueError), hr.transaction(conn): action()
    with pytest.raises(ValueError,match='Insufficient'), hr.transaction(conn):
        hr.request_leave(conn,7,10,leave_data('EL','2026-12-04'))


def test_menstrual_leave_expires_monthly_and_cannot_be_borrowed(connect,monkeypatch):
    conn=connect()
    with hr.transaction(conn):
        identifier=hr.request_leave(conn,7,10,leave_data('ML'))
    with pytest.raises(ValueError,match='Insufficient'), hr.transaction(conn):
        hr.request_leave(conn,7,10,leave_data('ML','2026-12-04'))
    with pytest.raises(ValueError,match='period boundary'), hr.transaction(conn):
        hr.request_leave(conn,7,10,leave_data('ML','2027-01-04'))
    monkeypatch.setattr(hr,'today',lambda:date(2027,1,4))
    with hr.transaction(conn): hr.run_jobs(conn,7)
    assert conn.execute('SELECT status FROM hr_leave_requests WHERE id=?',(identifier,)).fetchone()[0]=='expired'
    assert hr.balance(conn,7,10,'ML','2027-01')==2
    assert hr.reserved(conn,7,10,'ML','2027-01')==0
    with hr.transaction(conn): hr.run_jobs(conn,7)
    assert hr.balance(conn,7,10,'ML','2027-01')==2


@pytest.mark.parametrize('birth,gender,allowed', [('2008-12-02','female',False),('2008-12-01','female',True),
    ('1973-12-01','female',False),('1974-12-01','female',True),('1995-01-01','male',False)])
def test_menstrual_age_and_gender_eligibility(birth,gender,allowed):
    profile={'birth_date':birth,'gender':gender}
    if allowed: assert hr.leave_period(profile,'ML',date(2026,12,1))=='2026-12'
    else:
        with pytest.raises(ValueError): hr.leave_period(profile,'ML',date(2026,12,1))


def test_service_year_and_leap_day_anniversaries():
    profile={'joined_on':'2024-02-29'}
    assert hr.leave_period(profile,'SLCL',date(2025,2,27))=='2024-02-29'
    assert hr.leave_period(profile,'SLCL',date(2025,2,28))=='2025-02-28'
    assert hr.leave_period(profile,'SLCL',date(2026,3,1))=='2026-02-28'


def test_attendance_after_exit_and_underage_employment_are_rejected(connect):
    conn=connect()
    conn.execute("UPDATE hr_employees SET left_on='2026-11-30' WHERE user_id=10 AND institute_id=7")
    conn.commit()
    with pytest.raises(ValueError,match='employment dates'),hr.transaction(conn):
        hr.record_attendance(conn,7,1,{'user_id':10,'attendance_date':'2026-12-01','status':'present','worked_minutes':480,'reason':'Roster'})
    with pytest.raises(ValueError,match='adult staff'),hr.transaction(conn):
        hr.add_employee(conn,7,1,{**employee_data(11),'birth_date':'2010-01-01'})


def test_attendance_correction_cannot_remove_reserved_accrual(connect):
    conn=connect()
    for i in range(10):
        on=date(2026,11,1)+timedelta(days=i)
        conn.execute('''INSERT INTO hr_attendance_days VALUES (7,10,?,1,'present',480,2,'Imported roster',1,?)''',(str(on),hr.stamp()))
    conn.commit()
    with hr.transaction(conn):
        hr.sync_entitlements(conn,7,10)
        hr.request_leave(conn,7,10,leave_data('EL'))
    with pytest.raises(ValueError,match='reserved leave'),hr.transaction(conn):
        hr.record_attendance(conn,7,1,{'user_id':10,'attendance_date':'2026-11-10','status':'absent','worked_minutes':0,'reason':'Correct roster'})
    assert conn.execute("SELECT qualifying_units FROM hr_attendance_days WHERE attendance_date='2026-11-10' AND user_id=10").fetchone()[0]==2


def test_staff_clock_events_preserve_actual_work_and_rest(connect,monkeypatch):
    conn=connect()
    class Clock(datetime):
        instant=datetime(2026,12,1,3,30,tzinfo=timezone.utc)
        @classmethod
        def now(cls,tz=None): return cls.instant.astimezone(tz or timezone.utc)
    monkeypatch.setattr(hr,'datetime',Clock)
    for hour,minute,action in [(3,30,'in'),(7,30,'break_start'),(8,30,'break_end'),(12,30,'out')]:
        Clock.instant=datetime(2026,12,1,hour,minute,tzinfo=timezone.utc)
        with hr.transaction(conn): hr.punch(conn,7,10,action)
    row=conn.execute("SELECT * FROM hr_attendance_days WHERE user_id=10 AND attendance_date='2026-12-01'").fetchone()
    assert row['worked_minutes']==480 and row['qualifying_units']==2
    with pytest.raises(ValueError,match='previous event'),hr.transaction(conn): hr.punch(conn,7,10,'out')


def test_partial_clock_shift_keeps_actual_minutes(connect,monkeypatch):
    conn=connect()
    class Clock(datetime):
        instant=datetime(2026,12,1,3,30,tzinfo=timezone.utc)
        @classmethod
        def now(cls,tz=None): return cls.instant.astimezone(tz or timezone.utc)
    monkeypatch.setattr(hr,'datetime',Clock)
    with hr.transaction(conn): hr.punch(conn,7,10,'in')
    Clock.instant=datetime(2026,12,1,5,30,tzinfo=timezone.utc)
    with hr.transaction(conn): hr.punch(conn,7,10,'out')
    row=conn.execute("SELECT * FROM hr_attendance_days WHERE user_id=10 AND attendance_date='2026-12-01'").fetchone()
    assert row['worked_minutes']==120 and row['status']=='partial_work'


def test_policy_cannot_reduce_entitlements_or_rewrite_history(connect):
    conn=connect()
    with pytest.raises(ValueError,match='cannot reduce'),hr.transaction(conn):
        hr.save_policy(conn,7,1,{'effective_from':'2027-01-01','policy_name':'Reduced','slcl_days':6,'carry_days':45,'terms':'Terms'})
    with pytest.raises(ValueError,match='future'),hr.transaction(conn):
        hr.save_policy(conn,7,1,{'effective_from':'2026-01-01','policy_name':'Retroactive','terms':'Terms'})
    with hr.transaction(conn):
        hr.save_policy(conn,7,1,{'effective_from':'2027-01-01','policy_name':'Enhanced','slcl_days':15,'carry_days':60,'terms':'Enhanced terms'})
    assert hr.policy(conn,7,date(2026,12,1))['slcl_days']==12
    assert hr.policy(conn,7,date(2027,1,1))['slcl_days']==15


@pytest.mark.parametrize('opening,protected,expected',[(80,0,80),(120,0,90),(120,20,110),(120,60,120)])
def test_carry_cap_and_protected_refusals(connect,monkeypatch,opening,protected,expected):
    conn=connect()
    with hr.transaction(conn):
        hr.ledger(conn,7,10,'EL','2026',opening,'manual',date(2026,1,1),1,'Imported opening')
        conn.execute('''INSERT INTO hr_leave_requests
            (institute_id,id,user_id,leave_type,from_date,to_date,reason,status,protected_units,created_at)
            VALUES (7,'refusal',10,'EL','2026-12-20','2026-12-21','Leave','rejected',?,?)''',(protected,hr.stamp()))
    monkeypatch.setattr(hr,'today',lambda:date(2027,1,1))
    with hr.transaction(conn): hr.run_jobs(conn,7)
    assert hr.balance(conn,7,10,'EL','2027')==expected
    count=conn.execute('SELECT COUNT(*) FROM hr_leave_ledger').fetchone()[0]
    with hr.transaction(conn): hr.run_jobs(conn,7)
    assert conn.execute('SELECT COUNT(*) FROM hr_leave_ledger').fetchone()[0]==count


def test_attendance_accrual_corrections_and_week_limits(connect):
    conn=connect()
    for offset in range(10):
        on=date(2026,11,2)+timedelta(days=offset)
        if on.weekday()==6: continue
        with hr.transaction(conn):
            hr.record_attendance(conn,7,1,{'user_id':10,'attendance_date':str(on),'status':'present','worked_minutes':480,'reason':'Verified roster'})
    assert hr.balance(conn,7,10,'EL','2026')==0  # nine workdays: below half-day rounding threshold
    with hr.transaction(conn):
        hr.record_attendance(conn,7,1,{'user_id':10,'attendance_date':'2026-11-12','status':'present','worked_minutes':480,'reason':'Verified roster'})
    assert hr.balance(conn,7,10,'EL','2026')==2
    with hr.transaction(conn):
        hr.record_attendance(conn,7,1,{'user_id':10,'attendance_date':'2026-11-12','status':'absent','worked_minutes':0,'reason':'Correction'})
    assert hr.balance(conn,7,10,'EL','2026')==0
    assert conn.execute("SELECT COUNT(*) FROM hr_audit_events WHERE entity_type='attendance'").fetchone()[0]==11


def test_trainer_coverage_rejects_foreign_batches_and_overlaps(connect):
    conn=connect()
    with hr.transaction(conn): identifier=hr.request_leave(conn,7,10,leave_data())
    data={'request_id':identifier,'batch_id':1,'class_date':'2026-12-02','start_time':'09:00','end_time':'10:00','substitute_id':11}
    with pytest.raises(ValueError),hr.transaction(conn): hr.add_coverage(conn,7,1,{**data,'batch_id':2})
    with hr.transaction(conn): hr.add_coverage(conn,7,1,data)
    with pytest.raises(ValueError,match='overlapping'),hr.transaction(conn): hr.add_coverage(conn,7,1,data)
    with pytest.raises(ValueError,match='cover a class'),hr.transaction(conn): hr.request_leave(conn,7,11,leave_data())


def test_salary_money_snapshot_publication_and_revisions(connect):
    conn=connect()
    with hr.transaction(conn): identifier=hr.create_slip(conn,7,1,slip_data())
    row=dict(conn.execute('SELECT * FROM hr_payroll_slips WHERE id=?',(identifier,)).fetchone())
    assert (row['gross_paise'],row['deductions_paise'],row['net_paise'])==(3000010,200010,2800000)
    with hr.transaction(conn): hr.publish_slip(conn,7,1,identifier,'2026-11-30','BANK-123')
    with pytest.raises(ValueError,match='immutable'),hr.transaction(conn): hr.create_slip(conn,7,1,slip_data())
    conn.execute("UPDATE users SET full_name='Changed name' WHERE id=10")
    conn.execute("UPDATE hr_payroll_slips SET status='void' WHERE id=?",(identifier,))
    conn.commit()
    with hr.transaction(conn): second=hr.create_slip(conn,7,1,slip_data())
    assert second!=identifier
    assert conn.execute('SELECT revision FROM hr_payroll_slips WHERE id=?',(second,)).fetchone()[0]==2
    assert json.loads(row['snapshot_json'])['name']=='Anita Trainer'


@pytest.fixture
def web(connect,monkeypatch):
    from pathlib import Path
    from modules.hr import routes
    app=Flask(__name__, template_folder=str(Path(__file__).resolve().parents[1]/'templates'))
    app.config.update(SECRET_KEY='hr-tests-only',TESTING=True,HR_ENABLED=True)
    app.register_blueprint(routes.hr_bp)
    # Exercise real HR templates; the ERP shell has unrelated module dependencies.
    app.jinja_loader=ChoiceLoader([DictLoader({'base.html':'''<!doctype html><title>{% block title %}{% endblock %}</title>
        {% for category,message in get_flashed_messages(with_categories=true) %}<p>{{ message }}</p>{% endfor %}
        {% block content %}{% endblock %}'''}),app.jinja_loader])
    app.jinja_env.globals['csrf_token']=lambda:'test-token'
    monkeypatch.setattr(routes,'get_conn',connect)
    monkeypatch.setattr(routes,'get_current_institute_id',lambda:7)
    client=app.test_client()
    login(client,10)
    return app,client


def login(client,staff_id,tenant=7,role='staff'):
    with client.session_transaction() as state:
        state.clear();state.update(user_id=staff_id,institute_id=tenant,role=role)


def test_staff_downloads_only_own_published_salary(connect,web):
    app,client=web
    conn=connect()
    with hr.transaction(conn):
        own=hr.create_slip(conn,7,1,slip_data())
        foreign=hr.create_slip(conn,16,20,slip_data(20))
        other=hr.create_slip(conn,7,1,slip_data(11))
        hr.publish_slip(conn,7,1,other,'2026-11-30','BANK-OTHER')
    assert client.get(f'/hr/salary/{own}.pdf').status_code==404
    assert client.get(f'/hr/salary/{other}.pdf').status_code==404
    assert client.get(f'/hr/salary/{foreign}.pdf').status_code==404
    with hr.transaction(conn): hr.publish_slip(conn,7,1,own,'2026-11-30','BANK-OWN')
    response=client.get(f'/hr/salary/{own}.pdf')
    assert response.status_code==200 and response.data.startswith(b'%PDF')
    assert 'attachment' in response.headers['Content-Disposition']
    assert 'no-store' in response.headers['Cache-Control']
    from pypdf import PdfReader
    rendered=' '.join(page.extract_text() for page in PdfReader(BytesIO(response.data)).pages)
    assert 'Anita Trainer' in rendered and '28,000.00' in rendered and 'BANK-OWN' in rendered
    assert 'Rahul' not in rendered and 'Foreign' not in rendered


def test_hr_permissions_and_fresh_account_tenant_checks(connect,web):
    app,client=web
    conn=connect()
    with hr.transaction(conn): identifier=hr.create_slip(conn,7,1,slip_data())
    # A forged admin session does not grant HR or payroll permission.
    login(client,10,role='admin')
    assert client.get('/hr/manage').status_code==403
    assert client.post('/hr/manage/jobs').status_code==403
    conn.execute("INSERT INTO hr_permissions VALUES (7,12,'hr_manage',1)");conn.commit()
    login(client,12)
    assert client.get('/hr/manage').status_code==200
    assert client.get(f'/hr/salary/{identifier}.pdf').status_code==404
    assert client.post('/hr/manage/permission',data={'user_id':12,'permission':'payroll_manage','grant':1}).status_code==403
    login(client,20,16,'admin')
    assert client.get('/hr/').status_code==403
    login(client,10)
    conn.execute('UPDATE users SET is_active=0 WHERE id=10');conn.commit()
    assert client.get('/hr/').status_code==403


def test_portal_templates_and_leave_form_submission(web):
    app,client=web
    assert client.get('/hr/').status_code==200
    response=client.post('/hr/leave',data=leave_data(),follow_redirects=True)
    assert response.status_code==200 and b'Pending' in response.data
    login(client,1,role='admin')
    response=client.get('/hr/manage')
    assert response.status_code==200 and b'Prepare salary slip' in response.data


def test_csrf_is_enforced_on_hr_mutations(web):
    from flask_wtf.csrf import CSRFProtect
    app,client=web
    CSRFProtect(app)
    assert client.post('/hr/leave',data=leave_data()).status_code==400


def test_feature_flag_and_missing_schema_fail_closed(web,monkeypatch):
    from modules.hr import routes
    app,client=web
    app.config['HR_ENABLED']=False
    assert client.get('/hr/').status_code==404
    app.config['HR_ENABLED']=True
    monkeypatch.setattr(routes,'ready',lambda conn:False)
    assert client.get('/hr/').status_code==503


def test_salary_prepare_publish_void_and_replace_through_forms(connect,web):
    app,client=web
    login(client,1,role='admin')
    response=client.post('/hr/manage/salary',data={'user_id':10,'salary_month':'2026-11',
        'paid_days':30,'lop_days':0,'earning_name':['Basic','HRA'],'earning_amount':['25000','5000'],
        'deduction_name':['PF'],'deduction_amount':['1800'],'return_to':'manage'})
    assert response.status_code==303
    conn=connect()
    slip=conn.execute('SELECT * FROM hr_payroll_slips').fetchone()
    assert slip['net_paise']==2820000 and slip['status']=='draft'
    response=client.post('/hr/manage/publish',data={'slip_id':slip['id'],'payment_date':'2026-11-30','payment_reference':'BANK-1'})
    assert response.status_code==303
    login(client,10)
    assert client.get('/hr/salary/'+slip['id']+'.pdf').status_code==200
    login(client,1,role='admin')
    response=client.post('/hr/manage/void',data={'slip_id':slip['id'],'reason':'Payroll correction'})
    assert response.status_code==303
    login(client,10)
    assert client.get('/hr/salary/'+slip['id']+'.pdf').status_code==404


def test_archived_forms_remain_private_and_immutable(connect,web):
    app,client=web
    login(client,1,role='admin')
    assert client.post('/hr/manage/register',data={'user_id':10,'kind':'H','year':2026}).status_code==303
    assert client.post('/hr/manage/document',data={'user_id':10}).status_code==303
    conn=connect()
    archived=conn.execute("SELECT * FROM hr_documents WHERE document_type='H'").fetchone()
    appointment=conn.execute("SELECT * FROM hr_documents WHERE document_type='Q'").fetchone()
    conn.execute("UPDATE users SET full_name='Changed after issue' WHERE id=10");conn.commit()
    login(client,11)
    assert client.get('/hr/documents/'+archived['id']+'.pdf').status_code==404
    assert client.post('/hr/documents/'+appointment['id']+'/acknowledge').status_code==404
    login(client,10)
    response=client.get('/hr/documents/'+archived['id']+'.pdf')
    assert response.status_code==200
    from pypdf import PdfReader
    content=' '.join(page.extract_text() for page in PdfReader(BytesIO(response.data)).pages)
    assert 'Anita Trainer' in content and 'Changed after issue' not in content
    assert client.post('/hr/documents/'+appointment['id']+'/acknowledge').status_code==303
    assert conn.execute('SELECT acknowledged_at FROM hr_documents WHERE id=?',(appointment['id'],)).fetchone()[0]


def test_concurrent_requests_cannot_overspend_one_monthly_day(connect):
    barrier=threading.Barrier(2)
    results=[]
    def submit(start):
        conn=connect()
        barrier.wait()
        try:
            with hr.transaction(conn): hr.request_leave(conn,7,10,leave_data('ML',start))
            results.append('ok')
        except ValueError: results.append('insufficient')
        finally: conn.close()
    workers=[threading.Thread(target=submit,args=(value,)) for value in ('2026-12-02','2026-12-04')]
    for thread in workers: thread.start()
    for thread in workers: thread.join(timeout=15)
    assert sorted(results)==['insufficient','ok']


def test_pdf_forms_escape_text_and_repeat_headers(connect):
    from services.hr_pdf import appointment_pdf,leave_register_pdf,register_snapshot
    from pypdf import PdfReader
    conn=connect()
    snap=hr.snapshot(conn,7,10,date(2026,1,1))
    snap['nature_of_work']='Teaching <Python> & SQL'
    payload=appointment_pdf({'snapshot_json':json.dumps(snap),'created_at':hr.stamp(),'acknowledged_at':None})
    text=' '.join(p.extract_text() for p in PdfReader(BytesIO(payload)).pages)
    assert 'Teaching <Python> & SQL' in text and 'Permanent address' in text and 'VDA' in text
    for kind in ('F','H'):
        payload=leave_register_pdf(kind,register_snapshot(conn,7,10,2026))
        text=' '.join(p.extract_text() for p in PdfReader(BytesIO(payload)).pages)
        assert 'FORM '+kind in text and 'Anita Trainer' in text and 'Sick / accident' in text


def test_register_handles_long_notes_across_pages(connect):
    from services.hr_pdf import leave_register_pdf,register_snapshot
    from pypdf import PdfReader
    conn=connect()
    snap=register_snapshot(conn,7,10,2026)
    snap['requests']=[{'leave_type':'EL','status':'approved','from_date':'2026-11-02','to_date':'2026-11-02',
        'payment_date':'2026-11-03','amount_paise':100000,'calculation_notes':'Detailed approved wage basis. '*130,
        'balance_before':10,'balance_after':8,'units':2}]
    pdf=PdfReader(BytesIO(leave_register_pdf('F',snap)))
    assert len(pdf.pages)>1
    content=' '.join(page.extract_text() for page in pdf.pages)
    assert 'Employer signature' in content
    assert re.sub(r'\s+',' ',content).count('Detailed approved wage basis.')==130

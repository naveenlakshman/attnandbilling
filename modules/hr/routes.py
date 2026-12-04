"""HR portal: fresh identity checks, exact tenant scope and private downloads."""
from datetime import timedelta
from functools import wraps
from io import BytesIO
import json
import sqlite3
from pymysql.err import IntegrityError as MySQLIntegrityError

from flask import Blueprint, abort, current_app, flash, g, redirect, render_template, request, send_file, session, url_for
from db import get_conn
from services import hr
from services.hr_schema import ready
from services.tenant_context import get_current_institute_id

hr_bp = Blueprint('hr', __name__, url_prefix='/hr')


@hr_bp.before_request
def authorize():
    if not current_app.config.get('HR_ENABLED', False):
        abort(404)
    if not session.get('user_id'):
        abort(401)
    tenant = get_current_institute_id()
    if not tenant or session.get('institute_id') != tenant:
        abort(403)
    g.hr_tenant, g.hr_actor = tenant, int(session['user_id'])
    g.hr_conn = get_conn()
    try:
        g.hr_account = hr.user(g.hr_conn, tenant, g.hr_actor)
    except ValueError:
        abort(403)
    if not ready(g.hr_conn):
        return render_template('hr/unavailable.html'), 503
    g.hr_permissions = {p:hr.permitted(g.hr_conn, tenant, g.hr_actor, p) for p in hr.PERMISSIONS}
    # End authorization's read transaction before acquiring a mutation lock.
    g.hr_conn.commit()


@hr_bp.teardown_request
def close_connection(error):
    conn = getattr(g, 'hr_conn', None)
    if conn:
        conn.rollback()
        conn.close()


@hr_bp.after_request
def private_response(response):
    response.headers['Cache-Control'] = 'private, no-store, max-age=0'
    response.headers['Pragma'] = 'no-cache'
    response.headers['X-Content-Type-Options'] = 'nosniff'
    return response


def require(permission):
    if not g.hr_permissions.get(permission):
        abort(403)


def mutation(function):
    @wraps(function)
    def wrapped(*args, **kwargs):
        saved = False
        try:
            with hr.transaction(g.hr_conn):
                function(*args, **kwargs)
            flash('Saved successfully.', 'success')
            saved = True
        except (ValueError, KeyError, TypeError) as exc:
            flash(str(exc) if isinstance(exc, ValueError) else 'Please complete all required fields.', 'danger')
        except (sqlite3.IntegrityError, MySQLIntegrityError):
            flash('This record already exists or conflicts with another record. Review the existing entry.', 'danger')
        # Database failures propagate and roll back; never expose SQL/credentials.
        destination = 'hr.manage' if request.form.get('return_to') == 'manage' else 'hr.index'
        if saved and destination == 'hr.manage' and request.endpoint == 'hr.action' and kwargs.get('action') == 'establishment':
            return redirect(url_for(destination, establishment_branch_id=request.form['branch_id'],
                                    _anchor='establishment-details'), code=303)
        return redirect(url_for(destination), code=303)
    return wrapped


def choices():
    staff = g.hr_conn.execute('''SELECT u.id,u.full_name,e.employee_number FROM hr_employees e
        JOIN users u ON u.institute_id=e.institute_id AND u.id=e.user_id
        WHERE e.institute_id=? ORDER BY u.full_name''', (g.hr_tenant,)).fetchall()
    return [dict(r) for r in staff]


@hr_bp.get('/')
def index():
    conn, tenant, actor = g.hr_conn, g.hr_tenant, g.hr_actor
    profile = conn.execute('SELECT * FROM hr_employees WHERE institute_id=? AND user_id=?', (tenant, actor)).fetchone()
    balances = []
    if profile:
        for kind in hr.LEAVE_TYPES:
            try:
                period = hr.leave_period(dict(profile), kind, hr.today())
                posted, held = hr.balance(conn, tenant, actor, kind, period), hr.reserved(conn, tenant, actor, kind, period)
                balances.append({'kind':kind, 'period':period, 'balance':posted/2, 'reserved':held/2, 'available':(posted-held)/2})
            except ValueError:
                pass
    leaves = conn.execute('''SELECT r.*,COALESCE((SELECT SUM(d.units) FROM hr_leave_days d
        WHERE d.institute_id=r.institute_id AND d.request_id=r.id),0) AS units
        FROM hr_leave_requests r WHERE r.institute_id=? AND r.user_id=? ORDER BY r.created_at DESC LIMIT 100''', (tenant, actor)).fetchall()
    slips = conn.execute('''SELECT id,salary_month,net_paise,payment_date FROM hr_payroll_slips
        WHERE institute_id=? AND user_id=? AND status='published' ORDER BY salary_month DESC''', (tenant, actor)).fetchall()
    documents = conn.execute('''SELECT id,document_type,created_at,acknowledged_at FROM hr_documents
        WHERE institute_id=? AND user_id=? AND document_type IN ('Q','H') ORDER BY created_at DESC''', (tenant, actor)).fetchall()
    notifications = conn.execute('''SELECT * FROM hr_notifications WHERE institute_id=? AND user_id=?
        ORDER BY created_at DESC LIMIT 25''', (tenant, actor)).fetchall()
    attendance = conn.execute('''SELECT attendance_date,status,worked_minutes FROM hr_attendance_days
        WHERE institute_id=? AND user_id=? ORDER BY attendance_date DESC LIMIT 31''', (tenant, actor)).fetchall()
    coverage = conn.execute('''SELECT c.class_date,c.start_time,c.end_time,b.batch_name FROM hr_class_coverage c
        JOIN batches b ON b.id=c.batch_id JOIN branches br ON br.id=b.branch_id AND br.institute_id=c.institute_id
        WHERE c.institute_id=? AND c.substitute_id=? AND c.class_date>=? ORDER BY c.class_date,c.start_time''',
        (tenant, actor, str(hr.today()))).fetchall()
    return render_template('hr/index.html', profile=profile, balances=balances, leaves=leaves, slips=slips,
                           documents=documents, notifications=notifications, attendance=attendance, coverage=coverage,
                           permissions=g.hr_permissions, today=str(hr.today()))


@hr_bp.get('/manage')
def manage():
    if not any(g.hr_permissions.values()):
        abort(403)
    conn, tenant = g.hr_conn, g.hr_tenant
    staff, accounts, branches, policies, leaves, slips, batches, docs = choices(), [], [], [], [], [], [], []
    establishments, establishment_branches = [], []
    selected_establishment, selected_establishment_branch = {}, None
    if g.hr_permissions['hr_manage']:
        accounts = conn.execute('SELECT id,full_name FROM users WHERE institute_id=? AND is_active=1 ORDER BY full_name', (tenant,)).fetchall()
        branches = conn.execute('SELECT id,branch_name FROM branches WHERE institute_id=? AND is_active=1 ORDER BY branch_name', (tenant,)).fetchall()
        establishment_branches = conn.execute('SELECT id,branch_name FROM branches WHERE institute_id=? ORDER BY branch_name', (tenant,)).fetchall()
        establishments = [dict(r) for r in conn.execute('''SELECT e.*,b.branch_name FROM hr_establishments e
            JOIN branches b ON b.id=e.branch_id AND b.institute_id=e.institute_id
            WHERE e.institute_id=? ORDER BY b.branch_name''', (tenant,)).fetchall()]
        selected_id = request.args.get('establishment_branch_id')
        if selected_id is not None:
            try:
                selected_id = int(selected_id)
            except ValueError:
                abort(400)
            selected_establishment_branch = next((b for b in establishment_branches if b['id']==selected_id), None)
            if selected_establishment_branch is None:
                abort(404)
        elif len(establishments)==1:
            selected_id = establishments[0]['branch_id']
            selected_establishment_branch = next((b for b in establishment_branches if b['id']==selected_id), None)
        selected_establishment = next((e for e in establishments if e['branch_id']==selected_id), {})
        policies = conn.execute('SELECT * FROM hr_policies WHERE institute_id=? ORDER BY effective_from DESC', (tenant,)).fetchall()
        docs = conn.execute('''SELECT d.id,d.user_id,d.document_type,d.created_at,d.delivered_at,d.acknowledged_at,u.full_name
            FROM hr_documents d JOIN users u ON u.institute_id=d.institute_id AND u.id=d.user_id
            WHERE d.institute_id=? ORDER BY d.created_at DESC LIMIT 100''', (tenant,)).fetchall()
    if g.hr_permissions['hr_approve']:
        leaves = conn.execute('''SELECT r.*,u.full_name,(SELECT SUM(d.units) FROM hr_leave_days d
            WHERE d.institute_id=r.institute_id AND d.request_id=r.id) AS units FROM hr_leave_requests r
            JOIN users u ON u.institute_id=r.institute_id AND u.id=r.user_id WHERE r.institute_id=?
            AND r.status IN ('pending','approved') ORDER BY r.created_at DESC LIMIT 100''', (tenant,)).fetchall()
        batches = conn.execute('''SELECT b.id,b.batch_name,b.trainer_id FROM batches b
            JOIN branches br ON br.id=b.branch_id WHERE br.institute_id=? AND b.status='active' ORDER BY b.batch_name''', (tenant,)).fetchall()
    if g.hr_permissions['payroll_manage']:
        slips = conn.execute('''SELECT s.id,s.salary_month,s.user_id,s.net_paise,s.status,u.full_name
            FROM hr_payroll_slips s JOIN users u ON u.institute_id=s.institute_id AND u.id=s.user_id
            WHERE s.institute_id=? ORDER BY s.salary_month DESC,u.full_name LIMIT 100''', (tenant,)).fetchall()
    coverage = []
    if g.hr_permissions['hr_approve']:
        coverage = conn.execute('''SELECT c.*,b.batch_name,u.full_name FROM hr_class_coverage c
            JOIN batches b ON b.id=c.batch_id JOIN branches br ON br.id=b.branch_id AND br.institute_id=c.institute_id
            JOIN users u ON u.id=c.substitute_id AND u.institute_id=c.institute_id
            WHERE c.institute_id=? AND c.class_date>=? ORDER BY c.class_date,c.start_time''', (tenant, str(hr.today()))).fetchall()
    overdue = []
    if g.hr_permissions['hr_manage']:
        overdue = conn.execute('''SELECT u.full_name,e.joined_on FROM hr_employees e
            JOIN users u ON u.id=e.user_id AND u.institute_id=e.institute_id
            WHERE e.institute_id=? AND e.joined_on<=? AND NOT EXISTS
            (SELECT d.id FROM hr_documents d WHERE d.institute_id=e.institute_id AND d.user_id=e.user_id
             AND d.document_type='Q' AND (d.delivered_at IS NOT NULL OR d.acknowledged_at IS NOT NULL))''',
            (tenant, str(hr.today()-timedelta(days=30)))).fetchall()
    return render_template('hr/manage.html', staff=staff, accounts=accounts, branches=branches, policies=policies,
        leaves=leaves, slips=slips, batches=batches, documents=docs, permissions=g.hr_permissions, today=str(hr.today()),
        default_month=hr.today().strftime('%Y-%m'), coverage=coverage, overdue=overdue,
        establishments=establishments, establishment_branches=establishment_branches,
        selected_establishment=selected_establishment, selected_establishment_branch=selected_establishment_branch)


@hr_bp.post('/leave')
@mutation
def leave_new():
    hr.request_leave(g.hr_conn, g.hr_tenant, g.hr_actor, request.form)


@hr_bp.post('/leave/<identifier>/review')
@mutation
def leave_review(identifier):
    require('hr_approve')
    hr.review_leave(g.hr_conn, g.hr_tenant, g.hr_actor, identifier, request.form['decision'],
                    request.form['reason'], request.form.get('protected') == '1')


@hr_bp.post('/leave/<identifier>/cancel')
@mutation
def leave_cancel(identifier):
    row = g.hr_conn.execute('SELECT user_id FROM hr_leave_requests WHERE institute_id=? AND id=?', (g.hr_tenant, identifier)).fetchone()
    if not row or row['user_id'] != g.hr_actor:
        abort(404)
    hr.review_leave(g.hr_conn, g.hr_tenant, g.hr_actor, identifier, 'cancelled', 'Cancelled by employee')


@hr_bp.post('/clock')
@mutation
def clock():
    hr.punch(g.hr_conn, g.hr_tenant, g.hr_actor, request.form['action'])


@hr_bp.post('/manage/<action>')
@mutation
def action(action):
    conn, tenant, actor, data = g.hr_conn, g.hr_tenant, g.hr_actor, request.form
    if action in ('policy', 'establishment', 'employee', 'terms', 'attendance', 'calendar', 'opening', 'exit', 'document', 'register', 'document-delivered', 'jobs'):
        require('hr_manage')
    elif action in ('salary', 'publish', 'void', 'leave-payment'):
        require('payroll_manage')
    elif action in ('coverage', 'coverage-remove'):
        require('hr_approve')
    elif action == 'permission':
        if g.hr_account['role'] != 'admin':
            abort(403)
    else:
        abort(404)
    if action == 'policy':
        hr.save_policy(conn, tenant, actor, data)
    elif action == 'establishment':
        hr.save_establishment(conn, tenant, actor, data)
    elif action == 'employee':
        payload = {**dict(data), 'working_days':','.join(data.getlist('weekdays'))}
        hr.add_employee(conn, tenant, actor, payload)
        hr.sync_entitlements(conn, tenant, int(data['user_id']))
    elif action == 'terms':
        payload = {**dict(data), 'working_days':','.join(data.getlist('weekdays'))}
        hr.add_terms(conn, tenant, actor, payload)
    elif action == 'attendance':
        hr.record_attendance(conn, tenant, actor, data)
    elif action == 'jobs':
        hr.run_jobs(conn, tenant)
    elif action == 'coverage':
        hr.add_coverage(conn, tenant, actor, data)
    elif action == 'coverage-remove':
        record = conn.execute('SELECT * FROM hr_class_coverage WHERE institute_id=? AND id=?', (tenant, data['coverage_id'])).fetchone()
        if not record:
            raise ValueError('Coverage assignment not found.')
        for staff_id in sorted({record['trainer_id'], record['substitute_id']}):
            hr.employee(conn, tenant, staff_id, lock=True)
        if hr.day(record['class_date']) < hr.today():
            raise ValueError('Past coverage assignments are retained for audit.')
        conn.execute('DELETE FROM hr_class_coverage WHERE institute_id=? AND id=?', (tenant, record['id']))
        hr.audit(conn, tenant, actor, 'coverage', record['id'], 'removed', {'reason':hr.text(data['reason'], 'Reason', 2000), 'assignment':dict(record)})
    elif action == 'salary':
        payload = dict(data)
        payload['earnings'] = [{'name':n, 'amount':v} for n,v in zip(data.getlist('earning_name'), data.getlist('earning_amount')) if n.strip()]
        payload['deductions'] = [{'name':n, 'amount':v} for n,v in zip(data.getlist('deduction_name'), data.getlist('deduction_amount')) if n.strip()]
        hr.create_slip(conn, tenant, actor, payload)
    elif action == 'publish':
        hr.publish_slip(conn, tenant, actor, data['slip_id'], data['payment_date'], data['payment_reference'])
    elif action == 'void':
        slip = conn.execute('SELECT * FROM hr_payroll_slips WHERE institute_id=? AND id=?', (tenant, data['slip_id'])).fetchone()
        if not slip:
            raise ValueError('Salary slip not found.')
        hr.employee(conn, tenant, slip['user_id'], lock=True)
        conn.execute("UPDATE hr_payroll_slips SET status='void' WHERE institute_id=? AND id=?", (tenant, slip['id']))
        hr.audit(conn, tenant, actor, 'salary_slip', slip['id'], 'voided', {'reason':hr.text(data['reason'], 'Reason', 2000)})
        hr.notify(conn, tenant, slip['user_id'], f'Salary slip for {slip["salary_month"]} was withdrawn. Contact payroll.')
    elif action == 'calendar':
        branch, on = int(data['branch_id']), hr.day(data['calendar_date'])
        if on <= hr.today():
            raise ValueError('Calendar changes must take effect on a future date.')
        if not conn.execute('SELECT id FROM branches WHERE institute_id=? AND id=?', (tenant, branch)).fetchone():
            raise ValueError('Branch not found.')
        if conn.execute('''SELECT d.request_id FROM hr_leave_days d JOIN hr_employment_terms t
            ON t.institute_id=d.institute_id AND t.user_id=d.user_id
            WHERE d.institute_id=? AND d.leave_date=? AND t.branch_id=? LIMIT 1''', (tenant, str(on), branch)).fetchone():
            raise ValueError('Leave is already booked on this date; reconcile it before changing the calendar.')
        conn.execute('DELETE FROM hr_calendar_exceptions WHERE institute_id=? AND branch_id=? AND calendar_date=?', (tenant, branch, str(on)))
        conn.execute('''INSERT INTO hr_calendar_exceptions (institute_id,id,branch_id,calendar_date,is_working,title)
            VALUES (?,?,?,?,?,?)''', (tenant, hr.uid(), branch, str(on), int(data['is_working']) == 1, hr.text(data['title'], 'Title')))
        hr.audit(conn, tenant, actor, 'calendar', f'{branch}:{on}', 'saved', dict(data))
    elif action == 'opening':
        staff_id, on, kind = int(data['user_id']), hr.day(data['effective_date']), data['leave_type']
        profile = hr.employee(conn, tenant, staff_id, lock=True)
        if on != hr.today():
            raise ValueError('Opening adjustments must be effective today.')
        period = hr.leave_period(profile, kind, on)
        units = hr.half_units(data['days']) * (-1 if data.get('direction') == 'debit' else 1)
        if hr.balance(conn, tenant, staff_id, kind, period)+units < hr.reserved(conn, tenant, staff_id, kind, period):
            raise ValueError('Adjustment would invalidate reserved leave.')
        if kind == 'ML':
            raise ValueError('Monthly menstrual entitlement is managed automatically.')
        reason = hr.text(data['reason'], 'Reconciliation reason', 2000)
        hr.ledger(conn, tenant, staff_id, kind, period, units, 'manual', on, actor, reason)
        hr.audit(conn, tenant, actor, 'balance', staff_id, 'adjusted', dict(data))
    elif action == 'exit':
        staff_id, left = int(data['user_id']), hr.day(data['left_on'])
        profile = hr.employee(conn, tenant, staff_id, lock=True)
        if left < hr.day(profile['joined_on']):
            raise ValueError('Leaving date cannot precede joining.')
        if conn.execute('''SELECT id FROM hr_leave_requests WHERE institute_id=? AND user_id=?
            AND to_date>? AND status IN ('pending','approved')''', (tenant, staff_id, str(left))).fetchone():
            raise ValueError('Reconcile leave after the proposed leaving date first.')
        if conn.execute('SELECT attendance_date FROM hr_attendance_days WHERE institute_id=? AND user_id=? AND attendance_date>?', (tenant, staff_id, str(left))).fetchone():
            raise ValueError('Attendance exists after this leaving date.')
        if conn.execute('''SELECT id FROM hr_class_coverage WHERE institute_id=? AND (trainer_id=? OR substitute_id=?)
            AND class_date>? LIMIT 1''', (tenant, staff_id, staff_id, str(left))).fetchone():
            raise ValueError('Reassign class coverage after the proposed leaving date first.')
        if profile['left_on']:
            raise ValueError('An exit date is already recorded; retain it for audit.')
        conn.execute('UPDATE hr_employees SET left_on=? WHERE institute_id=? AND user_id=?', (str(left), tenant, staff_id))
        hr.audit(conn, tenant, actor, 'employee', staff_id, 'exit', {'left_on':str(left), 'reason':hr.text(data['reason'], 'Reason', 2000)})
    elif action == 'document':
        staff_id = int(data['user_id'])
        hr.employee(conn, tenant, staff_id, lock=True)
        identifier = hr.uid()
        snap = hr.snapshot(conn, tenant, staff_id, hr.day(hr.employee(conn, tenant, staff_id)['joined_on']))
        conn.execute('''INSERT INTO hr_documents (institute_id,id,user_id,document_type,snapshot_json,created_by,created_at)
            VALUES (?,?,?,'Q',?,?,?)''', (tenant, identifier, staff_id, json.dumps(snap), actor, hr.stamp()))
        hr.audit(conn, tenant, actor, 'document', identifier, 'issued')
        hr.notify(conn, tenant, staff_id, 'Your Form Q appointment order is available to download and acknowledge.')
    elif action == 'register':
        from services.hr_pdf import register_snapshot
        staff_id, year, kind = int(data['user_id']), int(data['year']), data['kind']
        if kind not in ('F', 'H') or not 2000 <= year <= hr.today().year:
            raise ValueError('Choose Form F or H and a valid register year.')
        hr.employee(conn, tenant, staff_id, lock=True)
        snap = register_snapshot(conn, tenant, staff_id, year)
        identifier = hr.uid()
        conn.execute('''INSERT INTO hr_documents (institute_id,id,user_id,document_type,snapshot_json,created_by,created_at)
            VALUES (?,?,?,?,?,?,?)''', (tenant, identifier, staff_id, kind, json.dumps(snap), actor, hr.stamp()))
        hr.audit(conn, tenant, actor, 'document', identifier, 'register_snapshot', {'year':year, 'kind':kind})
    elif action == 'document-delivered':
        identifier = data['document_id']
        if not conn.execute('SELECT id FROM hr_documents WHERE institute_id=? AND id=?', (tenant, identifier)).fetchone():
            raise ValueError('Document not found.')
        conn.execute('UPDATE hr_documents SET delivered_at=? WHERE institute_id=? AND id=? AND delivered_at IS NULL', (hr.stamp(), tenant, identifier))
        hr.audit(conn, tenant, actor, 'document', identifier, 'delivery_recorded', {'method':hr.text(data['reason'], 'Delivery method', 2000)})
    elif action == 'leave-payment':
        req = conn.execute("SELECT * FROM hr_leave_requests WHERE institute_id=? AND id=? AND status='approved'", (tenant, data['request_id'])).fetchone()
        if not req:
            raise ValueError('Approved leave not found.')
        hr.employee(conn, tenant, req['user_id'], lock=True)
        paid = hr.day(data['payment_date'])
        if paid > hr.today():
            raise ValueError('Payment date cannot be in the future.')
        conn.execute('''INSERT INTO hr_leave_payments (institute_id,request_id,amount_paise,payment_date,calculation_notes,recorded_by)
            VALUES (?,?,?,?,?,?)''', (tenant, req['id'], hr.money(data['amount']), str(paid), hr.text(data['reason'], 'Wage calculation basis', 4000), actor))
        hr.audit(conn, tenant, actor, 'leave_payment', req['id'], 'recorded')
    elif action == 'permission':
        staff_id, permission = int(data['user_id']), data['permission']
        hr.user(conn, tenant, staff_id)
        if permission not in hr.PERMISSIONS:
            raise ValueError('Invalid permission.')
        conn.execute('DELETE FROM hr_permissions WHERE institute_id=? AND user_id=? AND permission=?', (tenant, staff_id, permission))
        if data.get('grant') == '1':
            conn.execute('INSERT INTO hr_permissions (institute_id,user_id,permission,granted_by) VALUES (?,?,?,?)', (tenant, staff_id, permission, actor))
        hr.audit(conn, tenant, actor, 'permission', staff_id, 'updated', dict(data))


def pdf_response(payload, name):
    return send_file(BytesIO(payload), mimetype='application/pdf', as_attachment=True, download_name=name, max_age=0)


@hr_bp.get('/salary/<identifier>.pdf')
def salary_pdf(identifier):
    row = g.hr_conn.execute('SELECT * FROM hr_payroll_slips WHERE institute_id=? AND id=?', (g.hr_tenant, identifier)).fetchone()
    if not row or not (g.hr_permissions['payroll_manage'] or (row['user_id']==g.hr_actor and row['status']=='published')):
        abort(404)
    from services.hr_pdf import salary_pdf as render
    return pdf_response(render(dict(row)), f'salary-slip-{row["salary_month"]}.pdf')


@hr_bp.get('/documents/<identifier>.pdf')
def document_pdf(identifier):
    row = g.hr_conn.execute('SELECT * FROM hr_documents WHERE institute_id=? AND id=?', (g.hr_tenant, identifier)).fetchone()
    if not row or not (g.hr_permissions['hr_manage'] or (row['user_id']==g.hr_actor and row['document_type'] in ('Q','H'))):
        abort(404)
    from services.hr_pdf import appointment_pdf, leave_register_pdf
    if row['document_type'] == 'Q':
        return pdf_response(appointment_pdf(dict(row)), 'appointment-order.pdf')
    return pdf_response(leave_register_pdf(row['document_type'], json.loads(row['snapshot_json'])), 'leave-register.pdf')


@hr_bp.post('/documents/<identifier>/acknowledge')
@mutation
def acknowledge(identifier):
    row = g.hr_conn.execute('SELECT * FROM hr_documents WHERE institute_id=? AND id=? AND user_id=?', (g.hr_tenant, identifier, g.hr_actor)).fetchone()
    if not row:
        abort(404)
    g.hr_conn.execute('UPDATE hr_documents SET acknowledged_at=?,delivered_at=COALESCE(delivered_at,?) WHERE institute_id=? AND id=? AND acknowledged_at IS NULL',
                      (hr.stamp(), hr.stamp(), g.hr_tenant, identifier))
    hr.audit(g.hr_conn, g.hr_tenant, g.hr_actor, 'document', identifier, 'acknowledged')


@hr_bp.get('/register/<kind>/<int:staff_id>/<int:year>.pdf')
def register_pdf(kind, staff_id, year):
    if kind not in ('F', 'H') or not 2000 <= year <= hr.today().year:
        abort(404)
    if not g.hr_permissions['hr_manage'] and not (kind=='H' and staff_id==g.hr_actor):
        abort(403)
    try:
        from services.hr_pdf import leave_register_pdf, register_snapshot
        snap = register_snapshot(g.hr_conn, g.hr_tenant, staff_id, year)
    except ValueError:
        abort(404)
    return pdf_response(leave_register_pdf(kind, snap), f'form-{kind}-{year}.pdf')

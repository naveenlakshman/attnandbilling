"""Tenant-scoped HR domain. Call mutations inside transaction(); no startup DDL.

Leave is stored in integer half-day units, money in integer paise. Ledger entries
are append-only. A pending request reserves its days; approval posts the debit.
"""
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import calendar
import json
import sqlite3
from uuid import uuid4

IST = timezone(timedelta(hours=5, minutes=30))
LEAVE_TYPES = ('EL', 'SLCL', 'ML')
PERMISSIONS = ('hr_manage', 'hr_approve', 'payroll_manage')


def today():
    return datetime.now(IST).date()


def stamp():
    return datetime.now(timezone.utc).isoformat(timespec='seconds')


def uid():
    return uuid4().hex


def day(value):
    try:
        return date.fromisoformat(str(value))
    except (ValueError, TypeError):
        raise ValueError('Enter a valid date.') from None


def text(value, label, limit=200):
    result = str(value or '').strip()
    if not result or len(result) > limit:
        raise ValueError(f'{label} is required (maximum {limit} characters).')
    return result


def money(value):
    try:
        amount = Decimal(str(value))
        if not amount.is_finite() or amount < 0 or amount > Decimal('999999999.99'):
            raise ValueError()
        return int((amount * 100).quantize(Decimal('1'), rounding=ROUND_HALF_UP))
    except (ValueError, InvalidOperation):
        raise ValueError('Enter a valid non-negative money amount.') from None


def half_units(value):
    try:
        number = Decimal(str(value)) * 2
        if not number.is_finite() or number < 0 or number != number.to_integral_value():
            raise ValueError()
        return int(number)
    except (ValueError, InvalidOperation):
        raise ValueError('Days must be in increments of 0.5.') from None


@contextmanager
def transaction(conn):
    # SQLite serializes writers; MySQL serializes per employee with FOR UPDATE.
    if isinstance(conn, sqlite3.Connection):
        conn.execute('BEGIN IMMEDIATE')
    else:
        conn.execute('SET TRANSACTION ISOLATION LEVEL READ COMMITTED')
    try:
        yield
        conn.commit()
    except Exception:
        conn.rollback()
        raise


def audit(conn, tenant, actor, entity, identifier, action, details=None):
    conn.execute('''INSERT INTO hr_audit_events
        (institute_id,id,actor_id,entity_type,entity_id,action,details_json,created_at)
        VALUES (?,?,?,?,?,?,?,?)''',
        (tenant, uid(), actor, entity, str(identifier), action, json.dumps(details or {}), stamp()))


def notify(conn, tenant, user, message):
    conn.execute('INSERT INTO hr_notifications (institute_id,id,user_id,message,created_at) VALUES (?,?,?,?,?)',
                 (tenant, uid(), user, message, stamp()))


def user(conn, tenant, user_id, active=True):
    row = conn.execute('SELECT * FROM users WHERE institute_id = ? AND id = ?' + (' AND is_active = 1' if active else ''),
                       (tenant, user_id)).fetchone()
    if not row:
        raise ValueError('Active staff account not found in this institute.')
    return dict(row)


def permitted(conn, tenant, user_id, permission):
    account = user(conn, tenant, user_id)
    return account['role'] == 'admin' or bool(conn.execute('''SELECT user_id FROM hr_permissions
        WHERE institute_id = ? AND user_id = ? AND permission = ?''', (tenant, user_id, permission)).fetchone())


def employee(conn, tenant, user_id, lock=False):
    query = 'SELECT * FROM hr_employees WHERE institute_id = ? AND user_id = ?'
    if lock and not isinstance(conn, sqlite3.Connection):
        query += ' FOR UPDATE'
    row = conn.execute(query, (tenant, user_id)).fetchone()
    if not row:
        raise ValueError('Employment profile not found.')
    return dict(row)


def locked_row(conn, sql, args):
    # A locking read is essential after waiting on an employee lock: MySQL's
    # default REPEATABLE READ can otherwise return an earlier request snapshot.
    if not isinstance(conn, sqlite3.Connection):
        sql += ' FOR UPDATE'
    return conn.execute(sql, args).fetchone()


def policy(conn, tenant, on):
    row = conn.execute('''SELECT * FROM hr_policies WHERE institute_id = ? AND effective_from <= ?
        ORDER BY effective_from DESC LIMIT 1''', (tenant, str(on))).fetchone()
    if not row:
        raise ValueError('Create an HR policy effective on this date first.')
    return dict(row)


def terms(conn, tenant, user_id, on):
    row = conn.execute('''SELECT t.*, b.branch_name, b.address AS branch_address FROM hr_employment_terms t
        JOIN branches b ON b.id = t.branch_id AND b.institute_id = t.institute_id
        WHERE t.institute_id = ? AND t.user_id = ? AND t.effective_from <= ?
        ORDER BY t.effective_from DESC LIMIT 1''', (tenant, user_id, str(on))).fetchone()
    if not row:
        raise ValueError('Employment terms are missing for this date.')
    return dict(row)


def employed(profile, on):
    return day(profile['joined_on']) <= on and (not profile['left_on'] or on <= day(profile['left_on']))


def save_policy(conn, tenant, actor, data):
    effective = day(data['effective_from'])
    if conn.execute('SELECT user_id FROM hr_employees WHERE institute_id = ? LIMIT 1', (tenant,)).fetchone() and effective <= today():
        raise ValueError('Once employees exist, new policy versions must take effect in the future.')
    slcl, carry = int(data.get('slcl_days', 12)), int(data.get('carry_days', 45))
    if not 12 <= slcl <= 365 or not 45 <= carry <= 365:
        raise ValueError('Policy cannot reduce the statutory 12-day SL/CL entitlement or 45-day carry limit.')
    identifier = uid()
    conn.execute('''INSERT INTO hr_policies (institute_id,id,effective_from,policy_name,slcl_days,
        carry_days,menstrual_enabled,terms,created_by,created_at) VALUES (?,?,?,?,?,?,?,?,?,?)''',
        (tenant, identifier, str(effective), text(data['policy_name'], 'Policy name'), slcl, carry,
         1, text(data['terms'], 'Policy terms', 10000), actor, stamp()))
    audit(conn, tenant, actor, 'policy', identifier, 'created')
    return identifier


def save_establishment(conn, tenant, actor, data):
    branch = int(data['branch_id'])
    if not conn.execute('SELECT id FROM branches WHERE institute_id = ? AND id = ?', (tenant, branch)).fetchone():
        raise ValueError('Branch not found.')
    values = (text(data['employer_name'], 'Employer'), text(data['address'], 'Address', 2000),
              text(data['employer_address'], 'Employer address', 2000),
              text(data['registration_number'], 'Registration number'), text(data['signatory'], 'Signatory'))
    existing = conn.execute('SELECT branch_id FROM hr_establishments WHERE institute_id = ? AND branch_id = ?', (tenant, branch)).fetchone()
    if existing:
        conn.execute('''UPDATE hr_establishments SET employer_name=?,address=?,employer_address=?,registration_number=?,signatory=?
            WHERE institute_id=? AND branch_id=?''', (*values, tenant, branch))
    else:
        conn.execute('''INSERT INTO hr_establishments (employer_name,address,employer_address,registration_number,signatory,institute_id,branch_id)
            VALUES (?,?,?,?,?,?,?)''', (*values, tenant, branch))
    audit(conn, tenant, actor, 'establishment', branch, 'saved', dict(data))


def add_employee(conn, tenant, actor, data):
    staff = user(conn, tenant, int(data['user_id']))
    joined, birth = day(data['joined_on']), day(data['birth_date'])
    if age(birth, joined) < 18:
        raise ValueError('This module supports adult staff only.')
    if data['gender'] not in ('female', 'male', 'other') or data['employment_type'] not in ('permanent', 'contract', 'outsourced'):
        raise ValueError('Invalid gender or employment category.')
    conn.execute('''INSERT INTO hr_employees (institute_id,user_id,employee_number,joined_on,birth_date,
        gender,employment_type,postal_address,permanent_address,parent_name,created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)''',
        (tenant, staff['id'], text(data['employee_number'], 'Employee number', 60), str(joined), str(birth),
         data['gender'], data['employment_type'], text(data['postal_address'], 'Postal address', 2000),
         text(data['permanent_address'], 'Permanent address', 2000), text(data['parent_name'], 'Parent/spouse name'), stamp()))
    add_terms(conn, tenant, actor, {**dict(data), 'effective_from': str(joined)})
    audit(conn, tenant, actor, 'employee', staff['id'], 'created')


def minutes(value):
    try:
        parsed = datetime.strptime(str(value), '%H:%M')
        return parsed.hour * 60 + parsed.minute
    except ValueError:
        raise ValueError('Enter a valid time in HH:MM format.') from None


def add_terms(conn, tenant, actor, data):
    staff_id, branch = int(data['user_id']), int(data['branch_id'])
    profile = employee(conn, tenant, staff_id, lock=True)
    effective = day(data['effective_from'])
    previous = conn.execute('SELECT id FROM hr_employment_terms WHERE institute_id=? AND user_id=? LIMIT 1', (tenant, staff_id)).fetchone()
    if previous and effective <= today():
        raise ValueError('New employment terms must take effect in the future; historical terms are immutable.')
    if previous:
        booked = conn.execute('''SELECT id FROM hr_leave_requests WHERE institute_id=? AND user_id=?
            AND to_date>=? AND status IN ('pending','approved') LIMIT 1''', (tenant, staff_id, str(effective))).fetchone()
        coverage = conn.execute('''SELECT id FROM hr_class_coverage WHERE institute_id=?
            AND (trainer_id=? OR substitute_id=?) AND class_date>=? LIMIT 1''', (tenant, staff_id, staff_id, str(effective))).fetchone()
        if booked or coverage:
            raise ValueError('Reconcile future leave and class coverage before changing employment terms.')
    if effective < day(profile['joined_on']):
        raise ValueError('Terms cannot precede joining.')
    if not conn.execute('SELECT id FROM branches WHERE institute_id=? AND id=? AND is_active=1', (tenant, branch)).fetchone():
        raise ValueError('Active branch not found.')
    try:
        weekdays = sorted({int(v) for v in data.get('working_days', '0,1,2,3,4,5').split(',')})
    except ValueError:
        raise ValueError('Choose the working weekdays.') from None
    if not weekdays or any(v < 0 or v > 6 for v in weekdays) or len(weekdays) > 6:
        raise ValueError('Choose 1 to 6 working weekdays (Monday=0).')
    start, end = minutes(data['shift_start']), minutes(data['shift_end'])
    rest = int(data.get('break_minutes', 60))
    worked = end - start - rest
    if not 0 < worked <= 540 or rest < 0 or end - start > 720 or worked * len(weekdays) > 2880:
        raise ValueError('Schedule exceeds 9 working hours/day, 48/week or 12 hours spread.')
    if end - start > 300 and rest < 60:
        raise ValueError('Schedules longer than five hours require at least a one-hour rest break.')
    current_policy = policy(conn, tenant, effective)
    identifier = uid()
    conn.execute('''INSERT INTO hr_employment_terms (institute_id,id,user_id,effective_from,branch_id,
        designation,wage_scale,monthly_basic_paise,vda_paise,allowances_paise,nature_of_work,
        working_days,shift_start,shift_end,break_minutes,
        policy_id,terms,created_by,created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
        (tenant, identifier, staff_id, str(effective), branch, text(data['designation'], 'Designation', 150),
         text(data['wage_scale'], 'Wage scale'), money(data['monthly_basic']), money(data.get('vda', 0)),
         money(data.get('allowances', 0)), text(data['nature_of_work'], 'Nature of work', 2000), ','.join(map(str, weekdays)),
         data['shift_start'], data['shift_end'], rest, current_policy['id'],
         text(data['terms'], 'Employment terms', 10000), actor, stamp()))
    audit(conn, tenant, actor, 'employment_terms', identifier, 'created')
    return identifier


def age(birth, on):
    return on.year - birth.year - ((on.month, on.day) < (birth.month, birth.day))


def anniversary(joined, year):
    return joined.replace(year=year, day=min(joined.day, calendar.monthrange(year, joined.month)[1]))


def leave_period(profile, kind, on):
    if kind == 'EL':
        return str(on.year)
    if kind == 'ML':
        if profile['gender'] != 'female' or not 18 <= age(day(profile['birth_date']), on) <= 52:
            raise ValueError('Monthly menstrual leave is available to eligible women aged 18 to 52.')
        return on.strftime('%Y-%m')
    if kind == 'SLCL':
        joined = day(profile['joined_on'])
        start = anniversary(joined, on.year)
        if start > on:
            start = anniversary(joined, on.year - 1)
        return str(start)
    raise ValueError('Invalid leave type.')


def working(conn, tenant, user_id, on):
    term = terms(conn, tenant, user_id, on)
    override = conn.execute('''SELECT is_working FROM hr_calendar_exceptions
        WHERE institute_id=? AND branch_id=? AND calendar_date=?''', (tenant, term['branch_id'], str(on))).fetchone()
    if override:
        return bool(override['is_working'])
    # Read the existing tenant holiday list without altering student calendars.
    holiday = conn.execute('SELECT id FROM tenant_attendance_holidays WHERE institute_id=? AND holiday_date=?', (tenant, str(on))).fetchone()
    return not holiday and str(on.weekday()) in term['working_days'].split(',')


def balance(conn, tenant, user_id, kind, period):
    return int(conn.execute('''SELECT COALESCE(SUM(units),0) AS n FROM hr_leave_ledger
        WHERE institute_id=? AND user_id=? AND leave_type=? AND period=?''', (tenant, user_id, kind, period)).fetchone()['n'])


def reserved(conn, tenant, user_id, kind, period):
    return int(conn.execute('''SELECT COALESCE(SUM(d.units),0) AS n FROM hr_leave_days d
        JOIN hr_leave_requests r ON r.institute_id=d.institute_id AND r.id=d.request_id
        WHERE d.institute_id=? AND d.user_id=? AND r.leave_type=? AND d.period=? AND r.status='pending' ''',
        (tenant, user_id, kind, period)).fetchone()['n'])


def ledger(conn, tenant, user_id, kind, period, units, origin, on, actor=None, reason='Scheduled entitlement'):
    if units:
        conn.execute('''INSERT INTO hr_leave_ledger (institute_id,id,user_id,leave_type,period,units,
            origin,effective_date,reason,recorded_by,recorded_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)''',
            (tenant, uid(), user_id, kind, period, units, origin, str(on), reason, actor, stamp()))


def target_credit(conn, tenant, user_id, kind, period, target, origin, on):
    posted = int(conn.execute('''SELECT COALESCE(SUM(units),0) AS n FROM hr_leave_ledger
        WHERE institute_id=? AND user_id=? AND leave_type=? AND period=? AND origin=?''',
        (tenant, user_id, kind, period, origin)).fetchone()['n'])
    delta = target - posted
    if balance(conn, tenant, user_id, kind, period) + delta < reserved(conn, tenant, user_id, kind, period):
        raise ValueError('Attendance correction would invalidate used or reserved leave. Reconcile leave first.')
    ledger(conn, tenant, user_id, kind, period, delta, origin, on)


def earned_units(work_units):
    # work_units are half-days. Round once on the cumulative entitlement, never
    # separately per month; this avoids losing or duplicating fractional leave.
    return int((Decimal(work_units) / 40).quantize(Decimal('1'), rounding=ROUND_HALF_UP)) * 2


def sync_entitlements(conn, tenant, user_id, on=None):
    on = on or today()
    profile = employee(conn, tenant, user_id, lock=True)
    final = min(on, day(profile['left_on'])) if profile['left_on'] else on
    joined = day(profile['joined_on'])
    if final < joined:
        return
    for year in range(joined.year, final.year + 1):
        period = str(year)
        cutoff = min(final, date(year, 12, 31))
        p = policy(conn, tenant, max(joined, date(year, 1, 1)))
        if year > joined.year:
            previous = str(year - 1)
            remaining = max(0, balance(conn, tenant, user_id, 'EL', previous))
            protected = int(conn.execute('''SELECT COALESCE(SUM(protected_units),0) AS n FROM hr_leave_requests
                WHERE institute_id=? AND user_id=? AND leave_type='EL' AND status='rejected'
                AND from_date>=? AND from_date<=?''', (tenant, user_id, previous+'-01-01', previous+'-12-31')).fetchone()['n'])
            protected = min(protected, remaining)
            carry = min(remaining - protected, p['carry_days'] * 2) + protected
            target_credit(conn, tenant, user_id, 'EL', period, carry, 'carry', date(year, 1, 1))
        work = int(conn.execute('''SELECT COALESCE(SUM(qualifying_units),0) AS n FROM hr_attendance_days
            WHERE institute_id=? AND user_id=? AND attendance_date>=? AND attendance_date<=?''',
            (tenant, user_id, str(max(joined, date(year, 1, 1))), str(cutoff))).fetchone()['n'])
        target_credit(conn, tenant, user_id, 'EL', period, earned_units(work), 'accrual', cutoff)
    if employed(profile, on):
        p = policy(conn, tenant, on)
        period = leave_period(profile, 'SLCL', on)
        # Entitlement is determined at the service-year boundary, not prorated.
        p = policy(conn, tenant, day(period))
        target_credit(conn, tenant, user_id, 'SLCL', period, p['slcl_days'] * 2, 'grant', on)
        try:
            period = leave_period(profile, 'ML', on)
        except ValueError:
            return
        target_credit(conn, tenant, user_id, 'ML', period, 2, 'grant', on)


def request_leave(conn, tenant, user_id, data):
    profile = employee(conn, tenant, user_id, lock=True)
    start, end, kind = day(data['from_date']), day(data['to_date']), data['leave_type']
    if start < today() or end < start or (end-start).days > 366:
        raise ValueError('Choose a future/current leave range of at most 367 days.')
    if kind not in LEAVE_TYPES:
        raise ValueError('Invalid leave type.')
    # Prevent borrowing a future monthly/service-year entitlement before it exists.
    sync_entitlements(conn, tenant, user_id)
    current_period = leave_period(profile, kind, today())
    identifier, records = uid(), []
    units = half_units(data.get('days_per_date', 1))
    if units not in (1, 2) or (units == 1 and start != end):
        raise ValueError('Half-day requests must cover a single date.')
    for offset in range((end-start).days + 1):
        on = start + timedelta(days=offset)
        if not employed(profile, on):
            raise ValueError('Leave falls outside employment dates.')
        if not working(conn, tenant, user_id, on):
            continue
        period = leave_period(profile, kind, on)
        if period != current_period:
            raise ValueError('Request leave within the current entitlement period; split at the period boundary.')
        overlap = conn.execute('''SELECT r.id FROM hr_leave_requests r JOIN hr_leave_days d
            ON d.institute_id=r.institute_id AND d.request_id=r.id WHERE r.institute_id=? AND r.user_id=?
            AND d.leave_date=? AND r.status IN ('pending','approved')''', (tenant, user_id, str(on))).fetchone()
        present = conn.execute('''SELECT status FROM hr_attendance_days WHERE institute_id=? AND user_id=?
            AND attendance_date=? AND qualifying_units>0''', (tenant, user_id, str(on))).fetchone()
        if overlap or present:
            raise ValueError('A requested date already has attendance or a leave request.')
        if conn.execute('SELECT id FROM hr_class_coverage WHERE institute_id=? AND substitute_id=? AND class_date=?', (tenant, user_id, str(on))).fetchone():
            raise ValueError('You are assigned to cover a class on this date. Ask HR to reassign coverage first.')
        records.append((on, period, policy(conn, tenant, on)['id']))
    if not records:
        raise ValueError('No working days in this range; holidays and weekly rest are excluded.')
    if balance(conn, tenant, user_id, kind, current_period) - reserved(conn, tenant, user_id, kind, current_period) < len(records)*units:
        raise ValueError('Insufficient available leave balance.')
    conn.execute('''INSERT INTO hr_leave_requests (institute_id,id,user_id,leave_type,from_date,to_date,
        reason,status,protected_units,created_at) VALUES (?,?,?,?,?,?,?,'pending',0,?)''',
        (tenant, identifier, user_id, kind, str(start), str(end), text(data['reason'], 'Reason', 2000), stamp()))
    for on, period, policy_id in records:
        conn.execute('''INSERT INTO hr_leave_days (institute_id,request_id,user_id,leave_date,period,units,policy_id)
            VALUES (?,?,?,?,?,?,?)''', (tenant, identifier, user_id, str(on), period, units, policy_id))
    audit(conn, tenant, user_id, 'leave', identifier, 'requested')
    return identifier


def review_leave(conn, tenant, actor, identifier, decision, reason, protected=False):
    row = conn.execute('SELECT * FROM hr_leave_requests WHERE institute_id=? AND id=?', (tenant, identifier)).fetchone()
    if not row:
        raise ValueError('Leave request not found.')
    profile = employee(conn, tenant, row['user_id'], lock=True)
    row = dict(locked_row(conn, 'SELECT * FROM hr_leave_requests WHERE institute_id=? AND id=?', (tenant, identifier)))
    if decision not in ('approved', 'rejected', 'cancelled') or row['status'] not in ('pending', 'approved'):
        raise ValueError('This request cannot be changed.')
    if decision != 'cancelled' and row['status'] != 'pending':
        raise ValueError('Only pending requests can be approved or rejected.')
    if decision != 'cancelled' and row['user_id'] == actor:
        raise ValueError('An independent approver must review your leave.')
    if decision == 'cancelled' and day(row['from_date']) < today():
        raise ValueError('Past leave requires HR reconciliation; it cannot be cancelled.')
    reason = text(reason, 'Review reason', 2000)
    days = conn.execute('SELECT * FROM hr_leave_days WHERE institute_id=? AND request_id=?', (tenant, identifier)).fetchall()
    if decision == 'approved':
        if any(not employed(profile, day(d['leave_date'])) for d in days):
            raise ValueError('Leave falls outside employment dates.')
        if any(leave_period(profile, row['leave_type'], day(d['leave_date'])) != leave_period(profile, row['leave_type'], today()) for d in days):
            raise ValueError('The entitlement period has expired; reject and submit a current request.')
    before = balance(conn, tenant, row['user_id'], row['leave_type'], days[0]['period']) if days else 0
    for d in days:
        if decision == 'approved':
            present = conn.execute('''SELECT user_id FROM hr_attendance_days WHERE institute_id=? AND user_id=?
                AND attendance_date=? AND qualifying_units>0''', (tenant, row['user_id'], d['leave_date'])).fetchone()
            if present:
                raise ValueError('Attendance conflicts with this leave.')
            if balance(conn, tenant, row['user_id'], row['leave_type'], d['period']) < d['units']:
                raise ValueError('Insufficient leave balance.')
        delta = -d['units'] if decision == 'approved' else (d['units'] if decision == 'cancelled' and row['status'] == 'approved' else 0)
        ledger(conn, tenant, row['user_id'], row['leave_type'], d['period'], delta,
               'request:'+identifier, d['leave_date'], actor, reason)
    protect = sum(d['units'] for d in days) if protected and decision == 'rejected' and row['leave_type'] == 'EL' else 0
    conn.execute('''UPDATE hr_leave_requests SET status=?,reviewed_by=?,review_reason=?,reviewed_at=?,protected_units=?
        WHERE institute_id=? AND id=?''', (decision, actor, reason, stamp(), protect, tenant, identifier))
    if decision == 'approved':
        conn.execute('UPDATE hr_leave_requests SET balance_before=?,balance_after=? WHERE institute_id=? AND id=?',
                     (before, before-sum(d['units'] for d in days), tenant, identifier))
    if decision in ('rejected', 'cancelled'):
        conn.execute('DELETE FROM hr_class_coverage WHERE institute_id=? AND request_id=?', (tenant, identifier))
    audit(conn, tenant, actor, 'leave', identifier, decision, {'reason': reason, 'protected_units': protect})
    notify(conn, tenant, row['user_id'], f'Your {row["leave_type"]} leave request is {decision}.')


def record_attendance(conn, tenant, actor, data):
    staff_id, on = int(data['user_id']), day(data['attendance_date'])
    profile = employee(conn, tenant, staff_id, lock=True)
    if on > today() or not employed(profile, on):
        raise ValueError('Attendance must be within employment dates and cannot be in the future.')
    if on.year < today().year:
        raise ValueError('Prior-year attendance is closed. Use an audited opening-balance reconciliation.')
    term = terms(conn, tenant, staff_id, on)
    status = data['status']
    units = {'present': 2, 'half_day': 1, 'partial_work':0, 'absent': 0, 'paid_nonaccruing': 0}.get(status)
    if units is None:
        raise ValueError('Invalid attendance status.')
    worked = int(data.get('worked_minutes', 0))
    expected = minutes(term['shift_end']) - minutes(term['shift_start']) - term['break_minutes']
    if worked < 0 or worked > 540 or (units and worked < expected * units / 2):
        raise ValueError('Worked minutes do not support the selected attendance status (maximum 9 hours).')
    if not units and worked and status != 'partial_work':
        raise ValueError('A non-working status cannot include worked minutes.')
    leave = conn.execute('''SELECT d.units FROM hr_leave_days d JOIN hr_leave_requests r
        ON r.institute_id=d.institute_id AND r.id=d.request_id WHERE d.institute_id=? AND d.user_id=?
        AND d.leave_date=? AND r.status IN ('pending','approved')''', (tenant, staff_id, str(on))).fetchone()
    if units and leave and units + leave['units'] > 2:
        raise ValueError('Attendance conflicts with reserved or approved leave.')
    # Statutory week begins at midnight Saturday (Sunday), absent an approved alternative.
    week_start = on - timedelta(days=(on.weekday()+1) % 7)
    week_total = conn.execute('''SELECT COALESCE(SUM(worked_minutes),0) AS n FROM hr_attendance_days
        WHERE institute_id=? AND user_id=? AND attendance_date>=? AND attendance_date<=? AND attendance_date<>?''',
        (tenant, staff_id, str(week_start), str(week_start+timedelta(days=6)), str(on))).fetchone()['n']
    if int(week_total) + worked > 2880:
        raise ValueError('Attendance exceeds 48 working hours this week.')
    reason = text(data['reason'], 'Correction/source reason', 2000)
    old = conn.execute('SELECT * FROM hr_attendance_days WHERE institute_id=? AND user_id=? AND attendance_date=?', (tenant, staff_id, str(on))).fetchone()
    conn.execute('DELETE FROM hr_attendance_days WHERE institute_id=? AND user_id=? AND attendance_date=?', (tenant, staff_id, str(on)))
    conn.execute('''INSERT INTO hr_attendance_days (institute_id,user_id,attendance_date,branch_id,status,
        worked_minutes,qualifying_units,reason,recorded_by,recorded_at) VALUES (?,?,?,?,?,?,?,?,?,?)''',
        (tenant, staff_id, str(on), term['branch_id'], status, worked, units, reason, actor, stamp()))
    sync_entitlements(conn, tenant, staff_id)
    audit(conn, tenant, actor, 'attendance', f'{staff_id}:{on}', 'recorded', {'before': dict(old) if old else None, 'after': dict(data)})


def punch(conn, tenant, staff_id, action):
    employee(conn, tenant, staff_id, lock=True)
    if action not in ('in', 'break_start', 'break_end', 'out'):
        raise ValueError('Invalid clock action.')
    on = today()
    term = terms(conn, tenant, staff_id, on)
    profile = employee(conn, tenant, staff_id)
    if not employed(profile, on) or not working(conn, tenant, staff_id, on):
        raise ValueError('Clock events require an employed working day.')
    events = conn.execute('''SELECT * FROM hr_attendance_events WHERE institute_id=? AND user_id=?
        AND event_date=? ORDER BY occurred_at,id''', (tenant, staff_id, str(on))).fetchall()
    last = events[-1]['event_type'] if events else None
    allowed = {None: ('in',), 'in': ('break_start', 'out'), 'break_start': ('break_end',), 'break_end': ('out',)}
    if action not in allowed.get(last, ()):
        raise ValueError('Clock action does not follow the previous event.')
    now = datetime.now(timezone.utc)
    if action == 'out':
        start = datetime.fromisoformat(events[0]['occurred_at'])
        span = int((now-start).total_seconds()//60)
        rest = 0
        break_start = next((e for e in events if e['event_type']=='break_start'), None)
        break_end = next((e for e in events if e['event_type']=='break_end'), None)
        if break_start and break_end:
            rest = int((datetime.fromisoformat(break_end['occurred_at'])-datetime.fromisoformat(break_start['occurred_at'])).total_seconds()//60)
        continuous_before = int((datetime.fromisoformat(break_start['occurred_at'])-start).total_seconds()//60) if break_start else span
        continuous_after = int((now-datetime.fromisoformat(break_end['occurred_at'])).total_seconds()//60) if break_end else span
        if span > 720 or (span > 300 and rest < 60) or max(continuous_before,continuous_after)>300:
            raise ValueError('Shift needs HR review: spread/rest limits were exceeded.')
        worked = span-rest
        expected = minutes(term['shift_end'])-minutes(term['shift_start'])-term['break_minutes']
        record_attendance(conn, tenant, staff_id, {'user_id':staff_id, 'attendance_date':str(on),
            'status':'present' if worked>=expected else ('half_day' if worked>=expected/2 else 'partial_work'),
            'worked_minutes':worked, 'reason':'Staff clock events'})
    conn.execute('''INSERT INTO hr_attendance_events (institute_id,id,user_id,event_date,event_type,
        occurred_at,recorded_by,reason) VALUES (?,?,?,?,?,?,?,?)''',
        (tenant, uid(), staff_id, str(on), action, now.isoformat(), staff_id, 'Staff clock event'))
    audit(conn, tenant, staff_id, 'clock', staff_id, action)


def add_coverage(conn, tenant, actor, data):
    identifier = data['request_id']
    req = conn.execute('SELECT * FROM hr_leave_requests WHERE institute_id=? AND id=?', (tenant, identifier)).fetchone()
    if not req or req['status'] not in ('pending', 'approved'):
        raise ValueError('Active leave request not found.')
    substitute = int(data['substitute_id'])
    # Lock both employees in a stable order to serialize substitute bookings.
    for staff_id in sorted({req['user_id'], substitute}):
        employee(conn, tenant, staff_id, lock=True)
    req = locked_row(conn, 'SELECT * FROM hr_leave_requests WHERE institute_id=? AND id=?', (tenant, identifier))
    if req['status'] not in ('pending', 'approved'):
        raise ValueError('Leave request is no longer active.')
    user(conn, tenant, substitute)
    on = day(data['class_date'])
    batch = conn.execute('''SELECT b.* FROM batches b JOIN branches br ON br.id=b.branch_id
        WHERE br.institute_id=? AND b.id=? AND b.status='active' ''', (tenant, int(data['batch_id']))).fetchone()
    if not batch or batch['trainer_id'] != req['user_id'] or substitute == req['user_id']:
        raise ValueError('Choose the affected trainer batch and a different substitute.')
    if not conn.execute('SELECT request_id FROM hr_leave_days WHERE institute_id=? AND request_id=? AND leave_date=?', (tenant, identifier, str(on))).fetchone():
        raise ValueError('Coverage date is not a charged leave date.')
    start, end = data['start_time'], data['end_time']
    if minutes(start)>=minutes(end) or on < today():
        raise ValueError('Choose a current/future class and valid time range.')
    if batch['start_date'] and on < day(batch['start_date']) or batch['end_date'] and on > day(batch['end_date']):
        raise ValueError('Class is outside the batch date range.')
    profile = employee(conn, tenant, substitute)
    if not employed(profile, on) or not working(conn, tenant, substitute, on):
        raise ValueError('Substitute is not available on this working day.')
    conflict = conn.execute('''SELECT d.request_id FROM hr_leave_days d JOIN hr_leave_requests r
        ON r.institute_id=d.institute_id AND r.id=d.request_id WHERE d.institute_id=? AND d.user_id=?
        AND d.leave_date=? AND r.status IN ('pending','approved')''', (tenant, substitute, str(on))).fetchone()
    booked = conn.execute('''SELECT id FROM hr_class_coverage WHERE institute_id=? AND substitute_id=?
        AND class_date=? AND start_time<? AND end_time>?''', (tenant, substitute, str(on), end, start)).fetchone()
    own_batch = conn.execute('''SELECT b.id FROM batches b JOIN branches br ON br.id=b.branch_id
        WHERE br.institute_id=? AND b.trainer_id=? AND b.status='active'
        AND (b.start_date IS NULL OR b.start_date<=?) AND (b.end_date IS NULL OR b.end_date>=?)
        AND b.start_time<? AND b.end_time>?''', (tenant, substitute, str(on), str(on), end, start)).fetchone()
    if conflict or booked or own_batch:
        raise ValueError('Substitute has leave or an overlapping class.')
    coverage_id = uid()
    conn.execute('''INSERT INTO hr_class_coverage (institute_id,id,request_id,batch_id,class_date,start_time,
        end_time,trainer_id,substitute_id,created_by) VALUES (?,?,?,?,?,?,?,?,?,?)''',
        (tenant, coverage_id, identifier, batch['id'], str(on), start, end, req['user_id'], substitute, actor))
    notify(conn, tenant, substitute, f'Class coverage assigned for {on}, {start}-{end}.')
    audit(conn, tenant, actor, 'coverage', coverage_id, 'assigned')


def snapshot(conn, tenant, staff_id, on):
    account = user(conn, tenant, staff_id, active=False)
    profile = employee(conn, tenant, staff_id)
    term = terms(conn, tenant, staff_id, on)
    establishment = conn.execute('SELECT * FROM hr_establishments WHERE institute_id=? AND branch_id=?', (tenant, term['branch_id'])).fetchone()
    if not establishment:
        raise ValueError('Complete establishment details for this branch first.')
    return {'name': account['full_name'], 'employee_number':profile['employee_number'],
            'postal_address':profile['postal_address'], 'permanent_address':profile['permanent_address'],
            'parent_name':profile['parent_name'], 'birth_date':profile['birth_date'],
            'joined_on':profile['joined_on'], 'designation':term['designation'], 'branch':term['branch_name'],
            'wage_scale':term['wage_scale'], 'basic_paise':term['monthly_basic_paise'], 'terms':term['terms'],
            'vda_paise':term['vda_paise'], 'allowances_paise':term['allowances_paise'], 'nature_of_work':term['nature_of_work'],
            'working_days':term['working_days'], 'shift_start':term['shift_start'], 'shift_end':term['shift_end'],
            'break_minutes':term['break_minutes'], 'establishment':dict(establishment)}


def lines(value):
    try:
        entries = json.loads(value) if isinstance(value, str) else value
        if not isinstance(entries, list) or len(entries)>30:
            raise ValueError('Use at most 30 salary components.')
        result = [{'name':text(e['name'], 'Salary component', 100), 'paise':money(e['amount'])} for e in entries]
        if len({e['name'].casefold() for e in result}) != len(result):
            raise ValueError('Salary component names must be unique within earnings or deductions.')
        return result
    except (KeyError, TypeError, AttributeError, json.JSONDecodeError):
        raise ValueError('Enter salary components as a JSON list of name and amount.') from None


def create_slip(conn, tenant, actor, data):
    staff_id = int(data['user_id'])
    profile = employee(conn, tenant, staff_id, lock=True)
    month = str(data['salary_month'])
    start = day(month+'-01')
    end = start.replace(day=calendar.monthrange(start.year, start.month)[1])
    if len(month)!=7 or start > today() or start > day(profile['left_on'] or str(end)) or end < day(profile['joined_on']):
        raise ValueError('Choose an employment salary month that has started.')
    paid, lop = half_units(data['paid_days']), half_units(data.get('lop_days', 0))
    if paid+lop > end.day*2:
        raise ValueError('Paid and loss-of-pay days exceed days in the month.')
    earnings, deductions = lines(data['earnings']), lines(data.get('deductions', '[]'))
    gross, deducted = sum(e['paise'] for e in earnings), sum(e['paise'] for e in deductions)
    if not earnings or gross < deducted:
        raise ValueError('Earnings are required and deductions cannot exceed gross pay.')
    snap = snapshot(conn, tenant, staff_id, max(start, day(profile['joined_on'])))
    existing = conn.execute('SELECT id,status,revision FROM hr_payroll_slips WHERE institute_id=? AND user_id=? AND salary_month=? ORDER BY revision DESC LIMIT 1', (tenant, staff_id, month)).fetchone()
    if existing and existing['status'] != 'void':
        if existing['status'] != 'draft':
            raise ValueError('Published salary slips are immutable; void before preparing a replacement.')
        identifier = existing['id']
        conn.execute('''UPDATE hr_payroll_slips SET paid_units=?,lop_units=?,earnings_json=?,deductions_json=?,
            gross_paise=?,deductions_paise=?,net_paise=?,snapshot_json=? WHERE institute_id=? AND id=?''',
            (paid, lop, json.dumps(earnings), json.dumps(deductions), gross, deducted, gross-deducted, json.dumps(snap), tenant, identifier))
    else:
        identifier = uid()
        conn.execute('''INSERT INTO hr_payroll_slips (institute_id,id,user_id,salary_month,revision,period_start,period_end,
            paid_units,lop_units,earnings_json,deductions_json,gross_paise,deductions_paise,net_paise,
            snapshot_json,status,created_by,created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,'draft',?,?)''',
            (tenant, identifier, staff_id, month, existing['revision']+1 if existing else 1, str(start), str(end), paid, lop, json.dumps(earnings),
             json.dumps(deductions), gross, deducted, gross-deducted, json.dumps(snap), actor, stamp()))
    audit(conn, tenant, actor, 'salary_slip', identifier, 'draft_saved', {'gross_paise':gross, 'deductions_paise':deducted})
    return identifier


def publish_slip(conn, tenant, actor, identifier, payment_date, reference):
    slip = conn.execute('SELECT * FROM hr_payroll_slips WHERE institute_id=? AND id=?', (tenant, identifier)).fetchone()
    if not slip:
        raise ValueError('Salary slip not found.')
    employee(conn, tenant, slip['user_id'], lock=True)
    slip = locked_row(conn, 'SELECT * FROM hr_payroll_slips WHERE institute_id=? AND id=?', (tenant, identifier))
    if slip['status'] != 'draft':
        raise ValueError('Only a draft can be published.')
    paid_on = day(payment_date)
    if paid_on > today() or paid_on < day(slip['period_start']):
        raise ValueError('Payment date must be between salary-period start and today.')
    reference = text(reference, 'Payment reference', 150)
    conn.execute('''UPDATE hr_payroll_slips SET status='published',published_by=?,published_at=?,
        payment_date=?,payment_reference=? WHERE institute_id=? AND id=?''',
        (actor, stamp(), str(paid_on), reference, tenant, identifier))
    audit(conn, tenant, actor, 'salary_slip', identifier, 'published')
    notify(conn, tenant, slip['user_id'], f'Your salary slip for {slip["salary_month"]} is ready to download.')


def run_jobs(conn, tenant, on=None):
    on = on or today()
    if on > today():
        raise ValueError('Scheduled entitlement date cannot be in the future.')
    staff = conn.execute('SELECT user_id FROM hr_employees WHERE institute_id=? ORDER BY user_id', (tenant,)).fetchall()
    for row in staff:
        employee(conn, tenant, row['user_id'], lock=True)
        stale = conn.execute("SELECT * FROM hr_leave_requests WHERE institute_id=? AND user_id=? AND status='pending'", (tenant, row['user_id'])).fetchall()
        profile = employee(conn, tenant, row['user_id'])
        for req in stale:
            try:
                expired = leave_period(profile, req['leave_type'], day(req['from_date'])) != leave_period(profile, req['leave_type'], on)
            except ValueError:
                expired = True  # Includes aging out of menstrual eligibility.
            if expired:
                conn.execute("UPDATE hr_leave_requests SET status='expired',review_reason='Entitlement period expired',reviewed_at=? WHERE institute_id=? AND id=?", (stamp(), tenant, req['id']))
                audit(conn, tenant, None, 'leave', req['id'], 'expired')
        sync_entitlements(conn, tenant, row['user_id'], on)
    conn.execute('DELETE FROM hr_job_runs WHERE institute_id=? AND job_date=?', (tenant, str(on)))
    conn.execute('INSERT INTO hr_job_runs (institute_id,job_date,completed_at) VALUES (?,?,?)', (tenant, str(on), stamp()))
    return len(staff)

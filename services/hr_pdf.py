"""Private, in-memory HR PDFs with embedded fonts and repeatable table headers."""
from datetime import date, timedelta
from io import BytesIO
import json
from pathlib import Path
from xml.sax.saxutils import escape

from reportlab.lib import colors
from reportlab.lib.pagesizes import A4, landscape
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle

from services import hr


def styles():
    if 'HR' not in pdfmetrics.getRegisteredFontNames():
        # ReportLab ships Bitstream Vera fonts in its package; no OS dependency.
        import reportlab
        font_dir = Path(reportlab.__file__).parent / 'fonts'
        pdfmetrics.registerFont(TTFont('HR', str(font_dir/'Vera.ttf')))
        pdfmetrics.registerFont(TTFont('HRBold', str(font_dir/'VeraBd.ttf')))
        pdfmetrics.registerFontFamily('HR', normal='HR', bold='HRBold', italic='HR', boldItalic='HRBold')
    return {
        'body':ParagraphStyle('Body', fontName='HR', fontSize=9, leading=13, spaceAfter=6),
        'title':ParagraphStyle('Title', fontName='HRBold', fontSize=19, leading=24, textColor=colors.HexColor('#173c62'), spaceAfter=7),
        'heading':ParagraphStyle('Heading', fontName='HRBold', fontSize=11, leading=15, spaceBefore=10, spaceAfter=8, keepWithNext=True),
        'small':ParagraphStyle('Small', fontName='HR', fontSize=7, leading=10),
        'cell':ParagraphStyle('Cell', fontName='HR', fontSize=7.5, leading=11),
    }


def p(value, style):
    return Paragraph(escape(str(value if value is not None else '')).replace('\n', '<br/>'), style)


def currency(paise):
    return f'INR {int(paise)/100:,.2f}'


def table(rows, widths, style, header=True):
    result = Table([[p(v, style) for v in row] for row in rows], colWidths=widths,
                   repeatRows=1 if header else 0, splitInRow=1, hAlign='LEFT')
    commands = [('VALIGN',(0,0),(-1,-1),'TOP'), ('LEFTPADDING',(0,0),(-1,-1),6),
                ('RIGHTPADDING',(0,0),(-1,-1),6), ('TOPPADDING',(0,0),(-1,-1),7),
                ('BOTTOMPADDING',(0,0),(-1,-1),7), ('LINEBELOW',(0,0),(-1,-1),0.3,colors.HexColor('#d8e0e8'))]
    if header:
        commands += [('BACKGROUND',(0,0),(-1,0),colors.HexColor('#eaf1f8'))]
    result.setStyle(TableStyle(commands))
    return result


def build(story, title, wide=False):
    output = BytesIO()
    size = landscape(A4) if wide else A4
    doc = SimpleDocTemplate(output, pagesize=size, rightMargin=17*mm, leftMargin=17*mm,
                            topMargin=17*mm, bottomMargin=18*mm, title=title, author='HR Department')
    def footer(canvas, document):
        canvas.setFont('HR', 7)
        canvas.setFillColor(colors.HexColor('#65758a'))
        canvas.drawString(17*mm, 10*mm, title)
        canvas.drawRightString(size[0]-17*mm, 10*mm, f'Page {document.page}')
    doc.build(story, onFirstPage=footer, onLaterPages=footer)
    return output.getvalue()


def salary_pdf(slip):
    s = styles()
    snap = json.loads(slip['snapshot_json'])
    est = snap['establishment']
    story = [p(est['employer_name'], s['title']), p(est['address'], s['body']),
             p(f'SALARY SLIP | {slip["salary_month"]} | Revision {slip["revision"]}', s['heading'])]
    if slip['status'] != 'published':
        story.append(p(slip['status'].upper()+' - NOT A PUBLISHED SALARY SLIP', s['heading']))
    story.append(table([
        ['Employee', snap['name'], 'Employee no.', snap['employee_number']],
        ['Designation', snap['designation'], 'Branch', snap['branch']],
        ['Pay period', slip['period_start']+' to '+slip['period_end'], 'Joining date', snap['joined_on']],
        ['Paid days', slip['paid_units']/2, 'Loss of pay days', slip['lop_units']/2],
    ], [27*mm,65*mm,30*mm,54*mm], s['cell'], False))
    story.append(Spacer(1, 8*mm))
    earnings, deductions = json.loads(slip['earnings_json']), json.loads(slip['deductions_json'])
    rows = [['Earnings', 'Amount', 'Deductions', 'Amount']]
    for index in range(max(len(earnings), len(deductions))):
        e = earnings[index] if index<len(earnings) else None
        d = deductions[index] if index<len(deductions) else None
        rows.append([e['name'] if e else '', currency(e['paise']) if e else '', d['name'] if d else '', currency(d['paise']) if d else ''])
    rows.append(['Gross earnings', currency(slip['gross_paise']), 'Total deductions', currency(slip['deductions_paise'])])
    story.append(table(rows, [53*mm,35*mm,53*mm,35*mm], s['cell']))
    story += [Spacer(1, 7*mm), p('Net pay: '+currency(slip['net_paise']), s['title']),
              p('Payment date: '+str(slip.get('payment_date') or 'Pending'), s['body']),
              p('Payment reference: '+str(slip.get('payment_reference') or 'Pending'), s['body']),
              p('Published: '+str(slip.get('published_at') or 'Draft'), s['small']),
              p('Document reference: '+slip['id'], s['small']),
              p('Generated from the employer-published payroll record. This document does not initiate a payment.', s['small'])]
    return build(story, 'Salary slip')


def appointment_pdf(document):
    s = styles()
    snap = json.loads(document['snapshot_json'])
    est = snap['establishment']
    story = [p('FORM Q', s['title']), p('Rule 24(9-A) - Appointment Order', s['heading'])]
    rows = [
        ['1. Name and address of establishment', snap['branch']+'\n'+est['address']],
        ['2. Name and address of employer', est['employer_name']+'\n'+est['employer_address']],
        ['3. Name of employee', snap['name']], ['4. Postal address', snap['postal_address']],
        ['5. Permanent address', snap['permanent_address']], ['6. Father / spouse name', snap['parent_name']],
        ['7. Date of birth', snap['birth_date']], ['8. Entry into employment', snap['joined_on']],
        ['9. Designation', snap['designation']], ['10. Nature of work', snap['nature_of_work']],
        ['11. Serial number in employment register', snap['employee_number']],
        ['12. Wage rates', 'Basic: '+currency(snap['basic_paise'])+'\nVDA: '+currency(snap['vda_paise'])+
         '\nOther allowances: '+currency(snap['allowances_paise'])+'\nTotal: '+currency(snap['basic_paise']+snap['vda_paise']+snap['allowances_paise'])],
    ]
    story += [table(rows, [72*mm,104*mm], s['cell'], False), p('Terms and conditions of employment', s['heading']),
              p(snap['terms'], s['body']), p('Wage scale: '+snap['wage_scale'], s['body']),
              p(f'Shift: {snap["shift_start"]}-{snap["shift_end"]}; rest: {snap["break_minutes"]} minutes.', s['body']),
              p('Issued: '+document['created_at'][:10]+' | Registration: '+est['registration_number'], s['small']),
              Spacer(1, 8*mm), p('Place: ____________________   Employer signature and seal: ____________________', s['body']),
              p('Authorized signatory: '+est['signatory'], s['body']),
              p('Employee acknowledgment, date and signature: __________________________________', s['body']),
              p('Portal acknowledgment: '+str(document.get('acknowledged_at') or 'Pending'), s['small'])]
    return build(story, 'Form Q - Appointment order')


def register_snapshot(conn, tenant, staff_id, year):
    profile = hr.employee(conn, tenant, staff_id)
    start, end = date(year, 1, 1), min(date(year, 12, 31), hr.today())
    if end < hr.day(profile['joined_on']):
        raise ValueError('No employment in this year.')
    identity = hr.snapshot(conn, tenant, staff_id, max(start, hr.day(profile['joined_on'])))
    attendance = [dict(r) for r in conn.execute('''SELECT * FROM hr_attendance_days
        WHERE institute_id=? AND user_id=? AND attendance_date>=? AND attendance_date<=?
        ORDER BY attendance_date''', (tenant, staff_id, str(start), str(end))).fetchall()]
    requests = [dict(r) for r in conn.execute('''SELECT r.*,p.amount_paise,p.payment_date,p.calculation_notes,
        (SELECT SUM(d.units) FROM hr_leave_days d WHERE d.institute_id=r.institute_id AND d.request_id=r.id) AS units
        FROM hr_leave_requests r LEFT JOIN hr_leave_payments p ON p.institute_id=r.institute_id AND p.request_id=r.id
        WHERE r.institute_id=? AND r.user_id=? AND r.from_date<=? AND r.to_date>=?
        ORDER BY r.from_date,r.created_at''', (tenant, staff_id, str(end), str(start))).fetchall()]
    entries = [dict(r) for r in conn.execute('''SELECT * FROM hr_leave_ledger WHERE institute_id=? AND user_id=?
        AND effective_date<=? ORDER BY effective_date,recorded_at,id''', (tenant, staff_id, str(end))).fetchall()]
    schedules = [dict(r) for r in conn.execute('''SELECT t.* FROM hr_employment_terms t
        JOIN branches b ON b.institute_id=t.institute_id AND b.id=t.branch_id
        WHERE t.institute_id=? AND t.user_id=? AND t.effective_from<=? ORDER BY t.effective_from''',
        (tenant, staff_id, str(end))).fetchall()]
    holidays = {r['holiday_date']:r['title'] for r in conn.execute('''SELECT holiday_date,title FROM tenant_attendance_holidays
        WHERE institute_id=? AND holiday_date>=? AND holiday_date<=?''', (tenant,str(start),str(end))).fetchall()}
    overrides = {(r['branch_id'],r['calendar_date']):dict(r) for r in conn.execute('''SELECT * FROM hr_calendar_exceptions
        WHERE institute_id=? AND calendar_date>=? AND calendar_date<=?''', (tenant,str(start),str(end))).fetchall()}
    calendar_rows = []
    for offset in range((end-max(start,hr.day(profile['joined_on']))).days+1):
        on=max(start,hr.day(profile['joined_on']))+timedelta(days=offset)
        if not hr.employed(profile,on):
            continue
        schedule = next((t for t in reversed(schedules) if t['effective_from']<=str(on)), None)
        if not schedule:
            raise ValueError('Employment schedule missing in this register period.')
        override = overrides.get((schedule['branch_id'],str(on)))
        if override:
            if not override['is_working']:
                calendar_rows.append([str(on),override['title']])
        elif str(on) in holidays:
            calendar_rows.append([str(on),holidays[str(on)]])
        elif str(on.weekday()) not in schedule['working_days'].split(','):
            calendar_rows.append([str(on),'Scheduled weekly rest'])
    calendar_rows.extend([r['attendance_date'],r['status'].replace('_',' ')] for r in attendance if r['status'] in ('absent','paid_nonaccruing'))
    calendar_rows.sort(key=lambda row:row[0])
    return {'identity':identity, 'year':year, 'start':str(start), 'end':str(end),
            'attendance':attendance, 'requests':requests, 'ledger':entries, 'calendar':calendar_rows}


def leave_register_pdf(kind, snap):
    s, identity = styles(), snap['identity']
    est = identity['establishment']
    story = [p(f'FORM {kind}', s['title']),
             p('Rule 8 - Register of leave with wages' if kind=='F' else 'Rule 9 - Leave with wages book', s['heading']),
             p(f'{est["employer_name"]} | {identity["branch"]} | {est["address"]}', s['body']),
             p(f'{identity["employee_number"]} | {identity["name"]} | Joined {identity["joined_on"]}', s['body']),
             p('Father / spouse: '+identity['parent_name'], s['body'])]
    if kind == 'H':
        story.append(p('Address: '+identity['postal_address'], s['body']))
    story.append(p(f'Register period: {snap["start"]} to {snap["end"]}', s['body']))
    story.append(p('Part I - Earned leave', s['heading']))
    headers = ['Work from', 'Work to', 'Days worked', 'Leave earned', 'Credit before leave',
               'Leave from', 'Leave to', 'Days taken', 'Balance on return', 'Wages paid: date / amount', 'Remarks']
    rows, detailed_notes = [headers], []
    prior = snap['start']
    for req in snap['requests']:
        if req['leave_type']!='EL' or req['status']!='approved':
            continue
        work_to = str(hr.day(req['from_date'])-timedelta(days=1))
        work = sum(r['qualifying_units'] for r in snap['attendance'] if prior<=r['attendance_date']<=work_to)
        paid = (str(req['payment_date'])+'\n'+currency(req['amount_paise'])) if req['payment_date'] else 'Not recorded'
        before_work = sum(r['qualifying_units'] for r in snap['attendance'] if r['attendance_date']<prior)
        earned = hr.earned_units(before_work+work)-hr.earned_units(before_work)
        remarks = req['calculation_notes'] or 'Leave wages require payroll recording'
        if len(remarks)>180:
            detailed_notes.append((req['from_date'],req['to_date'],remarks))
            remarks = f'See wage calculation note {len(detailed_notes)}.'
        rows.append([prior, work_to, work/2, earned/2, (req['balance_before'] or 0)/2,
                     req['from_date'], req['to_date'], req['units']/2, (req['balance_after'] or 0)/2, paid,
                     remarks])
        prior = str(hr.day(req['to_date'])+timedelta(days=1))
    work = sum(r['qualifying_units'] for r in snap['attendance'] if prior<=r['attendance_date']<=snap['end'])
    annual_accrual = sum(e['units'] for e in snap['ledger'] if e['leave_type']=='EL' and e['period']==str(snap['year']) and e['origin']=='accrual')
    annual_balance = sum(e['units'] for e in snap['ledger'] if e['leave_type']=='EL' and e['period']==str(snap['year']))
    before_work = sum(r['qualifying_units'] for r in snap['attendance'] if r['attendance_date']<prior)
    rows.append([prior, snap['end'], work/2, (hr.earned_units(before_work+work)-hr.earned_units(before_work))/2,
                 annual_balance/2, '', '', '', annual_balance/2, '', 'Annual totals below'])
    story.append(table(rows, [23*mm,23*mm,17*mm,17*mm,20*mm,23*mm,23*mm,16*mm,20*mm,33*mm,28*mm], s['small']))
    story.append(p(f'Annual earned: {annual_accrual/2:g} days | Current year ledger balance: {annual_balance/2:g} days. '
                   'Accrual is rounded cumulatively; work-interval rows are supporting detail.', s['small']))
    story.append(p('Part II - Sick / accident / reasonable-cause leave with pay', s['heading']))
    slrows = [['Service-year start', 'Calendar year', 'Credit (days)', 'Availed (days)', 'Balance (days)']]
    periods = sorted({e['period'] for e in snap['ledger'] if e['leave_type']=='SLCL' and e['period'][:4] in (str(snap['year']), str(snap['year']-1))})
    for period in periods:
        entries = [e for e in snap['ledger'] if e['leave_type']=='SLCL' and e['period']==period]
        total = sum(e['units'] for e in entries)
        credit = sum(e['units'] for e in entries if e['origin'] in ('grant','manual'))
        slrows.append([period, snap['year'], credit/2, (credit-total)/2, total/2])
    if len(slrows)==1:
        slrows.append(['', snap['year'], '0', '0', '0'])
    story.append(table(slrows, [48*mm,40*mm,45*mm,45*mm,45*mm], s['cell']))
    story.append(p('Supplement - Monthly menstrual leave', s['heading']))
    mlrows = [['Month', 'Entitlement', 'Availed', 'Unused (expires that month)']]
    for period in sorted({e['period'] for e in snap['ledger'] if e['leave_type']=='ML' and e['period'].startswith(str(snap['year']))}):
        entries = [e for e in snap['ledger'] if e['leave_type']=='ML' and e['period']==period]
        credit = sum(e['units'] for e in entries if e['origin']=='grant')
        total = sum(e['units'] for e in entries)
        mlrows.append([period, credit/2, (credit-total)/2, total/2])
    if len(mlrows)>1:
        story.append(table(mlrows, [48*mm,45*mm,45*mm,85*mm], s['cell']))
    for index,(start,end,notes) in enumerate(detailed_notes,1):
        story.append(p(f'Wage calculation note {index} - leave {start} to {end}',s['heading']))
        story.append(p(notes,s['body']))
    if kind == 'H' and snap.get('calendar'):
        story.append(p('Holidays, weekly rest and recorded interruptions', s['heading']))
        story.append(table([['Date','Description']]+snap['calendar'], [48*mm,175*mm], s['cell']))
    story += [Spacer(1, 8*mm), p('Employer signature / seal: ____________________  Date: ____________________', s['body']),
              p('Retain Form F for at least three years after its last entry. Form H belongs to the employee.', s['small'])]
    return build(story, f'Form {kind} - Leave with wages - {snap["year"]}', wide=True)

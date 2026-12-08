"""Authorize another final-exam application without changing previous results."""
from datetime import date, datetime

def allow_improvement(conn, institute_id, actor_id, application_id, exam_date, reason):
    try:
        scheduled = date.fromisoformat(exam_date)
    except (TypeError, ValueError):
        raise ValueError('Choose a valid improvement exam date.') from None
    if scheduled < date.today():
        raise ValueError('Improvement exam date cannot be in the past.')
    reason = (reason or '').strip()
    if not reason or len(reason) > 1000:
        raise ValueError('Enter an approval reason of up to 1000 characters.')

    # Serialize approvals per student, including approvals from different result pages.
    mysql = hasattr(conn, '_conn')
    if not mysql:
        conn.execute('BEGIN IMMEDIATE')
    try:
        actor = conn.execute("SELECT id FROM users WHERE id=? AND institute_id=? AND role='admin' AND is_active=1",
                             (actor_id, institute_id)).fetchone()
        if not actor:
            raise PermissionError('Only an active institute admin can approve improvement exams.')
        source = conn.execute('''SELECT a.* FROM lms_final_exam_applications a
            JOIN students s ON s.id=a.student_id AND s.institute_id=a.institute_id
            JOIN lms_programs p ON p.id=a.course_id AND p.institute_id=a.institute_id
            WHERE a.id=? AND a.institute_id=?''', (application_id, institute_id)).fetchone()
        if not source:
            raise ValueError('Final exam application not found.')
        source = dict(source)
        conn.execute('SELECT id FROM students WHERE id=? AND institute_id=?'+(' FOR UPDATE' if mysql else ''),
                     (source['student_id'], institute_id)).fetchone()
        completed = conn.execute('''SELECT id FROM lms_final_exam_attempts
            WHERE application_id=? AND student_id=? AND institute_id=?''',
            (application_id, source['student_id'], institute_id)).fetchone()
        if not completed:
            raise ValueError('The student must complete the original exam before an improvement can be approved.')
        certificate = conn.execute('''SELECT c.id FROM certificates c
            JOIN lms_programs p ON p.course_id=c.course_id AND p.institute_id=c.institute_id
            WHERE p.id=? AND c.student_id=? AND c.institute_id=? AND c.status='Active' LIMIT 1''',
            (source['course_id'], source['student_id'], institute_id)).fetchone()
        if certificate:
            raise ValueError('A certificate has already been issued. Review the certificate before approving another exam.')
        pending = conn.execute('''SELECT a.id FROM lms_final_exam_applications a
            WHERE a.student_id=? AND a.course_id=? AND a.institute_id=?
              AND a.status IN ('PENDING','APPROVED')
              AND NOT EXISTS (SELECT 1 FROM lms_final_exam_attempts t
                  WHERE t.application_id=a.id AND t.institute_id=a.institute_id)
            ORDER BY a.id DESC LIMIT 1'''+(' FOR UPDATE' if mysql else ''),
            (source['student_id'], source['course_id'], institute_id)).fetchone()
        if pending:
            raise ValueError('An uncompleted exam application already exists. Use its approve or reschedule action.')
        cur = conn.execute('''INSERT INTO lms_final_exam_applications
            (institute_id,student_id,course_id,verified_name,verified_phone,verified_dob,
             requested_exam_date,status,applied_on)
            VALUES (?,?,?,?,?,?,?,'APPROVED',?)''',
            (institute_id, source['student_id'], source['course_id'], source['verified_name'],
             source['verified_phone'], source['verified_dob'], scheduled.isoformat(),
             datetime.now().isoformat(timespec='seconds')))
        ident = cur.lastrowid
        # Approval and its reason must either both persist or both roll back.
        conn.execute('''INSERT INTO activity_logs (institute_id,user_id,branch_id,action_type,
            module_name,record_id,description,created_at) VALUES (?,?,NULL,?,?,?,?,?)''',
            (institute_id, actor_id, 'approve_improvement', 'lms_final_exam_applications', ident,
             f'Improvement application {ident} from application {application_id}; '
             f'exam date {scheduled.isoformat()}; reason: {reason}', datetime.now().isoformat(timespec='seconds')))
        conn.commit()
        return ident
    except Exception:
        conn.rollback()
        raise


def exam_history(cur, institute_id, student_id, program_id):
    return cur.execute('''SELECT a.id,a.status,a.requested_exam_date,t.score_percent,t.submitted_at
        FROM lms_final_exam_applications a
        LEFT JOIN lms_final_exam_attempts t ON t.application_id=a.id AND t.institute_id=a.institute_id
        WHERE a.institute_id=? AND a.student_id=? AND a.course_id=?
        ORDER BY a.applied_on DESC,a.id DESC''', (institute_id, student_id, program_id)).fetchall()

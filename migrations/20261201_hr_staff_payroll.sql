-- HR v1: additive only; no changes to users, branches or student records.
-- Apply with scripts/manage_hr_schema.py. All references to legacy tables
-- are validated against institute ownership by the service layer.
CREATE TABLE IF NOT EXISTS hr_schema_versions (
 version VARCHAR(40) PRIMARY KEY, applied_at VARCHAR(40) NOT NULL
);
CREATE TABLE IF NOT EXISTS hr_permissions (
 institute_id BIGINT NOT NULL, user_id BIGINT NOT NULL,
 permission VARCHAR(30) NOT NULL, granted_by BIGINT NOT NULL,
 PRIMARY KEY(institute_id,user_id,permission)
);
CREATE TABLE IF NOT EXISTS hr_establishments (
 institute_id BIGINT NOT NULL, branch_id BIGINT NOT NULL,
 employer_name VARCHAR(200) NOT NULL, address TEXT NOT NULL, employer_address TEXT NOT NULL,
 registration_number VARCHAR(150) NOT NULL, signatory VARCHAR(200) NOT NULL,
 PRIMARY KEY(institute_id,branch_id)
);
CREATE TABLE IF NOT EXISTS hr_policies (
 institute_id BIGINT NOT NULL, id VARCHAR(32) NOT NULL,
 effective_from VARCHAR(10) NOT NULL, policy_name VARCHAR(150) NOT NULL,
 slcl_days INTEGER NOT NULL, carry_days INTEGER NOT NULL,
 menstrual_enabled INTEGER NOT NULL, terms TEXT NOT NULL,
 created_by BIGINT NOT NULL, created_at VARCHAR(40) NOT NULL,
 PRIMARY KEY(institute_id,id), UNIQUE(institute_id,effective_from)
);
CREATE TABLE IF NOT EXISTS hr_employees (
 institute_id BIGINT NOT NULL, user_id BIGINT NOT NULL,
 employee_number VARCHAR(60) NOT NULL, joined_on VARCHAR(10) NOT NULL,
 left_on VARCHAR(10), birth_date VARCHAR(10) NOT NULL,
 gender VARCHAR(20) NOT NULL, employment_type VARCHAR(30) NOT NULL,
 postal_address TEXT NOT NULL, permanent_address TEXT NOT NULL, parent_name VARCHAR(200) NOT NULL,
 created_at VARCHAR(40) NOT NULL,
 PRIMARY KEY(institute_id,user_id), UNIQUE(institute_id,employee_number)
);
CREATE TABLE IF NOT EXISTS hr_employment_terms (
 institute_id BIGINT NOT NULL, id VARCHAR(32) NOT NULL, user_id BIGINT NOT NULL,
 effective_from VARCHAR(10) NOT NULL, branch_id BIGINT NOT NULL,
 designation VARCHAR(150) NOT NULL, wage_scale VARCHAR(200) NOT NULL,
 monthly_basic_paise BIGINT NOT NULL, vda_paise BIGINT NOT NULL, allowances_paise BIGINT NOT NULL,
 nature_of_work TEXT NOT NULL, working_days VARCHAR(20) NOT NULL,
 shift_start VARCHAR(5) NOT NULL, shift_end VARCHAR(5) NOT NULL,
 break_minutes INTEGER NOT NULL, policy_id VARCHAR(32) NOT NULL,
 terms TEXT NOT NULL, created_by BIGINT NOT NULL, created_at VARCHAR(40) NOT NULL,
 PRIMARY KEY(institute_id,id), UNIQUE(institute_id,user_id,effective_from)
);
CREATE TABLE IF NOT EXISTS hr_calendar_exceptions (
 institute_id BIGINT NOT NULL, id VARCHAR(32) NOT NULL,
 branch_id BIGINT NOT NULL, calendar_date VARCHAR(10) NOT NULL,
 is_working INTEGER NOT NULL, title VARCHAR(200) NOT NULL,
 PRIMARY KEY(institute_id,id), UNIQUE(institute_id,branch_id,calendar_date)
);
CREATE TABLE IF NOT EXISTS hr_attendance_events (
 institute_id BIGINT NOT NULL, id VARCHAR(32) NOT NULL, user_id BIGINT NOT NULL,
 event_date VARCHAR(10) NOT NULL, event_type VARCHAR(20) NOT NULL,
 occurred_at VARCHAR(40) NOT NULL, recorded_by BIGINT NOT NULL,
 reason TEXT NOT NULL, PRIMARY KEY(institute_id,id)
);
CREATE TABLE IF NOT EXISTS hr_attendance_days (
 institute_id BIGINT NOT NULL, user_id BIGINT NOT NULL,
 attendance_date VARCHAR(10) NOT NULL, branch_id BIGINT NOT NULL,
 status VARCHAR(20) NOT NULL, worked_minutes INTEGER NOT NULL,
 qualifying_units INTEGER NOT NULL, reason TEXT NOT NULL,
 recorded_by BIGINT NOT NULL, recorded_at VARCHAR(40) NOT NULL,
 PRIMARY KEY(institute_id,user_id,attendance_date)
);
CREATE TABLE IF NOT EXISTS hr_leave_requests (
 institute_id BIGINT NOT NULL, id VARCHAR(32) NOT NULL, user_id BIGINT NOT NULL,
 leave_type VARCHAR(10) NOT NULL, from_date VARCHAR(10) NOT NULL,
 to_date VARCHAR(10) NOT NULL, reason TEXT NOT NULL, status VARCHAR(20) NOT NULL,
 reviewed_by BIGINT, review_reason TEXT, reviewed_at VARCHAR(40),
 protected_units INTEGER NOT NULL, balance_before INTEGER, balance_after INTEGER, created_at VARCHAR(40) NOT NULL,
 PRIMARY KEY(institute_id,id)
);
CREATE TABLE IF NOT EXISTS hr_leave_days (
 institute_id BIGINT NOT NULL, request_id VARCHAR(32) NOT NULL,
 user_id BIGINT NOT NULL, leave_date VARCHAR(10) NOT NULL,
 period VARCHAR(10) NOT NULL, units INTEGER NOT NULL, policy_id VARCHAR(32) NOT NULL,
 PRIMARY KEY(institute_id,request_id,leave_date)
);
CREATE TABLE IF NOT EXISTS hr_leave_ledger (
 institute_id BIGINT NOT NULL, id VARCHAR(32) NOT NULL, user_id BIGINT NOT NULL,
 leave_type VARCHAR(10) NOT NULL, period VARCHAR(10) NOT NULL,
 units INTEGER NOT NULL, origin VARCHAR(100) NOT NULL,
 effective_date VARCHAR(10) NOT NULL, reason TEXT NOT NULL,
 recorded_by BIGINT, recorded_at VARCHAR(40) NOT NULL,
 PRIMARY KEY(institute_id,id)
);
CREATE TABLE IF NOT EXISTS hr_class_coverage (
 institute_id BIGINT NOT NULL, id VARCHAR(32) NOT NULL,
 request_id VARCHAR(32) NOT NULL, batch_id BIGINT NOT NULL,
 class_date VARCHAR(10) NOT NULL, start_time VARCHAR(5) NOT NULL,
 end_time VARCHAR(5) NOT NULL, trainer_id BIGINT NOT NULL,
 substitute_id BIGINT NOT NULL, created_by BIGINT NOT NULL,
 PRIMARY KEY(institute_id,id), UNIQUE(institute_id,batch_id,class_date,start_time)
);
CREATE TABLE IF NOT EXISTS hr_payroll_slips (
 institute_id BIGINT NOT NULL, id VARCHAR(32) NOT NULL, user_id BIGINT NOT NULL,
 salary_month VARCHAR(7) NOT NULL, revision INTEGER NOT NULL, period_start VARCHAR(10) NOT NULL,
 period_end VARCHAR(10) NOT NULL, paid_units INTEGER NOT NULL,
 lop_units INTEGER NOT NULL, earnings_json TEXT NOT NULL,
 deductions_json TEXT NOT NULL, gross_paise BIGINT NOT NULL,
 deductions_paise BIGINT NOT NULL, net_paise BIGINT NOT NULL,
 snapshot_json TEXT NOT NULL, status VARCHAR(20) NOT NULL,
 payment_date VARCHAR(10), payment_reference VARCHAR(150),
 created_by BIGINT NOT NULL, created_at VARCHAR(40) NOT NULL,
 published_by BIGINT, published_at VARCHAR(40),
 PRIMARY KEY(institute_id,id), UNIQUE(institute_id,user_id,salary_month,revision)
);
CREATE TABLE IF NOT EXISTS hr_documents (
 institute_id BIGINT NOT NULL, id VARCHAR(32) NOT NULL, user_id BIGINT NOT NULL,
 document_type VARCHAR(20) NOT NULL, snapshot_json TEXT NOT NULL,
 created_by BIGINT NOT NULL, created_at VARCHAR(40) NOT NULL,
 delivered_at VARCHAR(40), acknowledged_at VARCHAR(40),
 PRIMARY KEY(institute_id,id)
);
CREATE TABLE IF NOT EXISTS hr_leave_payments (
 institute_id BIGINT NOT NULL, request_id VARCHAR(32) NOT NULL,
 amount_paise BIGINT NOT NULL, payment_date VARCHAR(10) NOT NULL,
 calculation_notes TEXT NOT NULL, recorded_by BIGINT NOT NULL,
 PRIMARY KEY(institute_id,request_id)
);
CREATE TABLE IF NOT EXISTS hr_audit_events (
 institute_id BIGINT NOT NULL, id VARCHAR(32) NOT NULL, actor_id BIGINT,
 entity_type VARCHAR(40) NOT NULL, entity_id VARCHAR(100) NOT NULL,
 action VARCHAR(40) NOT NULL, details_json TEXT NOT NULL,
 created_at VARCHAR(40) NOT NULL, PRIMARY KEY(institute_id,id)
);
CREATE TABLE IF NOT EXISTS hr_notifications (
 institute_id BIGINT NOT NULL, id VARCHAR(32) NOT NULL, user_id BIGINT NOT NULL,
 message TEXT NOT NULL, created_at VARCHAR(40) NOT NULL, read_at VARCHAR(40),
 PRIMARY KEY(institute_id,id)
);
CREATE TABLE IF NOT EXISTS hr_job_runs (
 institute_id BIGINT NOT NULL, job_date VARCHAR(10) NOT NULL,
 completed_at VARCHAR(40) NOT NULL, PRIMARY KEY(institute_id,job_date)
);
CREATE INDEX idx_hr_terms_staff_date ON hr_employment_terms(institute_id,user_id,effective_from);
CREATE INDEX idx_hr_attendance_date ON hr_attendance_days(institute_id,attendance_date,user_id);
CREATE INDEX idx_hr_clock_staff_date ON hr_attendance_events(institute_id,user_id,event_date);
CREATE INDEX idx_hr_requests_staff_status ON hr_leave_requests(institute_id,user_id,status);
CREATE INDEX idx_hr_days_staff_date ON hr_leave_days(institute_id,user_id,leave_date);
CREATE INDEX idx_hr_ledger_balance ON hr_leave_ledger(institute_id,user_id,leave_type,period,origin);
CREATE INDEX idx_hr_coverage_substitute ON hr_class_coverage(institute_id,substitute_id,class_date);
CREATE INDEX idx_hr_salary_staff_status ON hr_payroll_slips(institute_id,user_id,status,salary_month);
CREATE INDEX idx_hr_documents_staff ON hr_documents(institute_id,user_id,document_type);
CREATE INDEX idx_hr_notices_staff ON hr_notifications(institute_id,user_id,created_at);

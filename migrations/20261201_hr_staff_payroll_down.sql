-- Run only through manage_hr_schema.py down. It refuses populated HR tables.
-- For a populated installation, disable HR and retain statutory records.
DROP TABLE IF EXISTS hr_job_runs;
DROP TABLE IF EXISTS hr_notifications;
DROP TABLE IF EXISTS hr_audit_events;
DROP TABLE IF EXISTS hr_documents;
DROP TABLE IF EXISTS hr_leave_payments;
DROP TABLE IF EXISTS hr_payroll_slips;
DROP TABLE IF EXISTS hr_class_coverage;
DROP TABLE IF EXISTS hr_leave_ledger;
DROP TABLE IF EXISTS hr_leave_days;
DROP TABLE IF EXISTS hr_leave_requests;
DROP TABLE IF EXISTS hr_attendance_days;
DROP TABLE IF EXISTS hr_attendance_events;
DROP TABLE IF EXISTS hr_calendar_exceptions;
DROP TABLE IF EXISTS hr_employment_terms;
DROP TABLE IF EXISTS hr_employees;
DROP TABLE IF EXISTS hr_policies;
DROP TABLE IF EXISTS hr_establishments;
DROP TABLE IF EXISTS hr_permissions;
DROP TABLE IF EXISTS hr_schema_versions;

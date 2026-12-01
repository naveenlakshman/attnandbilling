# Staff HR, attendance, leave and salary slips

## Delivered behavior

The `/hr/` staff portal contains personal attendance, clock-in/break/clock-out,
leave balances and requests, appointment-order acknowledgment, Form H downloads,
class-coverage assignments, in-app updates and published salary-slip downloads.

`/hr/manage` exposes only the sections permitted to the current account:

| Permission | Access |
| --- | --- |
| `hr_manage` | Employment profiles, terms, branch establishment details, policies, attendance corrections, calendars, balance reconciliation, Form Q/F/H |
| `hr_approve` | Independent leave review and substitute-trainer coverage |
| `payroll_manage` | Salary drafts, PDF previews, publication/withdrawal and leave-wage payment records |

Existing institute admins have all three permissions. Only an actual active admin
account can delegate/revoke permissions; the session's role alone is insufficient.
Permission to see all branches does not grant access to HR or salary information.

## Compatibility

Uses existing `users`, `branches`, `batches` and institute ownership. Employee
profiles refer to existing staff accounts and do not introduce a second login or
branch directory. Student attendance and student `leave_requests` are unchanged.
Uses existing Bootstrap/Jinja layouts, CSRF protection and tenant resolution.

All new table names start with `hr_`. Identity checks use the active request's
verified institute, never a tenant identifier supplied by a form. ID lookups,
exports, assignments and writes enforce institute ownership. Salary slips are
visible to payroll managers, or to their owner after publication. An HR manager
without payroll permission cannot access someone else's salary. Downloads have
`private, no-store` headers and are rendered in memory, without public upload URLs.

## Database setup and rollout

1. Install the updated `requirements.txt` (adds ReportLab with embedded fonts).
2. Check the target database connection and take the normal database backup.
   Verify the existing `users`/`branches` institute columns and tenant holiday table.
3. Apply the additive migration explicitly:

   ```powershell
   python scripts/manage_hr_schema.py up
   ```

   The runner uses raw MySQL DDL because the application's SQL compatibility
   wrapper deliberately skips CREATE statements. The migration creates InnoDB
   tables with utf8mb4, records its version, and can be repeated. SQLite uses the
   same table definitions. Starting/importing the HR module never applies DDL.

4. Set `HR_ENABLED=true` and restart/redeploy the application. The default is false.
   If enabled before migration, `/hr/` fails closed with a setup message and 503.
5. An institute admin enters establishment details, creates an initial policy
   effective on/before the earliest employee joining date, and adds employment
   profiles using the existing staff accounts. Import verified opening balances
   as audited adjustments; no historical attendance or balances are fabricated.
6. Assign HR and payroll permissions as appropriate.
7. Schedule the following command once daily after midnight in `Asia/Kolkata`,
   using the deployment's existing secret/connection mechanism:

   ```powershell
   python scripts/run_hr_jobs.py --institute-id <existing-institute-id>
   ```

   Use a separate invocation per institute. The job checks institute existence;
   retries reconcile to a cumulative target and do not duplicate leave credits.
   Do not launch an in-process scheduler in each Gunicorn worker. Cloud Run Job
   and Cloud Scheduler resources are not created by this code change.

8. Verify the staff portal, another institute, payroll preview/publication, and an
   employee download before broad activation.

Checking out or building this code does not automatically apply migrations,
activate HR, or configure a scheduler. Those release steps are explicit; see the
production release record below. Tests use disposable SQLite/MySQL databases.

## Payroll workflow

1. Payroll selects an employee/month and enters approved earnings, deductions,
   paid days and loss-of-pay days. Amounts are stored in integer paise; day units
   are integer half-days. This is a salary-slip workflow, not a payment processor.
2. Save a private draft, review its PDF and correct it by saving the same month
   again. Drafts are never exposed through the staff portal.
3. Record the actual payment date/reference and publish. The employee receives
   an in-app update and can download the PDF under **Salary slips**.
4. Publication freezes identity, establishment, wage components and totals.
   Later employee/branch changes cannot rewrite the published salary slip.
5. If a correction is required, withdraw the original with a reason, then prepare
   another slip for that month. The replacement has a higher revision number;
   the original record and audit history are retained.

Payroll components, PF/ESI/PT/TDS, overtime, and loss-of-pay deductions are entered
from approved payroll calculations. They are not automatically calculated or
remitted. Paid/LOP day fields do not implicitly change entered earnings.

## Leave accounting

* Adult EL: cumulative actual qualifying workdays / 20, rounded half-up to a
  full day. Rounding is applied to the cumulative total, not per month. Full and
  half attendance days contribute two and one qualifying units respectively.
* Normal EL carry-forward: 45 days, or a more favorable approved policy limit.
  Qualifying refused leave explicitly marked by an independent approver is
  protected from that normal cap. Supporting evidence belongs in review notes.
* SL/CL: one combined 12-day grant per continuous-service year, with a more
  favorable policy allowed. The renewal date is the joining anniversary;
  February 29 anniversaries use February 28 in non-leap years. No automatic
  SL/CL carry-forward or proration is applied.
* Menstrual leave: one additional paid day per month for eligible women aged
  18–52, including permanent/contract/outsourced staff. No medical certificate
  is requested. Each month is a separate bucket and cannot borrow from another
  month; unused days cannot be spent in a later month.
* Non-working weekdays and tenant holidays are excluded; branch staff calendar
  exceptions override them. Existing student calendars are only read, not edited.
* Pending requests reserve leave; approval posts a debit. Cancellation reverses
  approved debits and releases coverage. Overlapping requests, self-approval and
  leave exceeding available credit are rejected. Future requests must remain
  within the current entitlement period, so requests crossing a renewal boundary
  must be split and submitted when that entitlement period begins.
* Corrections that would invalidate used/reserved EL are rejected and rolled back.
  Prior-calendar-year attendance is closed to ordinary corrections. HR must use
  an audited reconciliation rather than silently rewriting carried balances.
* MySQL mutations use READ COMMITTED transactions and employee row locks.
  SQLite serializes mutations with BEGIN IMMEDIATE. Review state is re-read with
  a lock, preventing simultaneous approvals from posting duplicate debits.

## Attendance and trainer coverage

Schedules require at least one weekly rest day, at most nine net hours/day,
48 hours/week and a 12-hour spread, with at least a one-hour rest interval for
shifts exceeding five hours. The default statutory week starts Sunday; alternate
approved statutory weeks and overnight shifts are not implemented. Clock events
are sequenced and server-timestamped. Exceptional shifts require HR review.

HR corrections retain before/after information and a required source/reason.
Non-working paid absence is recorded separately from actual qualifying work.
The module does not silently treat maternity/lay-off/earned-leave absence as
actual days earning further EL.

Coverage refers to the existing affected batch and a specific date/time. It does
not overwrite the batch's usual trainer. Substitutes must be employed, working,
not on leave, and free of overlapping batches/coverage. Assigned substitutes
cannot request leave on that date until coverage is reassigned. Existing batches
do not define complete recurring class occurrences, so HR confirms the actual
classes needing coverage rather than inventing a timetable.

## Documents and statutory review

Form Q includes employee addresses, parent/spouse, DOB, employment-register
number, joining date, designation, nature of work, basic/VDA/other allowance
rates, employment terms and employer/signature/acknowledgment fields. HR records
delivery; the staff member can acknowledge receipt. The management page flags
employees without recorded delivery after the 30-day appointment-order window.

Form F and Form H contain EL work/leave details, approval-time credit/balance,
SL/CL entitlement/use, recorded leave-wage payments and a separate menstrual
leave supplement. Form H additionally lists holidays, weekly rest and recorded
interruptions. Payroll records the amount, date and calculation basis of actual
leave-wage payments; missing payment data is labeled **Not recorded**. PDFs do
not fabricate wage-payment evidence. HR can save immutable register snapshots;
employees can access their own Form H snapshots. Live register previews remain
available separately. Retain Form F at least three years after its last entry;
Form H belongs to the employee. No automated statutory-record deletion exists.

English PDF layouts were rendered and visually checked. Embedded Vera fonts
cover Latin-script data; Kannada shaping/layout requires a suitable font and
separate validation before accepting Kannada-script employee records for export.
The forms include signature spaces; portal acknowledgment is not represented as
a cryptographic digital signature.

The initial rules implement the approved leave requirements, not every obligation
of the Act or the labour codes. Before production acceptance, confirm Global IT's
establishment applicability/exemptions, more favorable existing contracts,
minimum wages, leave-wage calculation/settlement practice and the latest Gazette
forms. The 2026 service-certificate and original-document protections identified
during audit require a separate current-law review; this module has no original
document custody workflow or service-certificate claim.

Reference texts reviewed:

* [Consolidated Karnataka Act, sections 6A and 14–17](https://indiacode.gov.in/server/api/core/bitstreams/dffe7b32-c693-4a90-9bdd-3a6a412a28b5/content)
* [Rules and Form Q/F/H reproduction](https://www.datocms-assets.com/40521/1630504261-karnataka-shops-and-commercial-establishments-rules-1963.pdf)
* [Menstrual-leave government order reproduction](https://www.sgcms.com/regulatory-updates/wp-content/uploads/2025/11/Menstrual-Leave-Policy-12-11-2025-English.pdf)

## Validation and rollback

```powershell
python -m pytest tests/test_hr_module.py -q
$env:ERP_RUN_MYSQL_TESTS='1'
python -m pytest tests/test_hr_mysql.py -q
```

PDF extraction tests require `pypdf` as a development dependency. Visual review
used the desktop bundled PDF renderer. MySQL integration starts a disposable
server using the existing test fixture; it never uses configured ERP databases.

For application rollback, set `HR_ENABLED=false` and retain the additive tables.
For an unused/empty installation only:

```powershell
python scripts/manage_hr_schema.py down
```

The reversal runner refuses any populated HR table. MySQL DDL auto-commits, so
schema changes must not be described as transactionally reversible. For populated
installations, preserve the database/backup and roll back application activation.

## Production release - December 1, 2026

* Git branch: `codex/hr-staff-payroll`; application commits `b281bb9` and `0d22f23`.
* Cloud Build: `ebb28b93-b241-4ae6-8164-bcd7e8a6129c` succeeded, including container HR tests.
* Image: `asia-south1-docker.pkg.dev/global-it-edu-app/cloud-run-source-deploy/global-it-erp-production@sha256:053b307893260a90b333d3612a97d8786c40f6085eeaad1121e467d827be9f54`.
* Production revision: `global-it-erp-production-hr-0d22f23`, promoted from zero
  traffic to 100% after readiness and deployed-application checks. `HR_ENABLED=true`.
* Schema: `20261201_hr_staff_payroll` applied and verified; 19 InnoDB tables.
  Backup `1796070600000` was successful; binary logs and seven-day PITR verified.
* Existing Meta lead routing differs from the old checkout. The release uses a
  checked overlay on the pinned production shell so those live routes and their
  navigation remain intact. Unrelated local platform-admin edits were excluded.
* Job: `hr-leave-accrual`, institute 1 (Global IT Education), using the immutable
  release image and existing production database secret references.
* Scheduler: `hr-leave-accrual-daily`, `15 0 * * *`, `Asia/Kolkata`: **00:15 IST
  daily**, beginning December 2. The existing scheduler service account has
  `roles/run.invoker` on this new job. A manual scheduler trigger succeeded:
  execution `hr-leave-accrual-hz6kp`, exit 0; a dated `hr_job_runs` row was verified.
* Initial accrual processed **0 employees** because real employment profiles,
  establishment details and policy entries have not yet been entered. No DOB,
  joining dates, salaries, leave balances or payroll records were invented.
* Verification job `hr-release-verification-6hspg` passed against the production
  database. Public verification `hr-release-verification-qg8fh` confirmed admin
  portal/payroll HTTP 200, staff self-service 200, staff management denial 403,
  and unknown salary downloads 404. Anonymous HR access is 401. Health/login
  remain 200, private caching/TLS headers are present, and revision error logs
  were empty after promotion. Direct `run.app` URLs return frontend 404 for both
  old and new revisions; public checks used the real custom domain.
* Local regression suite: 62 passed, including disposable MySQL integration.

Release helpers are in `ops/hr_production_release.py`. The optional `job-configs
--public` mode embeds `scripts/verify_hr_public.py` into the verification job;
signing keys stay in the runtime and session cookies are never printed. The CLI
needed the Cloud Resource Manager API enabled to replace the job definitions.

Rollback target: `global-it-erp-production-ccba-retry-904331b`. Preserve HR tables:

```powershell
gcloud scheduler jobs pause hr-leave-accrual-daily --location=asia-south1 --project=global-it-edu-app
gcloud run services update-traffic global-it-erp-production --region=asia-south1 --project=global-it-edu-app --to-revisions=global-it-erp-production-ccba-retry-904331b=100
```

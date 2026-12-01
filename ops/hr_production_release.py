"""Scoped HR release inventory and Cloud SQL migration; never prints credentials."""
import argparse
import hashlib
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from ops.cashfree_production_release import cloud_json, gcloud, database_connection, service, PROJECT, REGION, INSTANCE
from db import MySQLConnectionWrapper
from services.hr_schema import migrate, statements, VERSION

RECORD = ROOT / 'scratch' / 'hr-module-review' / 'release'
TABLES = [m[1] for s in statements() if (m := re.match(r'CREATE TABLE IF NOT EXISTS (\w+)', s))]
SOURCE_FILES = ['app.py','config.py','requirements.txt','templates/includes/sidebar_master.html',
    'modules/hr/__init__.py','modules/hr/routes.py','services/hr.py','services/hr_pdf.py','services/hr_schema.py',
    'migrations/20261201_hr_staff_payroll.sql','migrations/20261201_hr_staff_payroll_down.sql',
    'scripts/manage_hr_schema.py','scripts/run_hr_jobs.py','scripts/verify_hr_release.py',
    'tests/test_hr_module.py','tests/test_hr_mysql.py','tests/mysql_fixture.py',
    'deploy/releases/Dockerfile.hr','deploy/releases/cloudbuild.hr.yaml']
SOURCE_FILES += ['templates/hr/'+p.name for p in (ROOT/'templates/hr').glob('*.html')]


def save(name, value):
    RECORD.mkdir(parents=True,exist_ok=True)
    (RECORD/name).write_text(json.dumps(value,indent=2,default=str),encoding='utf-8')


def inventory():
    live=service()
    save('service-before.json',live)
    template=live['spec']['template']
    container=template['spec']['containers'][0]
    backup=cloud_json('sql','instances','describe',INSTANCE,'--project='+PROJECT)['settings']['backupConfiguration']
    recent=cloud_json('sql','backups','list','--instance='+INSTANCE,'--project='+PROJECT,'--limit=3')
    report={'traffic':live['status']['traffic'],'image':container['image'],
            'runtime':template['spec']['serviceAccountName'],'backups':[{k:r.get(k) for k in ('id','status','endTime')} for r in recent],
            'pitr_days':backup.get('transactionLogRetentionDays'),'binary_logs':backup.get('binaryLogEnabled')}
    save('inventory.json',report)
    print(json.dumps(report,indent=2))


def schema_preflight():
    with database_connection() as raw:
        with raw.cursor() as cur:
            cur.execute('SELECT DATABASE() AS db,VERSION() AS version')
            database=cur.fetchone()
            cur.execute("SELECT TABLE_NAME,COLUMN_NAME,COLUMN_TYPE FROM information_schema.COLUMNS WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME IN ('users','branches','batches','institutes','tenant_attendance_holidays') ORDER BY TABLE_NAME,ORDINAL_POSITION")
            columns=cur.fetchall()
            cur.execute("SELECT TABLE_NAME FROM information_schema.TABLES WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME LIKE 'hr\\_%'")
            existing=cur.fetchall()
            cur.execute("SELECT ID,TIME,STATE FROM information_schema.PROCESSLIST WHERE COMMAND='Query' AND TIME>30 AND ID<>CONNECTION_ID()")
            blockers=cur.fetchall()
            cur.execute('SELECT id,name,status FROM institutes ORDER BY id')
            institutes=cur.fetchall()
        report={'database':database,'legacy_columns':columns,'existing_hr_tables':existing,'long_running_queries':blockers,'institutes':institutes}
        save('schema-before.json',report)
        print(json.dumps(report,indent=2,default=str))


def apply_migration():
    instance=cloud_json('sql','instances','describe',INSTANCE,'--project='+PROJECT)
    backup=instance['settings']['backupConfiguration']
    recent=cloud_json('sql','backups','list','--instance='+INSTANCE,'--project='+PROJECT,'--limit=3')
    if not backup.get('binaryLogEnabled') or backup.get('transactionLogRetentionDays',0)<7 or not any(r['status']=='SUCCESSFUL' for r in recent):
        raise RuntimeError('Backup/PITR preflight failed.')
    with database_connection() as raw:
        with raw.cursor() as cur:
            cur.execute("SELECT ID FROM information_schema.PROCESSLIST WHERE COMMAND='Query' AND TIME>30 AND ID<>CONNECTION_ID()")
            if cur.fetchall():
                raise RuntimeError('Long-running database queries require review before migration.')
            cur.execute("SET SESSION lock_wait_timeout=15")
            for table, required in [('users',{'id','institute_id'}),('branches',{'id','institute_id'}),('tenant_attendance_holidays',{'institute_id','holiday_date'})]:
                cur.execute('SELECT COLUMN_NAME FROM information_schema.COLUMNS WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME=%s',(table,))
                if not required.issubset({r['COLUMN_NAME'] for r in cur.fetchall()}):
                    raise RuntimeError('Required tenant schema is missing: '+table)
        migrate(MySQLConnectionWrapper(raw))
        with raw.cursor() as cur:
            cur.execute('SELECT version FROM hr_schema_versions WHERE version=%s',(VERSION,))
            version=cur.fetchone()
            counts={}
            for table in TABLES:
                cur.execute('SELECT COUNT(*) AS n FROM '+table)
                counts[table]=cur.fetchone()['n']
            cur.execute("SELECT COUNT(DISTINCT TABLE_NAME) AS n FROM information_schema.TABLES WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME LIKE 'hr\\_%' AND ENGINE='InnoDB'")
            engines=cur.fetchone()['n']
        report={'migration':version['version'],'tables':len(counts),'innodb_tables':engines,'row_counts':counts}
        save('migration-result.json',report)
        print(json.dumps(report,indent=2))


def context():
    target=RECORD/'context'
    if target.exists():
        raise RuntimeError('Release context already exists; use the recorded immutable context.')
    target.mkdir(parents=True)
    for name in SOURCE_FILES:
        output=target/name
        output.parent.mkdir(parents=True,exist_ok=True)
        shutil.copy2(ROOT/name,output)
    baseline={}
    for name in ('app.py','config.py','templates/includes/sidebar_master.html'):
        source=subprocess.check_output(['git','show','HEAD:'+name],cwd=ROOT).decode('utf-8').replace('\r\n','\n')
        baseline[name]=hashlib.sha256(source.encode()).hexdigest()
    (target/'baseline.json').write_text(json.dumps(baseline),encoding='utf-8')
    (target/'.dockerignore').write_text('**/__pycache__/\n**/*.pyc\n',encoding='utf-8')
    manifest={name:hashlib.sha256((target/name).read_bytes()).hexdigest() for name in SOURCE_FILES}
    save('source-manifest.json',manifest)
    print(json.dumps({'context':str(target),'source_files':len(manifest),'baseline':baseline},indent=2))


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action',choices=['inventory','schema-preflight','migrate','context'])
    args=parser.parse_args()
    {'inventory':inventory,'schema-preflight':schema_preflight,'migrate':apply_migration,'context':context}[args.action]()

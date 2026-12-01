"""Scoped HR release inventory and Cloud SQL migration; never prints credentials."""
import argparse
import base64
import difflib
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
    'deploy/releases/Dockerfile.hr','deploy/releases/cloudbuild.hr.yaml','deploy/releases/apply_hr_overlay.py']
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
    target=RECORD/'context-verified'
    if target.exists():
        raise RuntimeError('Release context already exists; use the recorded immutable context.')
    target.mkdir(parents=True)
    for name in SOURCE_FILES:
        output=target/name
        output.parent.mkdir(parents=True,exist_ok=True)
        shutil.copy2(ROOT/name,output)
    baseline={}
    for name in ('app.py','config.py','templates/includes/sidebar_master.html'):
        production=RECORD/'production-baseline'/name
        source=production.read_text(encoding='utf-8') if production.exists() else subprocess.check_output(['git','show','904331b:'+name],cwd=ROOT).decode('utf-8').replace('\r\n','\n')
        baseline[name]=hashlib.sha256(source.encode()).hexdigest()
    (target/'baseline.json').write_text(json.dumps(baseline),encoding='utf-8')
    (target/'.dockerignore').write_text('**/__pycache__/\n**/*.pyc\n',encoding='utf-8')
    manifest={name:hashlib.sha256((target/name).read_bytes()).hexdigest() for name in SOURCE_FILES}
    save('source-manifest.json',manifest)
    print(json.dumps({'context':str(target),'source_files':len(manifest),'baseline':baseline},indent=2))


def job_configs(image):
    if not image or '@sha256:' not in image:
        raise RuntimeError('Use the verified immutable image digest.')
    live=service()
    spec=live['spec']['template']['spec']
    env=spec['containers'][0]['env']
    minimal={'APP_ENV','DB_TYPE','DB_CONNECTION_MODE','MYSQL_HOST','MYSQL_PORT','MYSQL_USER','MYSQL_DB',
             'MYSQL_UNIX_SOCKET','MYSQL_PASSWORD','SECRET_KEY','CLOUD_SQL_CONNECTION_NAME',
             'CLOUD_SQL_ENABLE_IAM_AUTH','CLOUD_SQL_IAM_PRINCIPAL','CLOUD_SQL_IP_TYPE'}
    for name,script,full in [('hr-leave-accrual','scripts/run_hr_jobs.py',False),('hr-release-verification','scripts/verify_hr_release.py',True)]:
        annotations={'run.googleapis.com/cloudsql-instances':PROJECT+':'+REGION+':'+INSTANCE,
                     'run.googleapis.com/execution-environment':'gen2'}
        if full:
            source_annotations=live['spec']['template']['metadata']['annotations']
            for key in ('run.googleapis.com/network-interfaces','run.googleapis.com/vpc-access-egress'):
                if key in source_annotations:
                    annotations[key]=source_annotations[key]
        chosen=[r for r in env if full or r['name'] in minimal]
        chosen=[r for r in chosen if r['name']!='HR_ENABLED']+[{'name':'HR_ENABLED','value':'true'}]
        document={'apiVersion':'run.googleapis.com/v1','kind':'Job',
            'metadata':{'name':name,'namespace':live['metadata']['namespace'],
                        'labels':{'application':'attnandbilling','module':'hr'}},
            'spec':{'template':{'metadata':{'annotations':annotations},'spec':{'taskCount':1,'parallelism':1,
                'template':{'spec':{'serviceAccountName':spec['serviceAccountName'],'timeoutSeconds':'900',
                    'maxRetries':1 if not full else 0,'containers':[{'image':image,'command':['python'],
                    'args':[script,'--institute-id','1'],'env':chosen,
                    'resources':{'limits':{'cpu':'1','memory':'1Gi' if full else '512Mi'}}}]}}}}}}
        save(name+'.json',document)
    print('Prepared HR accrual and verification job definitions using production secret references.')


def inspect_baseline(build_id):
    output=gcloud('builds','log',build_id,'--project='+PROJECT,'--region='+REGION).stdout.decode('utf-8')
    extracted=[]
    for match in re.finditer(r'HR_BASELINE_FILE:([^:\s]+):([A-Za-z0-9+/=]+)',output):
        name=match[1]
        if name not in ('app.py','templates/includes/sidebar_master.html'):
            raise RuntimeError('Unexpected baseline file')
        source=base64.b64decode(match[2]).decode('utf-8').replace('\r\n','\n')
        path=RECORD/'production-baseline'/name
        path.parent.mkdir(parents=True,exist_ok=True)
        path.write_text(source,encoding='utf-8')
        previous=subprocess.check_output(['git','show','904331b:'+name],cwd=ROOT).decode('utf-8').replace('\r\n','\n')
        print(''.join(difflib.unified_diff(previous.splitlines(True),source.splitlines(True),fromfile='git/'+name,tofile='production/'+name)))
        extracted.append(name)
    if len(extracted)!=2:
        raise RuntimeError('Did not find exactly the two production baseline files')


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action',choices=['inventory','schema-preflight','migrate','context','job-configs','inspect-baseline'])
    parser.add_argument('--image')
    parser.add_argument('--build-id')
    args=parser.parse_args()
    if args.action=='job-configs':
        job_configs(args.image)
    elif args.action=='inspect-baseline':
        inspect_baseline(args.build_id)
    else:
        {'inventory':inventory,'schema-preflight':schema_preflight,'migrate':apply_migration,'context':context}[args.action]()

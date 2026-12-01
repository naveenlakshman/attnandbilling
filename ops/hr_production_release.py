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
import requests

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


def job_configs(image, public=False):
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
        arguments=['-c',(ROOT/'scripts/verify_hr_public.py').read_text(encoding='utf-8')] if full and public else [script,'--institute-id','1']
        document={'apiVersion':'run.googleapis.com/v1','kind':'Job',
            'metadata':{'name':name,'namespace':PROJECT,
                        'labels':{'application':'attnandbilling','module':'hr'}},
            'spec':{'template':{'metadata':{'annotations':annotations},'spec':{'taskCount':1,'parallelism':1,
                'template':{'spec':{'serviceAccountName':spec['serviceAccountName'],'timeoutSeconds':'900',
                    'maxRetries':1 if not full else 0,'containers':[{'image':image,'command':['python'],
                    'args':arguments,'env':chosen,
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


def verify_candidate():
    before=json.loads((RECORD/'service-before.json').read_text(encoding='utf-8'))
    live=service()
    save('service-candidate.json',live)
    old,new=before['spec']['template'],live['spec']['template']
    old_env={r['name']:r for r in old['spec']['containers'][0]['env']}
    new_env={r['name']:r for r in new['spec']['containers'][0]['env']}
    assert new_env.pop('HR_ENABLED')=={'name':'HR_ENABLED','value':'true'}
    assert old_env==new_env,'Unrelated environment or secret settings changed'
    for key in ('serviceAccountName','containerConcurrency','timeoutSeconds'):
        assert old['spec'][key]==new['spec'][key],key+' changed'
    assert old['spec']['containers'][0]['resources']==new['spec']['containers'][0]['resources']
    for key in ('run.googleapis.com/cloudsql-instances','run.googleapis.com/network-interfaces','run.googleapis.com/vpc-access-egress'):
        assert old['metadata']['annotations'][key]==new['metadata']['annotations'][key],key+' changed'
    traffic=[r for r in live['status']['traffic'] if r.get('percent',0)]
    expected=[r for r in before['status']['traffic'] if r.get('percent',0)]
    assert [(r['revisionName'],r['percent']) for r in traffic]==[(r['revisionName'],r['percent']) for r in expected]
    revision='global-it-erp-production-hr-0d22f23'
    assert live['status']['latestReadyRevisionName']==revision
    target=next(r['url'] for r in live['status']['traffic'] if r.get('tag')=='hr-0d22f23')
    checks={}
    response=requests.get(target+'/healthz',timeout=60,allow_redirects=False)
    if response.status_code==404:
        # This deployment is reached through its custom-domain frontend. Its
        # existing serving revision also rejects direct run.app requests.
        baseline_url=expected[0]['url']
        prior=requests.get(baseline_url+'/healthz',timeout=60,allow_redirects=False)
        assert prior.status_code==404,'Candidate routing differs from the serving baseline'
        execution=cloud_json('run','jobs','executions','describe','hr-release-verification-6hspg',
            '--project='+PROJECT,'--region='+REGION)
        assert execution['status'].get('succeededCount')==1,'Full deployed-app checks did not pass'
        checks['direct_run_app']={'candidate':404,'serving_baseline':404,'verification_job':'SUCCEEDED'}
        public=requests.get('https://www.globaliterp.com/healthz',timeout=60)
        assert public.status_code==200
        checks['serving_public_health']={'status':200}
    else:
        for path,expected_code in [('/healthz',200),('/login',200),('/hr/',401)]:
            response=requests.get(target+path,timeout=60,allow_redirects=False)
            assert response.status_code==expected_code,(path,response.status_code)
            checks[path]={'status':response.status_code,'https':response.url.startswith('https://')}
            if path=='/hr/':
                assert 'no-store' in response.headers.get('Cache-Control','')
    errors=cloud_json('logging','read','resource.type="cloud_run_revision" AND resource.labels.service_name="global-it-erp-production" AND resource.labels.revision_name="'+revision+'" AND severity>=ERROR','--project='+PROJECT,'--limit=20')
    save('candidate-errors.json',errors)
    assert not errors,'Candidate has error logs; inspect local release evidence before promotion'
    save('candidate-checks.json',checks)
    print(json.dumps({'revision':revision,'traffic_percent':0,'settings_preserved':True,'http_checks':checks,'error_logs':0},indent=2))


def verify_public():
    live=service()
    traffic=[r for r in live['status']['traffic'] if r.get('percent',0)]
    assert len(traffic)==1 and traffic[0]['percent']==100 and traffic[0]['revisionName']=='global-it-erp-production-hr-0d22f23'
    logs=cloud_json('logging','read','resource.type="cloud_run_job" AND resource.labels.job_name="hr-release-verification" AND textPayload:"PUBLIC_HR_CHECKS:"','--project='+PROJECT,'--limit=1')
    assert logs,'Public runtime verification has not completed'
    execution_name=logs[0]['labels']['run.googleapis.com/execution_name']
    execution=cloud_json('run','jobs','executions','describe',execution_name,'--project='+PROJECT,'--region='+REGION)
    assert execution['status'].get('succeededCount')==1,'Public runtime verification failed'
    runtime_checks=json.loads(logs[0]['textPayload'].split('PUBLIC_HR_CHECKS:',1)[1])
    assert runtime_checks=={'admin:/hr/':200,'admin:/hr/manage':200,'admin:/hr/salary/missing.pdf':404,
                           'staff:/hr/':200,'staff:/hr/manage':403,'staff:/hr/salary/missing.pdf':404}
    with database_connection() as raw:
        with raw.cursor() as cur:
            cur.execute("SELECT hostname FROM institute_domains WHERE institute_id=1 AND is_primary=1 AND status='active' LIMIT 1")
            domain=cur.fetchone()['hostname']
            cur.execute('SELECT institute_id,job_date,completed_at FROM hr_job_runs WHERE institute_id=1 ORDER BY job_date DESC LIMIT 1')
            job=cur.fetchone()
            cur.execute('SELECT COUNT(*) AS n FROM hr_employees WHERE institute_id=1')
            employee_count=cur.fetchone()['n']
    origin='https://'+domain
    report={'revision':traffic[0]['revisionName'],'traffic_percent':100,'checks':{},'runtime_checks':runtime_checks,
            'verification_execution':execution_name,'accrual_record':job,'employee_profiles':employee_count}
    def check(label,path,code):
        response=requests.get(origin+path+'?hr_release=0d22f23',timeout=60,allow_redirects=False)
        assert response.status_code==code,(label,response.status_code)
        if path.startswith('/hr/'):
            assert 'no-store' in response.headers.get('Cache-Control',''),label+' caching is unsafe'
        assert response.headers.get('Strict-Transport-Security'),label+' HTTPS protection missing'
        report['checks'][label]=response.status_code
    check('health','/healthz',200)
    check('login','/login',200)
    check('anonymous_hr_denied','/hr/',401)
    assert job,'Scheduled accrual has not recorded a successful database run'
    save('service-after.json',live)
    save('public-checks.json',report)
    print(json.dumps(report,indent=2,default=str))


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action',choices=['inventory','schema-preflight','migrate','context','job-configs','inspect-baseline','verify-candidate','verify-public'])
    parser.add_argument('--image')
    parser.add_argument('--build-id')
    parser.add_argument('--public',action='store_true',help='Prepare verification job to check the public HTTPS frontend')
    args=parser.parse_args()
    if args.action=='job-configs':
        job_configs(args.image,args.public)
    elif args.action=='inspect-baseline':
        inspect_baseline(args.build_id)
    else:
        {'inventory':inventory,'schema-preflight':schema_preflight,'migrate':apply_migration,'context':context,'verify-candidate':verify_candidate,'verify-public':verify_public}[args.action]()

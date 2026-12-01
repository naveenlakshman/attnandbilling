"""Read-only public admin/staff HR checks, executed inside the production job.

The signing key stays in the runtime; no cookies, secret values or personal
details are printed. No employees, attendance or payroll records are created.
"""
import json
import requests
from app import app
from db import get_conn

conn=get_conn()
domain=conn.execute("SELECT hostname FROM institute_domains WHERE institute_id=1 AND is_primary=1 AND status='active' LIMIT 1").fetchone()['hostname']
accounts=conn.execute("SELECT id,institute_id,full_name,username,role,branch_id,can_view_all_branches FROM users WHERE institute_id=1 AND is_active=1 AND COALESCE(platform_role,'')='' AND role IN ('admin','staff') ORDER BY id").fetchall()
conn.close()
origin='https://'+domain
serializer=app.session_interface.get_signing_serializer(app)
checks={}
for role in ('admin','staff'):
    account=next((dict(r) for r in accounts if r['role']==role),None)
    if not account:
        continue
    state={'user_id':account['id'],'institute_id':1,'role':role,'full_name':account['full_name'],
        'username':account['username'],'branch_id':account['branch_id'],'can_view_all_branches':account['can_view_all_branches'],
        'membership_role':'institute_admin' if role=='admin' else 'staff'}
    cookie=serializer.dumps(state)
    headers={'Cookie':app.config['SESSION_COOKIE_NAME']+'='+cookie}
    for path,expected in [('/hr/',200),('/hr/manage',200 if role=='admin' else 403),('/hr/salary/missing.pdf',404)]:
        response=requests.get(origin+path+'?hr_runtime_probe=0d22f23',headers=headers,allow_redirects=False,timeout=60)
        checks[role+':'+path]=response.status_code
        assert response.status_code==expected,(role,path,response.status_code)
        assert 'no-store' in response.headers.get('Cache-Control','')
print('PUBLIC_HR_CHECKS:'+json.dumps(checks))

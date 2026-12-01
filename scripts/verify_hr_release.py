"""Read-only production HR smoke checks using the deployed app and tenant DB."""
import argparse
from pathlib import Path
import sys
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))


def main(institute_id):
    # Import exactly the deployed application; do not create a second app.
    from app import app
    from db import get_conn
    from services.hr_schema import ready
    conn=get_conn()
    try:
        assert app.config['HR_ENABLED'], 'HR must be enabled'
        assert ready(conn), 'HR migration must be applied'
        domain=conn.execute('''SELECT hostname FROM institute_domains WHERE institute_id=? AND is_primary=1
            AND status='active' LIMIT 1''',(institute_id,)).fetchone()
        if not domain:
            raise RuntimeError('Verified primary tenant domain missing')
        account=conn.execute('''SELECT u.* FROM users u JOIN institute_memberships m
            ON m.user_id=u.id AND m.institute_id=u.institute_id AND m.is_active=1
            WHERE u.institute_id=? AND u.role='admin' AND u.is_active=1 LIMIT 1''',(institute_id,)).fetchone()
        if not account:
            raise RuntimeError('Active institute admin missing')
        account=dict(account)
    finally:
        conn.close()
    origin='https://'+domain['hostname']
    client=app.test_client()
    anonymous=client.get('/hr/',base_url=origin)
    assert anonymous.status_code==401, ('anonymous_hr',anonymous.status_code)
    with client.session_transaction(base_url=origin) as state:
        state.update(user_id=account['id'],institute_id=institute_id,role=account['role'],
                     full_name=account['full_name'],username=account['username'],branch_id=account['branch_id'],
                     can_view_all_branches=account['can_view_all_branches'],membership_role='institute_admin')
    for path,marker in [('/hr/',b'Salary slips'),('/hr/manage',b'Prepare salary slip')]:
        response=client.get(path,base_url=origin)
        assert response.status_code==200, (path,response.status_code)
        assert marker in response.data, path+' did not render HR content'
        assert 'no-store' in response.headers.get('Cache-Control',''), 'HR response must be private'
    assert client.get('/hr/salary/missing.pdf',base_url=origin).status_code==404
    with client.session_transaction(base_url=origin) as state:
        state['institute_id']=institute_id+1000000
    assert client.get('/hr/',base_url=origin).status_code==403, 'Tenant/session mismatch must fail closed'
    print('PASS: migration ready, HR enabled, anonymous denied, admin/staff portal templates, payroll view, private headers, unknown download and tenant mismatch.')


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--institute-id',required=True,type=int)
    main(parser.parse_args().institute_id)

"""Saved establishment visibility, editing and institute boundaries."""
from test_hr_module import connect, web, login


def establishment_data(branch_id=1, **changes):
    return {'branch_id':branch_id,'employer_name':'Saved Employer & Training',
        'address':'Building 12, College Road','employer_address':'Registered office address',
        'registration_number':'KA-12345','signatory':'Authorized Person','return_to':'manage',**changes}


def test_saved_record_is_listed_and_loaded_on_a_fresh_page(web):
    _,client=web
    login(client,1,role='admin')
    response=client.get('/hr/manage')
    assert response.status_code==200
    assert b'Saved establishments' in response.data
    assert b'Global IT Main' in response.data
    assert b'value="Global IT Education"' in response.data
    assert b'value="KA-TEST"' in response.data
    assert b'>Bengaluru</textarea>' in response.data
    assert b'value="1" selected' in response.data
    assert b'Foreign employer' not in response.data


def test_save_redirects_to_saved_branch_and_reloads_all_fields(web,connect):
    _,client=web
    login(client,1,role='admin')
    response=client.post('/hr/manage/establishment',data=establishment_data())
    assert response.status_code==303
    assert response.headers['Location'].endswith('?establishment_branch_id=1#establishment-details')
    response=client.get(response.headers['Location'])
    assert b'Saved successfully.' in response.data
    assert b'value="Saved Employer &amp; Training"' in response.data
    assert b'>Building 12, College Road</textarea>' in response.data
    assert b'>Registered office address</textarea>' in response.data
    assert b'value="KA-12345"' in response.data
    assert b'value="Authorized Person"' in response.data
    conn=connect()
    assert conn.execute('SELECT COUNT(*) FROM hr_establishments WHERE institute_id=7 AND branch_id=1').fetchone()[0]==1


def test_multiple_branches_have_separate_editable_records(web,connect):
    _,client=web
    conn=connect()
    conn.execute("INSERT INTO branches VALUES (3,7,'Second Branch','Second Address',1)")
    conn.commit()
    login(client,1,role='admin')
    empty=client.get('/hr/manage?establishment_branch_id=3')
    assert empty.status_code==200 and b'Add establishment details: Second Branch' in empty.data
    assert b'name="employer_name" type="text" value=""' in empty.data
    response=client.post('/hr/manage/establishment',data=establishment_data(3,employer_name='Second Legal Employer'),follow_redirects=True)
    assert response.status_code==200
    assert b'value="Second Legal Employer"' in response.data
    first=client.get('/hr/manage?establishment_branch_id=1')
    assert b'value="Global IT Education"' in first.data
    assert b'value="Second Legal Employer"' not in first.data
    assert conn.execute('SELECT COUNT(*) FROM hr_establishments WHERE institute_id=7').fetchone()[0]==2


def test_foreign_branch_get_and_post_do_not_expose_or_overwrite_records(web,connect):
    _,client=web
    login(client,1,role='admin')
    assert client.get('/hr/manage?establishment_branch_id=2').status_code==404
    assert client.get('/hr/manage?establishment_branch_id=not-a-number').status_code==400
    response=client.post('/hr/manage/establishment',data=establishment_data(2),follow_redirects=True)
    assert response.status_code==200 and b'Branch not found.' in response.data
    assert b'Foreign employer' not in response.data
    conn=connect()
    assert conn.execute('SELECT employer_name FROM hr_establishments WHERE institute_id=16 AND branch_id=2').fetchone()[0]=='Foreign employer'


def test_staff_without_hr_management_cannot_read_or_write_details(web):
    _,client=web
    login(client,10)
    assert client.get('/hr/manage?establishment_branch_id=1').status_code==403
    assert client.post('/hr/manage/establishment',data=establishment_data()).status_code==403


def test_stored_text_is_escaped_and_invalid_update_preserves_the_saved_record(web):
    _,client=web
    login(client,1,role='admin')
    payload=establishment_data(employer_name='<script>unsafe</script>',address='</textarea><script>unsafe</script>')
    response=client.post('/hr/manage/establishment',data=payload,follow_redirects=True)
    assert b'<script>unsafe</script>' not in response.data
    assert b'&lt;script&gt;unsafe&lt;/script&gt;' in response.data
    response=client.post('/hr/manage/establishment',data=establishment_data(employer_name=''),follow_redirects=True)
    assert b'Employer is required' in response.data
    assert b'Saved successfully.' not in response.data
    assert b'&lt;script&gt;unsafe&lt;/script&gt;' in response.data

import base64
from datetime import timedelta
import json
import pytest

from fit_model.engine import InputError, timestamp
from fit_model.workflow import Workflow
from tests.test_intake import ADMIN, NOW, UNTIL, worker_data, task_data, setup, submit, approve, admit


@pytest.fixture
def w(tmp_path):
    return Workflow(tmp_path/'profiles.sqlite3', clock=lambda:timestamp(NOW))


def save(w, data, **kwargs):
    return w.submit_intake(dict(request_id='profile', data=data, **kwargs), ADMIN, 'WORKER')


@pytest.mark.parametrize('phone', ['123', '1380013800', '138001380000', 'abcdefghijk', '12800138000', '１３８００１３８０００'])
def test_invalid_phone_rejected_on_server(w, phone):
    data=worker_data();data['phone']=phone
    with pytest.raises(InputError, match='11 位'):save(w,data)
    assert w.inspect(ADMIN)['intake']==[]


@pytest.mark.parametrize('field', ['gender','base_location','languages','personality','habits','experience_years'])
def test_missing_profile_fields_rejected(w, field):
    data=worker_data();del data[field]
    with pytest.raises(InputError):save(w,data)


def test_registration_without_photos_or_schedule_and_unverified_traits(w):
    data=worker_data();data.pop('availability');data['qualification']=None
    registered=save(w,data);setup(w);approve(w,registered)
    state=w.inspect(ADMIN)
    assert state['snapshot']['workers'][registered['entity_id']]['availability']==[]
    assert state['intake'][0]['worker_evidence']['traits']=={}
    assert state['intake'][0]['data']['personality']==data['personality']
    assert state['intake'][0]['data']['certificate_photos']==[]


def test_institution_and_emergency_contact_validation(w):
    data=worker_data();data['address_type']='INSTITUTION'
    with pytest.raises(InputError, match='机构名称'):save(w,data)
    data['organization']='测试疗养院';data['emergency_name']='测试联系人'
    with pytest.raises(InputError, match='一起填写'):save(w,data)
    data['emergency_phone']='12345678901'
    with pytest.raises(InputError, match='紧急联系人电话'):save(w,data)
    data['emergency_phone']='13900139000'
    assert save(w,data)['data']['organization']=='测试疗养院'


def test_photo_storage_history_and_restart(w):
    content=base64.b64decode('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+/p9sAAAAASUVORK5CYII=')
    p=dict(request_id='photo',name='测试证书.png',content=base64.b64encode(content).decode())
    photo=w.upload_certificate(p,ADMIN)
    assert w.upload_certificate(p,ADMIN)==photo
    data=worker_data();data['certificate_photos']=[photo]
    original=save(w,data)
    changed=dict(data,personality='愿意倾听',certificate_photos=[])
    edited=w.submit_intake(dict(request_id='edit',submission_id=original['submission_id'],expected_version=1,data=changed),ADMIN,'WORKER')
    restored=Workflow(w.path,clock=lambda:timestamp(NOW))
    assert restored.certificate(photo['id'],ADMIN)==(content,'image/png')
    history=restored.profile_history(original['submission_id'],ADMIN)
    assert [r['version'] for r in history]==[2,1]
    assert history[1]['data']['certificate_photos'][0]['id']==photo['id']
    assert edited['entity_id']==original['entity_id']
    assert 'content' not in json.dumps(restored.inspect(ADMIN))
    with pytest.raises(InputError):
        w.submit_intake(dict(request_id='stale',submission_id=original['submission_id'],expected_version=1,data=data),ADMIN,'WORKER')


@pytest.mark.parametrize('content', [b'<svg><script>alert(1)</script></svg>', b'not-an-image', b'\xff\xd8\xff'+b'x'*1_000_000], ids=['svg','invalid','oversized'])
def test_invalid_or_oversized_photo_rejected(w, content):
    with pytest.raises(InputError):w.upload_certificate(dict(request_id='bad',name='photo.jpg',content=base64.b64encode(content).decode()),ADMIN)


def test_nonexistent_attachment_is_rejected(w):
    data=worker_data();data['certificate_photos']=[dict(id='a'*64,name='missing.png')]
    with pytest.raises(InputError, match='不存在'):save(w,data)
    assert w.inspect(ADMIN)['intake']==[]


def test_approved_profile_edit_keeps_snapshot_until_review(w):
    setup(w);r=submit(w);approved=approve(w,r);t=submit(w,'TASK','task');approve(w,t);admit(w,t,r)
    before=w.inspect(ADMIN)['snapshot']
    data=dict(worker_data(),name='更正后的姓名',personality='温和，愿意倾听')
    edited=w.submit_intake(dict(request_id='edit',submission_id=r['submission_id'],expected_version=approved['version'],data=data),ADMIN,'WORKER')
    assert w.inspect(ADMIN)['snapshot']==before
    assert edited['worker_evidence']['name']==r['data']['name']
    approve(w,edited,request_id='reapprove')
    state=w.inspect(ADMIN)
    assert state['snapshot']['workers'][r['entity_id']]['name']==data['name']
    task=state['snapshot']['tasks'][0]
    assert task['expected_worker_ids']==[r['entity_id']]
    assert len(task['fit_input']['workers'])==1 and task['fit_input']['workers'][0]['admission']=={}
    assert task['fit_input']['workers'][0]['traits']=={}


def test_old_database_profile_migrated_without_overwrite(w):
    old=dict(submission_id='old',entity_id='W-old',kind='WORKER',status='PENDING',version=1,data={'name':'旧护理员'},reviews=[],updated_at=NOW)
    with w.connect() as db:db.execute('INSERT INTO intake_submissions VALUES(?,?,?,?)',('old','WORKER','PENDING',json.dumps(old)))
    restored=Workflow(w.path,clock=lambda:timestamp(NOW))
    assert restored.profile_history('old',ADMIN)==[old]
    assert restored.inspect(ADMIN)['intake']==[old]


@pytest.mark.parametrize('started',[False,True],ids=['committed','started-late'])
def test_profile_reapproval_does_not_change_committed_worker(w, started):
    setup(w);r=submit(w);approved=approve(w,r)
    t=w.submit_intake(dict(request_id='task',data=dict(task_data(),end='2026-10-28T12:00:00+08:00')),ADMIN,'TASK')
    approve(w,t);admit(w,t,r)
    w.set_travel(dict(request_id='route',expected_revision=w.inspect(ADMIN)['revision'],**{'from':'测试站','to':'测试住所'},minutes=20,both=True,verified=True,evidence_ref='TEST_ROUTE'),ADMIN)
    plan=w.plan(dict(request_id='plan'),ADMIN)
    assert len(plan['assignments'])==1
    for kind,person in [('ELDER',t['elder_id']),('WORKER',r['entity_id'])]:
        w.confirm(dict(request_id='confirm-'+kind,proposal_id=plan['proposal_id'],proposal_version=1,task_id=t['entity_id'],kind=kind,person_id=person,mode='SELF',decision='ACCEPT',evidence_ref='TEST',valid_until=plan['expires_at']),ADMIN)
    w.commit(dict(commit_key='commit',proposal_id=plan['proposal_id'],proposal_version=1),ADMIN)
    another=w.submit_intake(dict(request_id='another-task',data=dict(task_data(),
        start='2026-10-28T13:00:00+08:00',end='2026-10-28T14:00:00+08:00')),ADMIN,'TASK')
    approve(w,another)
    assignment,=w.inspect(ADMIN)['assignments']
    data=dict(worker_data(),habits='作息规律，服务前核对用品')
    until=assignment['end'] if started else UNTIL
    if started:
        arrived=timestamp(assignment['start'])+timedelta(minutes=15)
        data['availability']=[dict(start=arrived.isoformat(),end=until)]
    edited=w.submit_intake(dict(request_id='edit',submission_id=r['submission_id'],expected_version=approved['version'],data=data),ADMIN,'WORKER')
    if started:
        w.clock=lambda:arrived
        w.event(dict(event_id='late-start',assignment_id=assignment['assignment_id'],expected_version=0,
            type='START',occurred_at=arrived.isoformat(),actual_roles=assignment['roles'],
            actual_supervision=assignment['supervision']),ADMIN)
    before=w.inspect(ADMIN)
    with pytest.raises(InputError,match='正式安排'):approve(w,edited,request_id='reapprove')
    assert w.inspect(ADMIN)==before
    approved_edit=approve(w,edited,request_id='reapprove',route_affected_for_review=True,valid_until=until)
    impact,=approved_edit['reviews'][-1]['affected_assignments']
    assert impact['task_id']==t['entity_id']
    assert impact['availability_conflict'] is started
    assert impact['qualification_expires_before_end'] is started
    if started:
        assert impact['actual_start']==arrived.isoformat()
        assert timestamp(impact['expected_actual_end'])==timestamp(assignment['end'])+timedelta(minutes=15)
    w._process_personnel_jobs()
    state=w.inspect(ADMIN)
    assert state['assignments']==before['assignments']
    person=next(p for p in state['personnel'] if p['worker_id']==r['entity_id'])
    assert person['affected_assignments']==[impact]
    job=next(j for j in person['recomputations'] if j['reason']=='PROFILE_UPDATE')
    assert set(job['runs'])=={another['entity_id']}
    w.clock=lambda:timestamp(until)
    w._process_personnel_jobs()
    expired=w.inspect(ADMIN)
    assert expired['personnel'][0]['qualification_status']=='EXPIRED'
    assert expired['assignments']==before['assignments']
    assert any(o['body'].get('worker_id')==r['entity_id'] and o['kind']=='NOTICE' for o in expired['outbox'])

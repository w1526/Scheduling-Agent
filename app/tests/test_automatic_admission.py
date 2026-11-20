"""Reviewed skills qualify ordinary candidates, never substitute for consent."""
import json
from copy import deepcopy
import pytest

from fit_model.engine import evaluate, timestamp
from fit_model.workflow import Workflow
from tests.test_intake import ADMIN, NOW, START, UNTIL, w, setup, submit, approve, admit, worker_data


def ready(w, **requirements):
    setup(w); worker=submit(w); task=submit(w,'TASK','task')
    approved=approve(w,worker); approve(w,task,**requirements)
    return worker,task,approved


def result(w, task):
    return w.recompute(dict(task_id=task['entity_id']),ADMIN)['result']['roles'][0]


def test_skills_are_reused_without_creating_consent(w):
    worker,task,_=ready(w)
    candidate=result(w,task)['independent'][0]
    assert candidate['confirmation_required'] is True
    assert candidate['evidence_refs']==['TEST_REVIEW']
    assert set(candidate['admission_evidence_versions'])=={'authorization','capabilities:LIFE_CARE'}
    state=w.inspect(ADMIN)
    assert state['confirmations']==[]
    assert state['snapshot']['tasks'][0]['fit_input']['workers'][0]['admission']=={}


def test_missing_skill_is_not_inferred(w):
    worker,task,_=ready(w)
    data=worker_data();data['skills']=['COMPANIONSHIP']
    old=next(r for r in w.inspect(ADMIN)['intake'] if r['entity_id']==worker['entity_id'])
    edited=w.submit_intake(dict(request_id='edit',submission_id=old['submission_id'],expected_version=old['version'],data=data),ADMIN,'WORKER')
    approve(w,edited,request_id='approve-edit')
    assert result(w,task)['blocked'][0]['reason_codes']==['CAPABILITIES:LIFE_CARE:NOT_MET']


def test_special_qualification_requires_specific_evidence(w):
    worker,task,_=ready(w,professional_requirements=['特殊护理资质'])
    assert result(w,task)['pending'][0]['reason_codes']==['PROFESSIONAL:特殊护理资质:UNVERIFIED']
    admit(w,task,worker)
    assert len(result(w,task)['independent'])==1
    facts=w.inspect(ADMIN)['snapshot']['tasks'][0]['fit_input']['workers'][0]['admission']['care']
    assert 'elder_acceptance' not in facts and 'willingness' not in facts


def test_profile_expiry_and_unknown_profile_remain_pending(w):
    _,task,_=ready(w)
    data=w.inspect(ADMIN)['snapshot']['tasks'][0]['fit_input']
    for change in ('missing','expired','during-service','wrong-person'):
        sample=deepcopy(data);person=sample['workers'][0]
        if change=='missing':person.pop('reviewed_profile')
        elif change=='expired':person['reviewed_profile']['valid_until']=NOW
        elif change=='during-service':person['reviewed_profile']['valid_until']=START
        else:person['reviewed_profile']['worker_id']='someone-else'
        assert len(evaluate(sample)['roles'][0]['pending'])==1,change


def test_explicit_block_survives_profile_review(w):
    worker,task,approved=ready(w);admit(w,task,worker,decision='BLOCK')
    assert len(result(w,task)['blocked'])==1
    edited=w.submit_intake(dict(request_id='edit',submission_id=worker['submission_id'],expected_version=approved['version'],data=worker_data()),ADMIN,'WORKER')
    approve(w,edited,request_id='approve-edit')
    assert result(w,task)['blocked'][0]['reason_codes']==['AUTHORIZATION_NOT_PERMITTED']


def test_refusals_and_protective_restrictions_still_block(w):
    _,task,_=ready(w)
    data=w.inspect(ADMIN)['snapshot']['tasks'][0]['fit_input']
    for name,value in [('willingness',False),('elder_acceptance',False),('protection',True)]:
        sample=deepcopy(data);person=sample['workers'][0]
        record=dict(person['reviewed_profile'],value=value,task_id=task['entity_id'],plan_version=1,role_id='care')
        person['admission']={'care':{name:record}}
        assert name.upper()+'_BLOCKED' in evaluate(sample)['roles'][0]['blocked'][0]['reason_codes']


@pytest.mark.parametrize('kind',['ELDER','WORKER'])
def test_decline_of_automatic_candidate_blocks_future_proposals(w,kind):
    worker,task,_=ready(w)
    w.set_travel(dict(request_id='route',expected_revision=w.inspect(ADMIN)['revision'],
        **{'from':'测试站','to':'测试住所'},minutes=20,both=True,verified=True,evidence_ref='TEST_ROUTE'),ADMIN)
    plan=w.plan(dict(request_id='plan'),ADMIN)
    assert len(plan['assignments'])==1
    w.confirm(dict(request_id='decline',proposal_id=plan['proposal_id'],proposal_version=1,
        task_id=task['entity_id'],kind=kind,person_id=task['elder_id'] if kind=='ELDER' else worker['entity_id'],
        mode='SELF',decision='DECLINE',evidence_ref='TEST_DECLINE',valid_until=plan['expires_at']),ADMIN)
    assert len(result(w,task)['blocked'])==1
    assert w.plan(dict(request_id='new-plan'),ADMIN)['assignments']==[]


def test_existing_approved_records_upgrade_once_without_re_review(w):
    worker,task,_=ready(w)
    with w.connect() as db:
        row=db.execute('SELECT snapshot FROM workflow_state').fetchone();snapshot=json.loads(row[0])
        snapshot['tasks'][0]['fit_input']['task'].pop('admission_policy')
        snapshot['tasks'][0]['fit_input']['workers'][0].pop('reviewed_profile')
        db.execute('UPDATE workflow_state SET snapshot=?',(json.dumps(snapshot),))
        # Simulate pre-upgrade approved profile history.
        for row in db.execute('SELECT submission_id,version,body FROM worker_profile_versions').fetchall():
            record=json.loads(row['body']);record.get('worker_evidence',{}).pop('reviewed_profile',None)
            db.execute('UPDATE worker_profile_versions SET body=? WHERE submission_id=? AND version=?',(json.dumps(record),row['submission_id'],row['version']))
    before=w.inspect(ADMIN)
    restored=Workflow(w.path,clock=lambda:timestamp(NOW))
    after=restored.inspect(ADMIN)
    assert after['revision']==before['revision']+1
    assert after['intake']==before['intake'] and after['confirmations']==[]
    assert len(result(restored,task)['independent'])==1
    assert Workflow(w.path,clock=lambda:timestamp(NOW)).inspect(ADMIN)==after

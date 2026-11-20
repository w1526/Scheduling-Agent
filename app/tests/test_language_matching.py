"""Reviewed communication language is reusable evidence, independent of credentials."""
from copy import deepcopy
import json

import pytest

from fit_model.engine import InputError,evaluate,timestamp
from fit_model.languages import basic_language,normalize_language
from fit_model.workflow import Workflow
from tests.test_intake import ADMIN,NOW,START,UNTIL,w,setup,submit,approve,worker_data


def ready(w,**requirements):
    setup(w);worker=submit(w);approved=approve(w,worker);task=submit(w,'TASK','task');approve(w,task,**requirements)
    return worker,approved,task


def group(w,task):
    return w.recompute({'task_id':task['entity_id']},ADMIN)['result']['roles'][0]


def test_reviewed_language_matches_without_new_task_review_or_consent(w):
    worker,_,task=ready(w,language_requirements=['普通话'])
    result=group(w,task)
    candidate=result['independent'][0]
    assert result['requirements']['language_requirements']==['普通话']
    assert result['requirements']['professional_requirements']==[]
    assert candidate['confirmation_required'] is True
    assert candidate['admission_evidence_versions']['language:普通话']['evidence_ref']=='TEST_REVIEW'
    assert '沟通语言（普通话）' in candidate['explanation']
    assert w.inspect(ADMIN)['confirmations']==[]


def test_bare_language_in_legacy_professional_field_is_routed_to_communication(w):
    _,_,task=ready(w,professional_requirements=['普通话'])
    role=group(w,task)
    assert role['requirements']['professional_requirements']==[]
    assert role['requirements']['language_requirements']==['普通话']
    assert len(role['independent'])==1


def test_language_and_real_certificate_requirements_are_checked_separately(w):
    _,_,task=ready(w,professional_requirements=['普通话','普通话一级甲等','特殊护理资格'])
    result=group(w,task)
    assert result['requirements']['language_requirements']==['普通话']
    assert result['pending'][0]['reason_codes']==['PROFESSIONAL:普通话一级甲等:UNVERIFIED','PROFESSIONAL:特殊护理资格:UNVERIFIED']


def test_missing_language_is_unknown_not_an_invented_negative(w):
    _,_,task=ready(w,language_requirements=['粤语'])
    result=group(w,task)
    assert len(result['pending'])==1 and not result['blocked']
    assert result['pending'][0]['reason_codes']==['LANGUAGE:粤语:UNVERIFIED']


@pytest.mark.parametrize('change',['missing','self-reported','expired','wrong-person','expires-during-service'])
def test_language_needs_valid_review_evidence_for_this_person_and_service_window(w,change):
    _,_,task=ready(w,language_requirements=['普通话'])
    sample=deepcopy(w.inspect(ADMIN)['snapshot']['tasks'][0]['fit_input'])
    language=sample['workers'][0]['language_evidence']
    if change=='missing':
        sample['workers'][0].pop('language_evidence');sample['workers'][0]['languages']=['普通话']
    elif change=='self-reported':language['status']='SELF_REPORTED'
    elif change=='expired':language['valid_until']=NOW
    elif change=='wrong-person':language['worker_id']='OTHER'
    else:language['valid_until']=START
    result=evaluate(sample)['roles'][0]
    assert len(result['pending'])==1 and result['pending'][0]['reason_codes']==['LANGUAGE:普通话:UNVERIFIED']


def test_explicit_language_restriction_is_not_overwritten_by_profile(w):
    worker,approved,task=ready(w,language_requirements=['普通话'])
    with w.connect() as db:
        snapshot=json.loads(db.execute('SELECT snapshot FROM workflow_state').fetchone()[0])
        person=snapshot['tasks'][0]['fit_input']['workers'][0]
        person['admission']={'care':{'language':dict(普通话=dict(person['language_evidence'],value=False,task_id=task['entity_id'],plan_version=1,role_id='care'))}}
        db.execute('UPDATE workflow_state SET snapshot=?',(json.dumps(snapshot),))
    changed=w.submit_intake(dict(request_id='edit',submission_id=worker['submission_id'],expected_version=approved['version'],data=worker_data()),ADMIN,'WORKER')
    approve(w,changed,request_id='reapprove')
    assert group(w,task)['blocked'][0]['reason_codes']==['LANGUAGE:普通话:NOT_MET']


def test_pending_profile_edit_cannot_replace_last_approved_language(w):
    worker,approved,task=ready(w,language_requirements=['普通话'])
    edited=w.submit_intake(dict(request_id='edit',submission_id=worker['submission_id'],expected_version=approved['version'],data=dict(worker_data(),languages=['粤语'])),ADMIN,'WORKER')
    assert len(group(w,task)['independent'])==1
    approve(w,edited,request_id='reapprove')
    assert group(w,task)['pending'][0]['reason_codes']==['LANGUAGE:普通话:UNVERIFIED']


def test_language_must_remain_valid_through_end_and_scheduler_enforces_it(w):
    _,_,task=ready(w,language_requirements=['普通话'])
    w.set_travel(dict(request_id='route',expected_revision=w.inspect(ADMIN)['revision'],**{'from':'测试站','to':'测试住所'},minutes=20,both=True,verified=True,evidence_ref='TEST_ROUTE'),ADMIN)
    assert len(w.plan({'request_id':'good'},ADMIN)['assignments'])==1
    with w.connect() as db:
        snapshot=json.loads(db.execute('SELECT snapshot FROM workflow_state').fetchone()[0])
        snapshot['tasks'][0]['fit_input']['workers'][0]['language_evidence']['valid_until']=START
        db.execute('UPDATE workflow_state SET snapshot=?',(json.dumps(snapshot),))
    assert w.plan({'request_id':'bad'},ADMIN)['assignments']==[]


def simulate_old_language_gap(w,task):
    with w.connect() as db:
        snapshot=json.loads(db.execute('SELECT snapshot FROM workflow_state').fetchone()[0])
        for person in snapshot['workers'].values():person.pop('language_evidence',None)
        for entry in snapshot['tasks']:
            for person in entry['fit_input']['workers']:person.pop('language_evidence',None)
            role=entry['fit_input']['task']['roles'][0]
            if entry['fit_input']['task']['task_id']==task['entity_id']:
                role.pop('language_requirements',None);role['professional_requirements']=['普通话','特殊护理资格']
        db.execute('UPDATE workflow_state SET snapshot=?',(json.dumps(snapshot),))
        # Retain untouched historical form data, but remove the new derived cache.
        for row in db.execute('SELECT submission_id,version,body FROM worker_profile_versions').fetchall():
            record=json.loads(row['body']);record.get('worker_evidence',{}).pop('language_evidence',None)
            db.execute('UPDATE worker_profile_versions SET body=? WHERE submission_id=? AND version=?',(json.dumps(record),row['submission_id'],row['version']))


def test_approved_old_records_migrate_once_without_re_review_or_consent(w):
    _,_,task=ready(w)
    simulate_old_language_gap(w,task)
    before=w.inspect(ADMIN)
    restored=Workflow(w.path,clock=lambda:timestamp(NOW))
    after=restored.inspect(ADMIN)
    assert after['revision']==before['revision']+1 and after['intake']==before['intake']
    role=group(restored,task)
    assert role['requirements']['language_requirements']==['普通话']
    assert role['requirements']['professional_requirements']==['特殊护理资格']
    assert role['pending'][0]['reason_codes']==['PROFESSIONAL:特殊护理资格:UNVERIFIED']
    assert after['confirmations']==before['confirmations']==[]
    assert Workflow(w.path,clock=lambda:timestamp(NOW)).inspect(ADMIN)==after


def test_upgrade_uses_approved_history_not_pending_language_text(w):
    worker,approved,task=ready(w)
    w.submit_intake(dict(request_id='pending-change',submission_id=worker['submission_id'],expected_version=approved['version'],data=dict(worker_data(),languages=['粤语'])),ADMIN,'WORKER')
    simulate_old_language_gap(w,task)
    restored=Workflow(w.path,clock=lambda:timestamp(NOW))
    language=restored.inspect(ADMIN)['snapshot']['tasks'][0]['fit_input']['workers'][0]['language_evidence']
    assert language['values']==['普通话'] and language['source_profile_version']==approved['version']


def test_old_explicit_professional_rejection_survives_language_reclassification(w):
    _,_,task=ready(w)
    simulate_old_language_gap(w,task)
    with w.connect() as db:
        snapshot=json.loads(db.execute('SELECT snapshot FROM workflow_state').fetchone()[0])
        person=snapshot['tasks'][0]['fit_input']['workers'][0]
        person['admission']={'care':{'professional':{'普通话':dict(person['reviewed_profile'],value=False,task_id=task['entity_id'],plan_version=1,role_id='care')}}}
        db.execute('UPDATE workflow_state SET snapshot=?',(json.dumps(snapshot),))
    restored=Workflow(w.path,clock=lambda:timestamp(NOW))
    assert 'LANGUAGE:普通话:NOT_MET' in group(restored,task)['blocked'][0]['reason_codes']


def test_new_task_reuses_language_migrated_before_first_task(w):
    setup(w);worker=submit(w);approve(w,worker)
    with w.connect() as db:
        snapshot=json.loads(db.execute('SELECT snapshot FROM workflow_state').fetchone()[0])
        snapshot['workers'][worker['entity_id']].pop('language_evidence')
        db.execute('UPDATE workflow_state SET snapshot=?',(json.dumps(snapshot),))
        for row in db.execute("SELECT id,body FROM intake_submissions WHERE kind='WORKER'").fetchall():
            record=json.loads(row['body']);record['worker_evidence'].pop('language_evidence')
            db.execute('UPDATE intake_submissions SET body=? WHERE id=?',(json.dumps(record),row['id']))
    restored=Workflow(w.path,clock=lambda:timestamp(NOW))
    task=submit(restored,'TASK','task');approve(restored,task,language_requirements=['普通话'])
    assert len(group(restored,task)['independent'])==1


@pytest.mark.parametrize('alias',['国语','普通話','Mandarin',' mandarin '])
def test_basic_aliases_are_equivalent(w,alias):
    _,_,task=ready(w,language_requirements=[alias])
    assert len(group(w,task)['independent'])==1


@pytest.mark.parametrize('text',['普通话一级甲等','不会普通话','只能听懂普通话','中文','汉语'])
def test_basic_normalization_does_not_infer_credentials_negation_or_dialect(text):
    assert basic_language(text) is None
    assert normalize_language(text)==text


def test_credentials_cannot_be_smuggled_into_basic_language_field(w):
    setup(w);worker=submit(w);approve(w,worker);task=submit(w,'TASK','task')
    with pytest.raises(InputError,match='语言等级或证书要求'):approve(w,task,language_requirements=['普通话一级甲等'])


def test_multiple_language_requirements_all_need_evidence(w):
    _,_,task=ready(w,language_requirements=['普通话','粤语'])
    assert group(w,task)['pending'][0]['reason_codes']==['LANGUAGE:粤语:UNVERIFIED']


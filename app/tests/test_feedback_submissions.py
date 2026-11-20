"""Acceptance for raw intake, identity scope, verification, and publication."""

from http.server import ThreadingHTTPServer
from datetime import timedelta
import json
from threading import Thread
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

import pytest

from fit_model.engine import InputError, historical_scores, timestamp
from fit_model.server import handler
from fit_model.workflow import Workflow, WorkflowError
from tests.test_completion import ADMIN, finish, prepare, reply
from tests.ui_coordination_server import prepare_feedback_ui


def test_raw_feedback_requires_explicit_verification_and_publication(tmp_path):
    env = prepare(tmp_path)
    workflow, clock, nurse, stranger, _ = env
    service = finish(env)
    initial = workflow.inspect(ADMIN)['feedback']
    assert initial == dict(receipts=[], evidence=[], fulfillment=[])
    payload = dict(request_id='feedback', expected_version=service['version'],
                   service_id=service['service_id'], worker_id=nurse['worker_id'],
                   source='WORKER', question_version='1', answer='SKIPPED')
    with pytest.raises(WorkflowError, match='本人反馈'):
        workflow.submit_service_feedback(payload, stranger['id'])
    receipt = workflow.submit_service_feedback(payload, nurse['id'])
    assert receipt['review_state'] == 'PENDING_REVIEW' and receipt['channel'] == 'ONLINE'
    assert workflow.submit_service_feedback(payload, nurse['id']) == receipt
    review = dict(request_id='verify', feedback_id=receipt['id'], expected_version=1,
                  decision='VERIFY', identity_verified=True, basis='核实护工主动选择跳过')
    with pytest.raises(WorkflowError, match='授权|permission'):
        workflow.review_service_feedback(review, nurse['id'])
    with pytest.raises(InputError, match='完工核查'):
        workflow.review_service_feedback(review, ADMIN)
    assert workflow.inspect(ADMIN)['feedback']['evidence'] == []

    workflow.complete_service(reply(service, clock), ADMIN)
    verified = workflow.review_service_feedback(review, ADMIN)
    assert verified['version'] == 2 and verified['evidence_version'] == 1
    assert workflow.review_service_feedback(review, ADMIN) == verified
    with pytest.raises(WorkflowError, match='已核查'):
        workflow.review_service_feedback(dict(review, request_id='verify-again'), ADMIN)
    evidence, = workflow.inspect(ADMIN)['feedback']['evidence']
    assert not evidence['published'] and evidence['answer'] == 'SKIPPED'
    assert evidence['feedback_submission_id'] == receipt['id']
    assert evidence['verification_basis'] == review['basis']
    workflow.publish(dict(request_id='publish'), ADMIN)
    assert workflow.inspect(ADMIN)['feedback']['evidence'][0]['published']


def test_staff_elders_answer_takes_effect_on_save_and_can_be_corrected(tmp_path):
    env = prepare(tmp_path)
    workflow, clock, nurse, _, _ = env
    service = finish(env)
    payload = dict(request_id='staff-answer', expected_version=service['version'],
                   service_id=service['service_id'], worker_id=nurse['worker_id'],
                   source='SELF', question_version='1', answer='NO')
    with pytest.raises(InputError, match='完工确认'):
        workflow.submit_service_feedback(payload, ADMIN)
    assert workflow.inspect(ADMIN)['feedback'] == dict(receipts=[], evidence=[], fulfillment=[])

    service = workflow.complete_service(reply(service, clock), ADMIN)
    clock[0] += timedelta(minutes=5)
    payload['expected_version'] = service['version']
    legacy_id = 'feedback-' + '0' * 32
    with workflow.connect() as db:
        legacy = dict(id=legacy_id, service_id=payload['service_id'], worker_id=payload['worker_id'],
                      source='SELF', answer='YES', version=1, review_state='PENDING_REVIEW',
                      channel=None, occurred_at=None, recorded_at=workflow.now())
        db.execute('INSERT INTO feedback_submissions VALUES(?,?,?,?,?,?,?)',
                   (legacy_id, legacy['service_id'], legacy['worker_id'], 'SELF', 1, 'PENDING_REVIEW', json.dumps(legacy)))
    revision = workflow.inspect(ADMIN)['revision']
    receipt = workflow.submit_service_feedback(payload, ADMIN)
    assert workflow.submit_service_feedback(payload, ADMIN) == receipt
    assert receipt['answer'] == 'NO' and receipt['review_state'] == 'EFFECTIVE'
    assert receipt['occurred_at'] is None and receipt['channel'] is None
    assert receipt['recorded_at'] == workflow.now()
    state = workflow.inspect(ADMIN)
    assert state['revision'] == revision + 1
    previous, current = state['feedback']['receipts']
    assert previous['review_state'] == 'SUPERSEDED' and previous['superseded_by'] == current['id']
    assert current == receipt
    evidence, = state['feedback']['evidence']
    assert evidence['published'] and evidence['feedback_submission_id'] == receipt['id']
    assert 'reviewed_at' not in evidence

    corrected = workflow.submit_service_feedback(dict(payload, request_id='correct-answer', answer='YES'), ADMIN)
    assert corrected['evidence_version'] == 2
    with workflow.connect() as db:
        _, snapshot, now = workflow.context(db)
    fit_input = next(entry['fit_input'] for entry in snapshot['tasks']
                     if entry['fit_input']['task']['task_id'] == service['task']['task_id'])
    _, _, _, counts, refs, scores = historical_scores(fit_input, nurse, timestamp(now))
    assert counts['elder'] == 1 and refs == [corrected['id']]
    assert scores['elder'] == pytest.approx(2/3)
    assert workflow.publish(dict(request_id='nothing-to-publish'), ADMIN)['count'] == 0


@pytest.mark.parametrize('confirmed_before_upgrade', [True, False])
def test_pending_staff_answers_take_effect_on_startup_or_completion(tmp_path, confirmed_before_upgrade):
    env = prepare(tmp_path, family_account=True)
    workflow, clock, nurse, _, _ = env
    service = finish(env)
    if confirmed_before_upgrade:
        service = workflow.complete_service(reply(service, clock), ADMIN)
    payload = dict(service_id=service['service_id'], worker_id=nurse['worker_id'], expected_version=service['version'],
                   source='SELF', question_version='1', channel='PHONE', respondent='测试老人',
                   occurred_at=workflow.now(), note='已记录老人答复')
    older = workflow.submit_service_feedback(dict(payload, request_id='older', answer='NO'), ADMIN)
    latest = workflow.submit_service_feedback(dict(payload, request_id='latest', answer='YES'), ADMIN)
    with workflow.connect() as db:
        db.execute("""UPDATE feedback_submissions
                      SET body=json_set(body, '$.channel', NULL, '$.occurred_at', NULL, '$.respondent', NULL)
                      WHERE id=?""", (latest['id'],))
    _, family = workflow.login(dict(username='service-family', password='family-password1'))
    online_payload = {key: value for key, value in payload.items()
                      if key in ('service_id', 'worker_id', 'expected_version', 'source', 'question_version')}
    online = workflow.submit_service_feedback(dict(online_payload, request_id='online', answer='NO'), family['id'])
    assert not workflow.inspect(ADMIN)['feedback']['evidence']

    reopened = Workflow(workflow.path, clock=lambda: clock[0], automatic_travel=False)
    if not confirmed_before_upgrade:
        assert not reopened.inspect(ADMIN)['feedback']['evidence']
        reopened.complete_service(reply(service, clock), ADMIN)
    feedback = reopened.inspect(ADMIN)['feedback']
    receipts = {record['id']: record for record in feedback['receipts']}
    assert receipts[older['id']]['superseded_by'] == latest['id']
    assert receipts[older['id']]['review_state'] == 'SUPERSEDED'
    assert receipts[latest['id']]['review_state'] == 'EFFECTIVE'
    assert receipts[online['id']]['review_state'] == 'PENDING_REVIEW'
    evidence, = feedback['evidence']
    assert evidence['answer'] == 'YES' and evidence['published']
    assert evidence['feedback_submission_id'] == latest['id']
    revision = reopened.inspect(ADMIN)['revision']
    again = Workflow(workflow.path, clock=lambda: clock[0], automatic_travel=False)
    state = again.inspect(ADMIN)
    assert state['feedback'] == feedback and state['revision'] == revision
    assert again.publish(dict(request_id='empty-publish'), ADMIN)['count'] == 0


def test_pending_staff_answer_does_not_replace_a_newer_effective_answer(tmp_path):
    env = prepare(tmp_path)
    workflow, clock, nurse, _, _ = env
    service = workflow.complete_service(reply(finish(env), clock), ADMIN)
    payload = dict(service_id=service['service_id'], worker_id=nurse['worker_id'], expected_version=service['version'],
                   source='SELF', question_version='1', channel='PHONE', respondent='测试老人',
                   occurred_at=workflow.now(), note='已记录答复')
    older = workflow.submit_service_feedback(dict(payload, request_id='older', answer='NO'), ADMIN)
    latest = workflow.submit_service_feedback(dict(payload, request_id='latest', answer='YES'), ADMIN)
    workflow.review_service_feedback(dict(request_id='verify-latest', feedback_id=latest['id'],
        expected_version=1, decision='VERIFY', identity_verified=True, basis='已核实答复'), ADMIN)
    workflow.publish(dict(request_id='publish-latest'), ADMIN)

    reopened = Workflow(workflow.path, clock=lambda: clock[0], automatic_travel=False)
    feedback = reopened.inspect(ADMIN)['feedback']
    previous, current = feedback['receipts']
    assert previous['id'] == older['id'] and previous['review_state'] == 'SUPERSEDED'
    assert current['id'] == latest['id'] and previous['superseded_by'] == current['id']
    evidence, = feedback['evidence']
    assert evidence['answer'] == 'YES' and evidence['published']


@pytest.mark.parametrize('proxy',[False,True])
def test_personal_service_feedback_checks_source_and_shows_only_own_receipt(tmp_path,proxy):
    env = prepare(tmp_path,proxy=proxy,family_account=True)
    workflow, clock, nurse, other, _ = env
    _, family = workflow.login(dict(username='service-family',password='family-password1'))
    outsider = workflow.create_account(dict(username='unrelated-family',password='family-password1'),'FAMILY')
    assert workflow.family_state(family['id'])['service_feedback']==[]
    service = finish(env)
    if proxy:
        completed = reply(service,clock,source='PROXY',respondent='测试代理')
    else:
        completed = reply(service,clock)
    service = workflow.complete_service(completed,ADMIN)
    assert workflow.family_state(outsider['id'])['service_feedback']==[]
    assert workflow.caregiver_state(other['id'])['service_feedback']==[]
    card, = workflow.family_state(family['id'])['service_feedback']
    assert card['service_id']==service['service_id'] and card['receipt'] is None
    expected_source = 'PROXY' if proxy else 'SELF'
    assert card['source']==expected_source
    body = {key:card[key] for key in ('service_id','worker_id','expected_version','source')}
    body.update(request_id='online-family-feedback',question_version='1',answer='NO')
    with pytest.raises(WorkflowError,match='账号'):
        workflow.submit_service_feedback(body,outsider['id'])
    with pytest.raises(WorkflowError,match='账号'):
        workflow.submit_service_feedback(dict(body,source='SELF' if proxy else 'PROXY'),family['id'])
    received = workflow.submit_service_feedback(body,family['id'])
    assert received['source']==expected_source and received['channel']=='ONLINE'
    assert received['proxy_identity']==('测试代理' if proxy else '')
    assert workflow.caregiver_state(nurse['id'])['service_feedback'][0]['receipt'] is None
    staff_review = dict(request_id='review-online',feedback_id=received['id'],expected_version=1,
                        decision='VERIFY',identity_verified=True,basis='已核实在线答复')
    workflow.review_service_feedback(staff_review,ADMIN)
    assert workflow.family_state(family['id'])['service_feedback'][0]['receipt']=={
        'id':received['id'],'answer':'NO','review_state':'VERIFIED','occurred_at':received['occurred_at']}
    if proxy:
        clock[0] += timedelta(days=4)
        assert workflow.family_state(family['id'])['service_feedback']==[]
        with pytest.raises(WorkflowError,match='账号'):
            workflow.submit_service_feedback(dict(body,request_id='after-proxy-expiry'),family['id'])


def test_agent_intake_feedback_checks_original_owner_and_revocable_subject_access(tmp_path):
    env = prepare(tmp_path,family_account=True,agent_intake=True)
    workflow, clock, _, _, _ = env
    _, family = workflow.login(dict(username='service-family',password='family-password1'))
    other = workflow.create_account(dict(username='another-family',password='family-password1'),'FAMILY')
    service = finish(env)
    service = workflow.complete_service(reply(service,clock),ADMIN)
    elder_id = service['task']['elder_id']
    assert workflow.family_state(family['id'])['intake']==[]
    card, = workflow.family_state(family['id'])['service_feedback']
    feedback = {key:card[key] for key in ('service_id','worker_id','expected_version','source')}
    feedback.update(request_id='agent-elder-feedback',question_version='1',answer='YES')
    workflow.grant_elder_access(dict(request_id='grant-request-only',elder_id=elder_id,
        username=other['username'],confirmed=True),ADMIN)
    assert workflow.family_state(other['id'])['service_feedback']==[]
    with pytest.raises(WorkflowError,match='账号'):
        workflow.submit_service_feedback(feedback,other['id'])
    workflow.grant_elder_access(dict(request_id='revoke-feedback-access',elder_id=elder_id,
        username=family['username'],confirmed=True,revoke=True),ADMIN)
    assert workflow.family_state(family['id'])['service_feedback']==[]
    with pytest.raises(WorkflowError,match='账号'):
        workflow.submit_service_feedback(feedback,family['id'])


def test_feedback_demo_restarts_with_own_saved_receipt(tmp_path):
    workflow = prepare_feedback_ui(tmp_path)
    _, family = workflow.login(dict(username='service-family',password='family-password1'))
    _, worker = workflow.login(dict(username='nurse',password='nurse-password1'))
    family_card, = workflow.family_state(family['id'])['service_feedback']
    worker_card, = workflow.caregiver_state(worker['id'])['service_feedback']
    assert family_card['service_id']==worker_card['service_id'] and family_card['source']=='SELF'
    assert worker_card['source']=='WORKER' and family_card['receipt'] is None
    assert workflow.inspect(ADMIN)['services'][0]['closure_status']=='CONFIRMED'
    payload = {key:family_card[key] for key in ('service_id','worker_id','expected_version','source')}
    payload.update(request_id='feedback-demo-response',question_version='1',answer='YES')
    receipt = workflow.submit_service_feedback(payload,family['id'])
    reopened = prepare_feedback_ui(tmp_path)
    assert reopened.now()==workflow.now()
    assert reopened.family_state(family['id'])['service_feedback'][0]['receipt']['id']==receipt['id']
    assert reopened.caregiver_state(worker['id'])['service_feedback'][0]['receipt'] is None
    unrelated = tmp_path/'unrelated'
    prepare(unrelated)
    with pytest.raises(ValueError,match='dedicated synthetic feedback database'):
        prepare_feedback_ui(unrelated)


def test_evidence_http_receipts_match_the_operation_and_original_actor(tmp_path):
    env = prepare(tmp_path)
    workflow, clock, nurse, _, _ = env
    service = finish(env)
    service = workflow.complete_service(reply(service,clock),ADMIN)
    nurse_token, _ = workflow.login(dict(username='nurse',password='nurse-password1'))
    other_token, _ = workflow.login(dict(username='other',password='other-password1'))
    with ThreadingHTTPServer(('127.0.0.1',0),handler(workflow.runs,workflow)) as server:
        worker = Thread(target=server.serve_forever,daemon=True)
        worker.start()

        def request(path, *, payload=None, key=None, token=None, **params):
            url = f'http://127.0.0.1:{server.server_port}'+path
            if key is not None:
                url += '?'+urlencode(dict(request_id=key,**params))
            headers = {'Content-Type':'application/json'}
            if token:
                headers['Cookie'] = 'care_session='+token
            data = json.dumps(payload).encode() if payload is not None else None
            with urlopen(Request(url,data=data,headers=headers),timeout=5) as response:
                return json.load(response)

        try:
            submit_path = '/service-feedback/submissions'
            raw = dict(request_id='raw-once',expected_version=service['version'],service_id=service['service_id'],
                       worker_id=nurse['worker_id'],source='WORKER',question_version='1',answer='YES')
            receipt = request(submit_path,payload=raw,token=nurse_token)
            assert request(submit_path,payload=raw,token=nurse_token)==receipt
            assert request(submit_path,key='raw-once',token=nurse_token)=={'recorded':True}
            assert request(submit_path,key='raw-once',token=other_token)=={'recorded':False}
            assert request(submit_path,key='raw-once')=={'recorded':False}
            review_path = '/service-feedback/'+receipt['id']+'/review'
            result = request(review_path,payload=dict(request_id='verify-once',expected_version=1,decision='VERIFY',
                                                      identity_verified=True,basis='已核实'))
            assert result['review_state']=='VERIFIED'
            assert request(review_path,key='verify-once')=={'recorded':True}
            assert request('/service-feedback/feedback-'+'0'*32+'/review',key='verify-once')=={'recorded':False}
            with pytest.raises(HTTPError) as denied:
                request(review_path,key='verify-once',token=nurse_token)
            assert denied.value.code==403
            fulfillment = dict(request_id='fulfillment-once',service_id=service['service_id'],
                               worker_id=nurse['worker_id'],version=1,outcome='SUCCESS',evidence_ref='TEST-SERVICE',
                               standard_version='TEST-1',reason='已核实完成')
            request('/services/fulfillment-review',payload=fulfillment)
            assert request('/services/fulfillment-review',key='fulfillment-once')=={'recorded':True}
            assert request('/evidence/revoke',key='fulfillment-once',kind='fulfillment')=={'recorded':False}
            assert request('/evidence/publish',payload=dict(request_id='publish-once'))['count']==2
            assert request('/evidence/publish',key='publish-once')=={'recorded':True}
            record, = workflow.inspect(ADMIN)['feedback']['fulfillment']
            revoke = dict(request_id='revoke-once',kind='fulfillment',sequence=record['sequence'],
                          expected_version=record['version'],reason='已复核需撤销')
            request('/evidence/revoke',payload=revoke)
            assert request('/evidence/revoke',key='revoke-once',kind='fulfillment')=={'recorded':True}
            assert request('/evidence/revoke',key='revoke-once',kind='feedback')=={'recorded':False}
            assert request('/services/fulfillment-review',key='revoke-once')=={'recorded':False}
            feedback = workflow.inspect(ADMIN)['feedback']
            assert len(feedback['receipts'])==len(feedback['evidence'])==1
            assert [record['status'] for record in feedback['fulfillment']]==['VERIFIED','REVOKED']
        finally:
            server.shutdown()
            worker.join(timeout=2)

from uuid import uuid4
import json

import pytest

from fit_model.matching.engine import InputError, timestamp
from fit_model.core.workflow_contracts import WorkflowError
from start_conflict_demo import prepare_demo
from fit_model.workflow import Workflow


ADMIN='local-admin'


@pytest.fixture
def site(tmp_path):
    w=Workflow(tmp_path/'demo.sqlite3',clock=lambda:timestamp('2026-10-23T10:00:00+08:00'),automatic_travel=False)
    prepare_demo(w)
    return w


def decide(w,case,action,**extra):
    return w.review_conflict(dict(task_id=case['task_id'],version=case['version'],request_id=uuid4().hex,
                                  action=action,**extra),ADMIN)


def test_reject_recompute_and_publish(site):
    first,=site.conflict_list(ADMIN)
    assert first['elder']=='周伯伯' and first['workers']==['李护工'] and first['omitted'][0]['elder']=='陈阿姨'
    assert first['status']=='REVIEW'
    decide(site,first,'return',reason='老人需要晚一点开始')
    with pytest.raises(InputError):
        decide(site,first,'approve')
    returned,=site.conflict_list(ADMIN)
    decide(site,returned,'retry')
    site._process_conflict_review()
    second,=site.conflict_list(ADMIN)
    assert second['assignments'][0]['start']>first['assignments'][0]['start']
    assert second['history'][0]['reason']=='老人需要晚一点开始'
    decide(site,second,'approve')
    pending,=site.conflict_list(ADMIN)
    assert pending['status']=='CONFIRMING'
    with site.connect() as db:
        assert not site.locked(db)
        assert db.execute("SELECT count(*) FROM proposals WHERE status='PROPOSED'").fetchone()[0]==1
    for kind,person in [('ELDER','E2'),('WORKER','LI')]:
        site.confirm(dict(proposal_id=pending['proposal_id'],proposal_version=1,task_id='T2',request_id=uuid4().hex,
                          kind=kind,person_id=person,decision='ACCEPT',mode='SELF',evidence_ref='test-reply',
                          valid_until='2026-10-24T09:00:00+08:00'),ADMIN)
    site._process_confirmation_jobs()
    with site.connect() as db:
        assert [a['task_id'] for a in site.locked(db)]==['T2']
    assert not any(x['task_id']=='T2' for x in site.conflict_list(ADMIN))
    for _ in range(3):
        site._process_conflict_review()
    follow,=site.conflict_list(ADMIN)
    assert follow['elder']=='陈阿姨' and follow['status']=='CHANGE_NEEDED'
    assert follow['overlapping'][0]['elder']=='周伯伯'
    options={o['kind']:o for o in follow['alternatives']}
    assert options['WORKER']['patch']=={'worker_id':'ZHAO'}
    assert options['WORKER']['start'].endswith('09:00:00+08:00')
    assert options['TIME']['start'].endswith('10:45:00+08:00') and options['TIME']['workers']==['李护工']
    target=follow['change_target']
    draft=site.save_request_change(dict(request_id='chen-time',submission_id=target['id'],
        expected_request_version=target['version'],source_ref='改约试算',patch=options['TIME']['patch']),ADMIN)
    with site.connect() as db:
        assert [a['task_id'] for a in site.locked(db)]==['T2']
    site.submit_request_change(dict(request_id='chen-consent',change_id=draft['id'],expected_version=1,
        declaration=True,identity_verified=True,channel='PHONE',source='SELF',occurred_at=site.now(),
        evidence_ref='test-consent',respondent='陈阿姨'),ADMIN)
    site.review_request_change(dict(request_id='chen-review',change_id=draft['id'],expected_version=2,
        decision='APPROVE',reason='本人接受新时段',valid_until='2026-10-25T00:00:00+08:00'),ADMIN)
    for _ in range(3):
        site._process_conflict_review()
    pending,=site.conflict_list(ADMIN)
    assert pending['task_id']=='T1' and pending['status']=='CONFIRMING'
    assert pending['assignments'][0]['start']==options['TIME']['start']
    for kind,person in [('ELDER','E1'),('WORKER','LI')]:
        site.confirm(dict(proposal_id=pending['proposal_id'],proposal_version=1,task_id='T1',request_id=uuid4().hex,
                          kind=kind,person_id=person,decision='ACCEPT',mode='SELF',evidence_ref='test-change-reply',
                          valid_until='2026-10-24T10:45:00+08:00'),ADMIN)
    site._process_confirmation_jobs()
    with site.connect() as db:
        assert {a['task_id']:a['start'][-14:-6] for a in site.locked(db)}=={'T1':'10:45:00','T2':'09:15:00'}
    assert not site.conflict_list(ADMIN)


def test_repeated_review_exhausts_time_window(site):
    starts=[]
    for _ in range(3):
        case,=site.conflict_list(ADMIN)
        starts.append(case['assignments'][0]['start'])
        decide(site,case,'return',reason='再晚一些')
        returned,=site.conflict_list(ADMIN)
        decide(site,returned,'retry')
        site._process_conflict_review()
    case,=site.conflict_list(ADMIN)
    assert starts==sorted(set(starts))
    assert case['status']=='CHANGE_NEEDED' and not case['assignments'] and len(case['history'])==3
    assert all(o['start']>max(starts) for o in case['alternatives'])
def test_rejected_displacement_must_preserve_the_other_elder(site):
    case,=site.conflict_list(ADMIN)
    decide(site,case,'return',reason='陈阿姨原来的时间不能动')
    case,=site.conflict_list(ADMIN)
    decide(site,case,'retry')
    site._process_conflict_review()
    case,=site.conflict_list(ADMIN)
    assert case['status']=='CHANGE_NEEDED' and not case['assignments']
    assert all(o['kind']=='TIME' and o['start']>=case['history'][0]['previous']['end'] for o in case['alternatives'])


def test_unchanged_site_revision_reuses_review_and_stale_approval_is_blocked(site):
    case,=site.conflict_list(ADMIN)
    site.plan(dict(request_id='same-revision'),ADMIN)
    assert site.conflict_list(ADMIN)[0]['version']==case['version']
    with site.connect() as db:
        site.bump(db)
    with pytest.raises(InputError):
        decide(site,case,'approve')
    site._process_conflict_review()
    site._process_conflict_review()
    newer,=site.conflict_list(ADMIN)
    assert newer['status']=='REVIEW' and newer['version']>case['version']

def test_reason_only_targets_named_elder_and_accumulates(site):
    case,=site.conflict_list(ADMIN)
    decide(site,case,'return',reason='陈阿姨原来的时间不能动；周伯伯晚一点开始')
    with site.connect() as db:
        import json
        entry=json.loads(db.execute("SELECT body FROM conflict_reviews WHERE task_id='T2'").fetchone()[0])['history'][0]
    assert [c['rule'] for c in entry['constraints']]==['KEEP_TIME','LATER']
    assert entry['constraints'][0]['task_id']=='T1'
    assert '陈阿姨' in entry['interpretation']


def test_paraphrase_model_receives_anonymous_reason(site):
    class Model:
        def public_status(self):
            return {'configured':True}

        def conflict_instruction(self,reason):
            assert reason=='【对象1】那段别挪动'
            return '【对象1】原来的时间不能动'
    site._agent_model=Model()
    case,=site.conflict_list(ADMIN)
    decide(site,case,'return',reason='陈阿姨那段别挪动')
    case,=site.conflict_list(ADMIN)
    assert '保留陈阿姨的原时段' in case['history'][0]['interpretation']


def test_ambiguous_reason_does_not_create_a_wrong_condition(site):
    case,=site.conflict_list(ADMIN)
    with pytest.raises(InputError):
        decide(site,case,'return',reason='看情况吧')
    assert site.conflict_list(ADMIN)[0]['version']==case['version']


def test_elder_can_chat_and_explicitly_confirm_the_latest_offer(site):
    owner = site.create_account(dict(username='test-elder-chen',password='TestElder25'),'FAMILY')['id']
    other = site.create_account(dict(username='test-elder-other',password='TestElder25'),'FAMILY')['id']
    with site.connect() as db:
        db.execute("UPDATE intake_submissions SET body=json_set(body,'$.owner_account_id',?) WHERE id='intake-demo-T1'",
                   (owner,))
    first, = site.conflict_list(ADMIN)
    decide(site,first,'return',reason='老人需要晚一点开始')
    decide(site,site.conflict_list(ADMIN)[0],'retry')
    site._process_conflict_review()
    decide(site,site.conflict_list(ADMIN)[0],'approve')
    pending, = site.conflict_list(ADMIN)
    for kind,person in [('ELDER','E2'),('WORKER','LI')]:
        site.confirm(dict(proposal_id=pending['proposal_id'],proposal_version=1,task_id='T2',request_id=uuid4().hex,
                          kind=kind,person_id=person,decision='ACCEPT',mode='SELF',evidence_ref='test-reply',
                          valid_until='2026-10-24T09:00:00+08:00'),ADMIN)
    site._process_confirmation_jobs()
    for _ in range(3):
        site._process_conflict_review()
    notice, = site.family_reschedule_notices(owner)
    assert not site.family_reschedule_notices(other)
    with pytest.raises(WorkflowError,match='找不到'):
        site.reschedule_chat(notice['id'],other)
    outdated = site.reschedule_chat(notice['id'],owner)
    decide(site,site.conflict_list(ADMIN)[0],'retry')
    with pytest.raises(WorkflowError,match='已更新'):
        site.decide_reschedule(dict(offer_id=notice['id'],version=outdated['version'],request_id=uuid4().hex,
                                    action='confirm',option=2),owner)
    site._process_conflict_review()
    notice, = site.family_reschedule_notices(owner)
    assert notice['id']!=outdated['id']

    class Chat:
        def public_status(self):
            return {'configured':True}

        def reschedule_reply(self,context):
            assert '陈阿姨' not in json.dumps(context,ensure_ascii=False)
            assert len(context['options'])==2 and context['options'][1]['worker']=='原护工'
            if len(context['messages'])==1:
                assert context['messages'][0]['text']=='我想保留原护工，最早几点？'
                return dict(reply='方案2可以保留原护工，10:45开始。',option=None)
            assert context['messages'][1]['text']=='方案2可以保留原护工，10:45开始。'
            assert context['messages'][2]['text']=='那就这个吧。'
            return dict(reply='您选的是方案2。',option=2)

    site._agent_model = Chat()
    offer = site.reschedule_chat(notice['id'],owner)
    for message in ['我想保留李护工，最早几点？','那就这个吧。']:
        request = dict(offer_id=offer['id'],version=offer['version'],request_id=uuid4().hex,message=message)
        offer = site.send_reschedule_message(request,owner)
        assert site.send_reschedule_message(request,owner)==offer
    assert offer['selected']==2 and len(offer['messages'])==4
    with site.connect() as db:
        assert not db.execute('SELECT 1 FROM request_changes').fetchone()
    confirmation = dict(offer_id=offer['id'],version=offer['version'],request_id=uuid4().hex,action='confirm',option=2)
    submitted = site.decide_reschedule(confirmation,owner)
    assert submitted['status']=='SUBMITTED' and site.decide_reschedule(confirmation,owner)==submitted
    assert not site.family_reschedule_notices(owner)
    queue, = site.request_change_review_queue(ADMIN)['changes']
    with site.connect() as db:
        change = json.loads(db.execute('SELECT body FROM request_changes').fetchone()[0])
    assert queue['task_id']=='T1'
    assert change['patch']==dict(start=offer['options'][1]['start'],end=offer['options'][1]['end'],worker_id='LI')
    assert change['submission_confirmation']['actor']==owner
    site.review_request_change(dict(request_id=uuid4().hex,change_id=change['id'],expected_version=change['version'],
        decision='APPROVE',reason='已核实',valid_until='2026-10-25T00:00:00+08:00'),ADMIN)
    assert site.reschedule_chat(offer['id'],owner)['status']=='APPROVED'
    for _ in range(3):
        site._process_conflict_review()
    pending, = site.conflict_list(ADMIN)
    assert pending['status']=='CONFIRMING' and pending['assignments'][0]['start']==offer['options'][1]['start']

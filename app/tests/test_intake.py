import pytest

from fit_model.engine import InputError, timestamp, valid
from fit_model.workflow import Workflow, WorkflowError
from examples.workflow_example import live_example

NOW='2026-10-27T08:00:00+08:00'
START='2026-10-28T09:00:00+08:00'
END='2026-10-28T10:00:00+08:00'
UNTIL='2026-10-30T18:00:00+08:00'
ADMIN='local-admin'

def worker_data():
    return dict(name='测试护工',phone='13800138000',gender='女',address_type='HOME',experience_years=2,
                languages=['普通话'],personality='耐心，习惯先沟通',habits='作息规律',skills=['LIFE_CARE'],base_location='测试站',
                availability=[dict(start='2026-10-28T08:00:00+08:00',end='2026-10-28T18:00:00+08:00')],
                qualification=dict(occupation='养老护理员',level=4,number='TEST-CERT'),notes='仅用于构造测试',declaration=True)

def task_data():
    return dict(elder_name='测试老人',contact_name='测试联系人',phone='TEST-200',submitted_by='FAMILY',relationship='子女',
                service_type='LIFE_CARE',items=['协助进餐'],start=START,end=END,duration_minutes=60,location='测试住所',notes='待核实需求',declaration=True)

def setup(w, *, site_id='INTAKE_TEST', **rules):
    return w.setup_intake(dict(request_id='setup',site_id=site_id,rules_version='test1',grid_minutes=15,buffer_minutes=5,
        rest_minutes=30,max_continuous_minutes=240,travel_counts_as_work=True,evidence_ref='TEST_RULES',verified=True,
        **rules),ADMIN)

def approval(w,r,**changes):
    p=dict(request_id='approve-'+r['submission_id'],submission_id=r['submission_id'],expected_version=r['version'],expected_revision=w.inspect(ADMIN)['revision'],
        decision='APPROVE',reason='测试资料已核实',evidence_ref='TEST_REVIEW',valid_until=UNTIL,identity_verified=True,details_verified=True)
    if r['kind']=='WORKER':p.update(daily_limit_minutes=480,weekly_limit_minutes=2400,qualification_verified=True,ledger_verified=True,ledger=[])
    else:p.update(verified_items=['协助进餐'],professional_requirements=[],worker_count=1,priority=1,payment_status='NOT_REQUIRED',equipment_status='NOT_REQUIRED',expression_mode='SELF',requirements_verified=True)
    p.update(changes)
    return p

def submit(w,kind='WORKER',key='register'):
    return w.submit_intake(dict(request_id=key,data=worker_data() if kind=='WORKER' else task_data()),ADMIN,kind)

def approve(w,r,**changes):return w.review_intake(approval(w,r,**changes),ADMIN)


def test_larger_capacity_requires_synthetic_setup_and_survives_restart(w):
    with pytest.raises(InputError,match='synthetic site'):
        setup(w,active_task_limit=100)
    setup(w,synthetic_demo=True,active_task_limit=100)
    restored = Workflow(w.path,clock=w.clock,automatic_travel=False)
    rules = restored.inspect(ADMIN)['snapshot']['rules']
    assert rules['active_task_limit']==100 and rules['synthetic_demo'] is True

def admit(w,t,r,**changes):
    p=dict(request_id='admit',expected_revision=w.inspect(ADMIN)['revision'],task_id=t['entity_id'],worker_id=r['entity_id'],decision='PASS',valid_until=UNTIL,evidence_ref='TEST_ADMISSION',verified=True)
    p.update(changes)
    return w.review_admission(p,ADMIN)

@pytest.fixture
def w(tmp_path):return Workflow(tmp_path/'intake.sqlite3',clock=lambda:timestamp(NOW))

def test_submit_before_setup_stays_pending_and_is_idempotent(w):
    first=submit(w);again=submit(w)
    assert first==again and first['status']=='PENDING'
    state=w.inspect(ADMIN)
    assert state['snapshot'] is None and len(state['intake'])==1
    assert 'worker_evidence' not in first

def test_full_intake_to_schedule_confirmation_and_restart(w):
    r=submit(w);t=submit(w,'TASK','task');setup(w)
    approve(w,r);approve(w,t)
    initial=w.recompute(dict(task_id=t['entity_id']),ADMIN)['result']
    assert len(initial['roles'][0]['independent'])==1
    result=w.recompute(dict(task_id=t['entity_id']),ADMIN)['result']
    assert len(result['roles'][0]['independent'])==1
    # A new address must not invent travel times.
    assert w.plan(dict(request_id='without-route'),ADMIN)['assignments']==[]
    w.set_travel(dict(request_id='route',expected_revision=w.inspect(ADMIN)['revision'],**{'from':'测试站','to':'测试住所'},minutes=20,both=True,verified=True,evidence_ref='TEST_ROUTE'),ADMIN)
    p=w.plan(dict(request_id='plan'),ADMIN)
    assert len(p['assignments'])==1
    with pytest.raises(WorkflowError,match='ELDER'):
        w.commit(dict(commit_key='no-consent',proposal_id=p['proposal_id'],proposal_version=1),ADMIN)
    for kind,person in [('ELDER',t['elder_id']),('WORKER',r['entity_id'])]:
        w.confirm(dict(request_id='consent-'+kind,proposal_id=p['proposal_id'],proposal_version=1,task_id=t['entity_id'],kind=kind,person_id=person,mode='SELF',decision='ACCEPT',evidence_ref='TEST_CONSENT',valid_until=p['expires_at']),ADMIN)
    committed=w.commit(dict(commit_key='commit',proposal_id=p['proposal_id'],proposal_version=1),ADMIN)
    assert len(committed['assignments'])==1
    restored=Workflow(w.path,clock=lambda:timestamp(NOW)).inspect(ADMIN)
    assert len(restored['assignments'])==1 and all(r['status']=='APPROVED' for r in restored['intake'])
    assert restored['snapshot']['tasks'][0]['fit_input']['feedback']==[]
    assert restored['snapshot']['tasks'][0]['fit_input']['fulfillment']==[]

def test_return_edit_resubmit_keeps_identity_and_history(w):
    r=submit(w)
    returned=w.review_intake(dict(request_id='return',submission_id=r['submission_id'],expected_version=1,decision='RETURN',reason='请补充证书编号'),ADMIN)
    data=worker_data();data['qualification']['number']='CORRECTED'
    renewed=w.submit_intake(dict(request_id='resubmit',submission_id=r['submission_id'],expected_version=returned['version'],data=data),ADMIN,'WORKER')
    assert renewed['entity_id']==r['entity_id'] and renewed['version']==3 and renewed['status']=='PENDING'
    assert renewed['reviews'][0]['reason']=='请补充证书编号'
    with pytest.raises(InputError):w.submit_intake(dict(request_id='stale',submission_id=r['submission_id'],expected_version=returned['version'],data=data),ADMIN,'WORKER')

@pytest.mark.parametrize('missing',['identity_verified','details_verified','qualification_verified','ledger_verified'])
def test_unverified_worker_cannot_be_approved(w,missing):
    r=submit(w);setup(w)
    before=w.inspect(ADMIN)
    with pytest.raises(InputError):approve(w,r,**{missing:False})
    assert w.inspect(ADMIN)==before

def test_task_review_requires_verified_demands_and_proxy_basis(w):
    t=submit(w,'TASK');setup(w)
    with pytest.raises(InputError):approve(w,t,requirements_verified=False)
    with pytest.raises(InputError):approve(w,t,expression_mode='PROXY')
    approved=approve(w,t,expression_mode='PROXY',proxy_identity='测试代理',proxy_basis='测试核实授权')
    task=w.inspect(ADMIN)['snapshot']['tasks'][0]['fit_input']['task']
    assert approved['status']=='APPROVED' and task['proxy']['identity']=='测试代理'

def test_worker_approved_after_task_is_automatically_eligible(w):
    setup(w);t=submit(w,'TASK','task');approve(w,t);r=submit(w);approve(w,r)
    snap=w.inspect(ADMIN)['snapshot'];entry=snap['tasks'][0]
    assert entry['expected_worker_ids']==[r['entity_id']]
    assert len(w.recompute(dict(task_id=t['entity_id']),ADMIN)['result']['roles'][0]['independent'])==1


def test_item_skills_use_reviewed_groups_exclusions_and_pending_candidates(w):
    setup(w)
    workers = {}
    for label, restrictions, review in (
        ('daily', [], dict(confirmed_skill_groups=['DAILY'])),
        ('unreviewed', [], {}),
        ('excluded', ['协助进食'], dict(confirmed_skill_groups=['DAILY'])),
    ):
        record = w.submit_intake(dict(request_id=label, data=dict(
            worker_data(), phone='1380013800'+str(len(workers)), skills=[], skill_exclusions=restrictions)), ADMIN, 'WORKER')
        workers[label] = approve(w, record, **review)

    def submit_items(request_id, items):
        task = w.submit_intake(dict(request_id=request_id, data=dict(
            task_data(), service_type='MOBILITY_ASSISTANCE', skill_matching=True, items=items)), ADMIN, 'TASK')
        return approve(w, task, verified_items=items)

    def statuses(task):
        return {label: w.inspect(ADMIN)['admission_checks'][task['entity_id']][record['entity_id']]['status']
                for label, record in workers.items()}

    daily = submit_items('meal', ['协助进餐'])
    mixed = submit_items('transfer-meal', ['协助从床转移到轮椅', '协助进餐'])
    assert statuses(daily) == dict(daily='INDEPENDENT', unreviewed='PENDING', excluded='BLOCKED')
    assert statuses(mixed) == dict(daily='PENDING', unreviewed='PENDING', excluded='BLOCKED')
    with pytest.raises(InputError, match='不能做或不接'):
        admit(w, daily, workers['excluded'])

    prior = workers['daily']
    review = dict(request_id='supplement', submission_id=prior['submission_id'], expected_version=prior['version'],
                  expected_revision=w.inspect(ADMIN)['revision'], review_mode='SKILLS_ONLY', evidence_ref='TRANSFER-TEST',
                  skills_verified=True, confirmed_skill_groups=['DAILY'], confirmed_individual_skills=['床椅转移'])
    updated = w.review_intake(review, ADMIN)
    assert w.review_intake(review, ADMIN) == updated
    assert statuses(mixed) == dict(daily='INDEPENDENT', unreviewed='PENDING', excluded='BLOCKED')
    restored = Workflow(w.path, clock=w.clock, automatic_travel=False)
    profile = restored.profile_history(updated['submission_id'], ADMIN)[0]['worker_evidence']['reviewed_profile']
    assert profile['care_skill_review']['evidence_ref'] == 'TRANSFER-TEST'

    custom = submit_items('custom', ['核对冰箱中的晚餐标签'])
    assert statuses(custom)['daily'] == 'PENDING'
    admit(w, custom, updated, request_id='verified-custom')
    assert statuses(custom)['daily'] == 'INDEPENDENT'

def test_review_version_conflicts_and_duplicate_approval_are_atomic(w):
    setup(w);r=submit(w);old=approval(w,r);approve(w,r)
    with pytest.raises(InputError):w.review_intake(dict(old,request_id='duplicate'),ADMIN)
    assert len(w.inspect(ADMIN)['snapshot']['workers'])==1
    t=submit(w,'TASK','task');stale=approval(w,t)
    w.set_travel(dict(request_id='route',expected_revision=w.inspect(ADMIN)['revision'],**{'from':'A','to':'B'},minutes=10,verified=True,evidence_ref='TEST'),ADMIN)
    with pytest.raises(InputError):w.review_intake(stale,ADMIN)
    assert w.inspect(ADMIN)['intake'][1]['status']=='PENDING'

def test_expired_availability_and_impossible_task_window_rejected(w):
    data=worker_data();data['availability'][0]['start']='2026-10-26T08:00:00+08:00'
    with pytest.raises(InputError):w.submit_intake(dict(request_id='past',data=data),ADMIN,'WORKER')
    data=task_data();data['duration_minutes']=120
    with pytest.raises(InputError):w.submit_intake(dict(request_id='long',data=data),ADMIN,'TASK')

def test_short_review_validity_does_not_create_partial_resource(w):
    setup(w);r=submit(w)
    with pytest.raises(InputError):approve(w,r,valid_until=START)
    assert not w.inspect(ADMIN)['snapshot']['workers']


def test_review_without_expiry_is_permanent_for_workers_and_tasks(w):
    setup(w);worker=submit(w);task=submit(w,'TASK','task')
    for record in (worker,task):
        payload=approval(w,record)
        payload.pop('valid_until')
        approved=w.review_intake(payload,ADMIN)
        assert timestamp(approved['reviews'][-1]['valid_until']).year==9999
    restored=Workflow(w.path,clock=lambda:timestamp(NOW))
    entry=restored.inspect(ADMIN)['snapshot']['tasks'][0]['fit_input']
    future=timestamp('2100-01-01T00:00:00+08:00')
    person=entry['workers'][0]
    assert valid(person['reviewed_profile'],future)
    assert valid(person['certificates'][0],future)
    assert valid(entry['task']['expression'],future)
    assert len(restored.recompute(dict(task_id=task['entity_id']),ADMIN)['result']['roles'][0]['independent'])==1

def test_additions_preserve_existing_snapshot_and_invalidate_drafts(w):
    snapshot=live_example(timestamp(NOW))
    w.import_snapshot(dict(request_id='legacy',expected_revision=0,snapshot=snapshot),ADMIN)
    p=w.plan(dict(request_id='old-plan'),ADMIN)
    r=submit(w);approve(w,r)
    state=w.inspect(ADMIN)
    assert set(snapshot['workers']) < set(state['snapshot']['workers'])
    for old,new in zip(snapshot['tasks'],state['snapshot']['tasks']):
        assert old['fit_input']['task']==new['fit_input']['task']
        assert old['fit_input']['workers']==new['fit_input']['workers'][:-1]
    assert state['proposals'][0]['status']=='INVALIDATED'

def test_admission_requires_explicit_attestation_and_block_is_not_positive_evidence(w):
    setup(w);r=submit(w);t=submit(w,'TASK','task');approve(w,r);approve(w,t)
    with pytest.raises(InputError):admit(w,t,r,verified=False)
    admit(w,t,r,decision='BLOCK')
    result=w.recompute(dict(task_id=t['entity_id']),ADMIN)['result']
    assert len(result['roles'][0]['blocked'])==1
    facts=w.inspect(ADMIN)['snapshot']['tasks'][0]['fit_input']['workers'][0]['admission']['care']
    assert set(facts)=={'authorization'}

def test_review_cannot_be_performed_by_recorder(w):
    w.operators['recorder']={'RECORDER'}
    r=submit(w)
    with pytest.raises(WorkflowError):w.review_intake(dict(request_id='return',submission_id=r['submission_id'],expected_version=1,decision='RETURN',reason='拒绝'), 'recorder')

def test_setup_cannot_overwrite_initialized_site(w):
    setup(w)
    with pytest.raises(InputError):w.setup_intake(dict(request_id='replace',site_id='OTHER',rules_version='1',grid_minutes=15,buffer_minutes=5,rest_minutes=30,max_continuous_minutes=240,travel_counts_as_work=True,evidence_ref='TEST',verified=True),ADMIN)
    assert w.inspect(ADMIN)['site_id']=='INTAKE_TEST'


def test_snapshot_import_cannot_drop_approved_intake(w):
    setup(w);r=submit(w);approve(w,r)
    state=w.inspect(ADMIN);snapshot=state['snapshot'];snapshot['workers']={}
    with pytest.raises(InputError):w.import_snapshot(dict(request_id='erase',expected_revision=state['revision'],snapshot=snapshot),ADMIN)
    assert r['entity_id'] in w.inspect(ADMIN)['snapshot']['workers']

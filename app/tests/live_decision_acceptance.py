"""Opt-in real-model acceptance; synthetic records and isolated DB only.
Run: python -m tests.live_decision_acceptance --output artifacts/<unique-dir>
"""
import argparse
from pathlib import Path
import json
import time
from datetime import datetime, timezone, timedelta
from fit_model.workflow import Workflow
from fit_model.agent_model import ChatModel
from fit_model.engine import timestamp
from tests.test_intake import worker_data, setup, approval


def main():
    parser=argparse.ArgumentParser();parser.add_argument('--output',required=True);args=parser.parse_args()
    root=Path(args.output).resolve();assert root.is_relative_to(Path('artifacts').resolve())
    root.mkdir(parents=True,exist_ok=False)
    report=dict(provider=None,model=None,synthetic_data=True,automatic_travel=False,calls=[],checks=[],status='RUNNING')
    def save(): (root/'result.json').write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding='utf-8')
    def check(name,condition):
        assert condition,name
        report['checks'].append(name);save();print('PASS '+name,flush=True)
    real=ChatModel.from_config();report.update(provider=real.provider,model=real.model)
    class RecordingModel:
        def public_status(self):return real.public_status()
        def extract(self,context):
            started=time.monotonic()
            try:
                result=real.extract(context)
                report['calls'].append(dict(seconds=round(time.monotonic()-started,2),user_text=context['messages'][-1]['text'],return_reason=context.get('return_reason',''),result=result))
                save();return result
            except Exception as exc:
                report['calls'].append(dict(seconds=round(time.monotonic()-started,2),error=type(exc).__name__));save();raise
    try:
        check('real_model_configured',real.public_status()['configured'])
        now=datetime.now(timezone(timedelta(hours=8)))
        day1=(now+timedelta(days=1)).date();day2=day1+timedelta(days=1)
        report['test_dates']=[str(day1),str(day2)]
        w=Workflow(root/'test.sqlite3',agent_model=RecordingModel(),automatic_travel=False)
        setup(w)
        data=worker_data();data.update(base_location='验收测试住所',languages=['普通话'],availability=[dict(start=f'{d}T08:00:00+08:00',end=f'{d}T18:00:00+08:00') for d in (day1,day2)])
        worker=w.submit_intake(dict(request_id='worker',data=data),'local-admin','WORKER')
        w.review_intake(approval(w,worker,valid_until=f'{day2}T20:00:00+08:00',verified_traits={'SMOKING':'NON_SMOKER'},traits_verified=True),'local-admin')
        account=w.create_account(dict(username='live-fixture-family',password='Synthetic-test-password-2026'),'FAMILY');actor=account['id']
        profile=w.create_elder_profile(dict(request_id='profile',name='验收虚构老人',submitted_by='SELF',relationship='',contact_name='验收联系人',phone='13800000000',location='验收测试住所'),actor)
        def session(key,**extra):return w.create_agent_session(dict(request_id=key,elder_id=profile['elder_id'],**extra),actor)
        def say(s,key,text):
            s=w.send_agent_message(dict(request_id=key,session_id=s['session_id'],expected_version=s['version'],text=text),actor)
            report.setdefault('conversations',[]).append(dict(key=key,fields=s['fields'],requirements=s['requirements'],readiness=s['readiness'],outcome=s.get('model_outcome')));save()
            check(key+'_real_model_output',s.get('model_outcome')=='MODEL')
            return s
        def submit(s,key):
            check(key+'_ready',s['readiness']['ready'])
            result=w.submit_agent_request(dict(request_id=key,session_id=s['session_id'],expected_version=s['version'],declaration=True),actor)
            return next(r for r in w.inspect('local-admin')['intake'] if r['submission_id']==result['submission']['submission_id'])
        def approve(r,key):
            check(key+'_system_ready',r['system_review']['ready'])
            p=dict(request_id=key,submission_id=r['submission_id'],expected_version=r['version'],expected_revision=w.inspect('local-admin')['revision'],decision='APPROVE',review_mode='DECISION_ONLY')
            result=w.review_intake(p,'local-admin');check(key+'_automatically_proposed',result['automation']['status']=='PROPOSED')
            proposal=next(p['result'] for p in w.inspect('local-admin')['proposals'] if p['proposal_id']==result['automation']['proposal_id'])
            selected=next(a for a in proposal['assignments'] if a['task_id']==r['entity_id'])
            check(key+'_matched_expected_worker',selected['roles'][0]['worker_id']==worker['entity_id'])
            report.setdefault('schedules',[]).append(dict(task_id=r['entity_id'],assignment=selected,solver_status=proposal['solver_status']));save()
            check(key+'_awaits_confirmation',not w.inspect('local-admin')['assignments'])
            count=len(w.inspect('local-admin')['proposals']);w.review_intake(p,'local-admin');check(key+'_idempotent',len(w.inspect('local-admin')['proposals'])==count)
        s=say(session('first'),'first-description',f'请在{day1}上午9点到10点安排一位生活照护人员帮我进餐，服务1小时，地点用档案里的验收测试住所。护工必须不吸烟，没有其他特殊条件，时间固定。')
        r=submit(s,'first-submit');check('hard_preference_extracted',any(p['target']=='NON_SMOKER' and p['kind']=='HARD' for p in r['system_review']['preferences']));approve(r,'first-approve')
        s=say(session('second'),'second-description',f'请在{day2}上午9点开始，安排一位生活照护人员帮我进餐，持续1小时。地点用档案里的验收测试住所，没有其他要求，时间固定。')
        r=submit(s,'second-submit');sid=r['submission_id'];before=len(w.inspect('local-admin')['proposals'])
        reason='请补充服务地址的楼栋和房间号。'
        w.review_intake(dict(request_id='return',submission_id=sid,expected_version=r['version'],decision='RETURN',reason=reason),'local-admin')
        check('return_does_not_schedule',len(w.inspect('local-admin')['proposals'])==before)
        state=w.agent_session_state(s['session_id'],actor);check('agent_explains_return',any(reason in m['text'] for m in state['messages'] if m['role']=='ASSISTANT'))
        revised=session('revise',revise_submission_id=sid);check('agent_guides_revision',any(reason in m['text'] for m in revised['messages']))
        revised=say(revised,'address-supplement','补充一下，完整地址是验收测试住所1号楼101室。日期、开始时间、服务内容和时长都保持不变，没有其他要求。')
        r=submit(revised,'resubmit');check('same_application_after_revision',r['submission_id']==sid);check('address_updated_from_real_model','101' in r['data']['location'])
        # Explicit test-only travel edge to the new synthetic address; no geocoding of fictitious locations.
        state=w.inspect('local-admin');w.set_travel(dict(request_id='fixture-travel',expected_revision=state['revision'],**{'from':'验收测试住所','to':r['data']['location']},both=True,minutes=0,evidence_ref='SYNTHETIC_SAME_SITE',verified=True),'local-admin')
        approve(r,'second-approve')
        report['status']='PASSED';save()
    except Exception as exc:
        report.update(status='FAILED',error_type=type(exc).__name__,error=str(exc));save();raise

if __name__=='__main__':main()

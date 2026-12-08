"""One leased graph activation at a time, with authoritative business receipts."""

import json
from datetime import timedelta
from pathlib import Path

from ..matching.engine import InputError, canonical, timestamp
from ..core.workflow_contracts import COORDINATOR, WorkflowError
from .contracts import TOOL_ARGUMENTS, TOOL_STOPS_ACTIVATION, ToolScope, authorize_tool_call, tool_result
from .conversation import explicitly_declines, reply_deadline
from .policy import resolve_policy
from .simulation import digest
from .store import LEASE_SECONDS


class CoordinationRunner:
    # 设置协调执行器、模型和独立检查点位置。创建 CoordinationRunner 实例时调用。
    def __init__(self, workflow, model, checkpoint_path):
        self.workflow = workflow
        self.model = model
        self.checkpoint_path = Path(checkpoint_path)
        if self.checkpoint_path.resolve() == Path(workflow.path).resolve():
            raise ValueError('coordination checkpoints require a separate database')

    # 根据模型预算或可用性确定转人工理由。供 run_once 调用。
    def budget_handoff_reason(self):
        budget_status = getattr(self.model,'budget_status',None)
        if budget_status is None:
            return None
        budget = budget_status()
        if budget['can_start_case']:
            return None
        if budget['calls_today']>=budget['daily_limit']:
            return 'MODEL_BUDGET_EXHAUSTED'
        return 'MODEL_CIRCUIT_OPEN'

    # 领取并处理一次协调作业。由 run_coordination_jobs 循环调用。
    def run_once(self):
        w = self.workflow
        processed = w._consume_coordination_trigger(handoff_reason=self.budget_handoff_reason())
        job = w._claim_coordination_job()
        if job is None:
            return processed
        try:
            self._invoke(job)
            with w.connect() as db:
                db.execute('BEGIN IMMEDIATE')
                case = w._coordination_case(db, job['case_id'])
                if case['ownership_epoch'] == job['ownership_epoch'] and not w._coordination_paused(db):
                    w._settle_coordination_job(db, job, 'DONE')
        except (WorkflowError, InputError) as error:
            self._fail(job, getattr(error, 'code', 'INVALID_TOOL_ARGUMENTS'))
        except Exception:
            # Keep the job replayable on infrastructure failure. The lease will expire.
            if job['attempts'] >= 2:
                self._fail(job, 'COORDINATION_RUNTIME_UNAVAILABLE')
            else:
                with w.connect() as db:
                    db.execute('BEGIN IMMEDIATE')
                    w.audit(db, COORDINATOR, 'coordination_job_retry', dict(case_id=job['case_id'], event_id=job['event_id']))
        return True

    # 在作业失败时核验租约并登记处置结果。供 run_once 调用。
    def _fail(self, job, code):
        w = self.workflow
        with w.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            try:
                case = w._verify_coordination_lease(db, job)
            except WorkflowError:
                w.audit(db, COORDINATOR, 'coordination_late_result_discarded',
                        dict(case_id=job['case_id'], event_id=job['event_id'], code=code))
                return
            if code == 'IN_APP_DELIVERY_FAILED':
                w._notification_receipt(db, 'delivery-'+job['event_id'], 'IN_APP', 'FAILED', COORDINATOR, case['case_id'])
            w._save_coordination_case(db, case, status='HANDED_OFF', owner_mode='MANUAL', stop_reason=code)
            w._settle_coordination_job(db, job, 'DONE')
            w._cancel_case_work(db, case['case_id'], COORDINATOR)
            w.audit(db, COORDINATOR, 'coordination_handoff', dict(case_id=case['case_id'], code=code))

    # 构建并运行可暂停恢复的协调状态图。供 run_once 调用。
    def _invoke(self, job):
        from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer
        from langgraph.checkpoint.sqlite import SqliteSaver
        from langgraph.graph import END, START, StateGraph
        from langgraph.types import Command, interrupt
        from langsmith import tracing_context
        from typing import TypedDict

        class State(TypedDict, total=False):
            ordinal: int
            route: str

        # 激活当前案件并设置起始步骤。在 _invoke 中作为回调使用。
        def load_context(state):
            return dict(ordinal=0, route=self._activate(job))

        # 执行本轮协调决策节点。在 _invoke 中作为回调使用。
        def decide(state):
            self._decide(job, state['ordinal'])
            return {}

        # 执行当前工具步骤并推进序号。在 _invoke 中作为回调使用。
        def execute_tool(state):
            return dict(route=self._execute(job, state['ordinal']), ordinal=state['ordinal']+1)

        # 暂停等待外部答复并在恢复时重新激活案件。在 _invoke 中作为回调使用。
        def wait(state):
            interrupt({'case_id': job['case_id']})
            return dict(ordinal=0, route=self._activate(job))

        graph = StateGraph(State)
        graph.add_node('load_context', load_context)
        graph.add_node('decide', decide)
        graph.add_node('execute_tool', execute_tool)
        graph.add_node('wait', wait)
        graph.add_edge(START, 'load_context')
        graph.add_edge('decide', 'execute_tool')
        routes = {'DECIDE':'decide', 'WAIT':'wait', 'END':END}
        for node in ('load_context','execute_tool','wait'):
            # 供状态图读取当前步骤给出的下一节点。
            graph.add_conditional_edges(node, lambda state: state['route'], routes)
        thread = f"{job['case_id']}:{job['ownership_epoch']}"
        config = {'configurable': {'thread_id':thread}, 'recursion_limit':40}
        with tracing_context(enabled=False), SqliteSaver.from_conn_string(str(self.checkpoint_path)) as saver:
            saver.serde = JsonPlusSerializer(allowed_msgpack_modules=[])
            application = graph.compile(checkpointer=saver)
            try:
                state = application.get_state(config)
            except (ValueError, TypeError, UnicodeError):
                w = self.workflow
                with w.connect() as db:
                    db.execute('BEGIN IMMEDIATE')
                    w._verify_coordination_lease(db, job)
                    w.audit(db, COORDINATOR, 'coordination_checkpoint_rebuilt',
                            dict(case_id=job['case_id'], event_id=job['event_id']))
                config['configurable']['thread_id'] = thread+':receipts'
                state = application.get_state(config)
            if state.interrupts and job['event']['type'] in ('CASE_CREATED','CASE_RESUMED'):
                return
            if state.interrupts:
                application.invoke(Command(resume=job['event_id']), config, durability='sync')
            elif state.next:
                result = application.invoke(None, config, durability='sync')
                if result.get('__interrupt__') and job['event']['type'] not in ('CASE_CREATED','CASE_RESUMED'):
                    application.invoke(Command(resume=job['event_id']), config, durability='sync')
            else:
                application.invoke({'ordinal':0}, config, durability='sync')

    # 载入案件并决定本轮起始路径。供 load_context、wait 调用。
    def _activate(self, job):
        w = self.workflow
        with w.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            case = w._verify_coordination_lease(db, job)
            resolve_policy(case['policy_version'],case['prompt_version'])
            event = job['event']
            if event['type'] == 'CHANGE_REVIEWED':
                reviewed = db.execute('SELECT status FROM request_changes WHERE id=?',
                                      (case['pending_change_id'],)).fetchone()
                if reviewed and reviewed['status']=='APPROVED':
                    w._save_coordination_case(db, case, status='READY_FOR_WORKFLOW', stop_reason=None)
                    return 'END'
                raise WorkflowError('CHANGE_NEEDS_STAFF', '变更需工作人员继续处理')
            record, revision, snapshot, entry = w._change_target(db, case['submission_id'], case['request_version'])
            if snapshot['site_id'] != case['site_id']:
                raise WorkflowError('SCOPE_DENIED', '个案站点已更新')
            if timestamp(entry['fit_input']['task']['time_window']['start'])<=timestamp(w.now()):
                raise WorkflowError('SERVICE_WINDOW_STARTED', '服务窗口已开始')
            if event['type']=='QUESTION_TIMEOUT':
                raise WorkflowError('NO_ANSWER_BEFORE_DEADLINE', '等待答复已到期')
            answer = w._coordination_reply(db, event)
            if answer:
                if case['status'] in ('WAITING_STAFF','WAITING_USER') and case.get('handled_answer_id')==answer['answer_id']:
                    return 'WAIT'
                if answer.get('source_role','FAMILY')=='CAREGIVER':
                    if answer['answer_type']!='ACCEPT_OPTION':
                        raise WorkflowError('CAREGIVER_UNAVAILABLE','护工未确认可考虑该时段，请转人工')
                else:
                    w._verify_coordination_respondent(db, record, entry['fit_input']['task'], answer)
                declined = answer['answer_type']=='DECLINE' or (
                    answer['answer_type']=='CONDITIONAL' and explicitly_declines(answer['raw']))
                if declined:
                    w._save_coordination_case(db,case,status='CLOSED',owner_mode='MANUAL',
                                              pending_question_id=None,stop_reason='REQUESTER_DECLINED')
                    w._cancel_case_work(db,case['case_id'],COORDINATOR)
                    return 'END'
                if answer['answer_type']=='CONDITIONAL':
                    if case.get('handled_answer_id')!=answer['answer_id']:
                        w._clarify_coordination_window(db,case,entry,answer)
                    return 'WAIT'
                if answer['answer_type']=='HANDOFF':
                    raise WorkflowError('REQUESTER_HANDOFF', '请求人工处理')
            elif case['status'] in ('WAITING_USER','WAITING_STAFF'):
                return 'WAIT'
            elif case.get('trigger_confirmation_id') and not case.get('trigger_condition_reviewed'):
                # A conditional proposal reply supplies context for staff. It does not
                # authorize changing the requirement or sending the text to a provider.
                raise WorkflowError('CONDITIONAL_PROPOSAL_REPLY', '请核实附条件答复并确认可调整范围')
            w._save_coordination_case(db, case, status='RUNNING', snapshot_revision=revision,
                                      model_route=getattr(self.model, 'route', 'fake'), pending_question_id=None)
            return 'DECIDE'

    # 生成受案件和需求版本约束的工具作用范围。供 _authorize_turn、_execute_step 调用。
    @staticmethod
    def _scope(case):
        return ToolScope(case['case_id'], case['version'], case['request_version'], case['site_id'],
                         case['submission_id'], frozenset(case['allowed_patch_fields']),
                         case['owner_mode'], case['ownership_epoch'])

    # 为案件事件中的步骤生成稳定标识。供 _previous_tool_turn、_decide 调用。
    @staticmethod
    def _key(job, ordinal):
        return f"{job['case_id']}:{job['event_id']}:{ordinal}"

    # 为同一步骤内的工具调用生成标识。供 _previous_tool_turn、_authorize_turn 调用。
    @staticmethod
    def _tool_key(key, index):
        return f'{key}:tool-{index+1}' if index else key

    # 读取上一步的工具调用记录。供 _decide 调用。
    def _previous_tool_turn(self, db, job, ordinal):
        if not ordinal:
            return None
        key = self._key(job,ordinal-1)
        row = db.execute("""SELECT body FROM coordination_steps WHERE case_id=?
            AND json_extract(body,'$.operation_id')=?""", (job['case_id'],key)).fetchone()
        if not row:
            return None
        step = json.loads(row['body'])
        if not step.get('provider_call'):
            return None
        turns = []
        for index, part in enumerate([step, *step.get('additional_tools', [])]):
            result = db.execute('SELECT result FROM tool_operations WHERE operation_id=?',
                                (self._tool_key(key,index),)).fetchone()
            if not result:
                raise WorkflowError('VERSION_CONFLICT', '上一轮工具回执不完整')
            turns.append(dict(call=part['provider_call'],receipt=json.loads(result['result'])))
        return turns[0] if len(turns)==1 else turns

    # 决定下一步协调动作并存储决策。供 CoordinationRunner._invoke.decide 调用。
    def _decide(self, job, ordinal):
        w = self.workflow
        key = self._key(job, ordinal)
        with w.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            case = w._verify_coordination_lease(db, job)
            if db.execute("""SELECT 1 FROM coordination_steps WHERE case_id=?
                             AND json_extract(body,'$.operation_id')=?""", (case['case_id'],key)).fetchone():
                return
            policy = resolve_policy(case['policy_version'],case['prompt_version'])
            if ordinal>=policy.decisions_per_activation or case['step_count']>=policy.decisions_per_case:
                raise WorkflowError('BUDGET_EXHAUSTED', '达到模型决策预算')
            db.execute('UPDATE coordination_jobs SET lease_until=? WHERE id=?',
                       ((timestamp(w.now())+timedelta(seconds=LEASE_SECONDS)).isoformat(),job['id']))
            answer = w._coordination_reply(db, job['event'])
            rows = db.execute('SELECT operation_id,result FROM tool_operations WHERE case_id=? ORDER BY rowid',
                              (case['case_id'],)).fetchall()
            prefix = key.rsplit(':',1)[0]+':'
            receipts = [json.loads(row['result']) for row in rows]
            event_receipts = [json.loads(row['result']) for row in rows if row['operation_id'].startswith(prefix)]
            remaining_tools = policy.tools_per_activation-len(event_receipts)
            if remaining_tools<=0:
                raise WorkflowError('BUDGET_EXHAUSTED', '达到本轮工具调用预算', 429)
            previous = self._previous_tool_turn(db, job, ordinal)
        facts = w.coordination_request_context(case['submission_id'], case['request_version'], COORDINATOR)
        public_answer = {k:answer[k] for k in ('answer_id','answer_type','option_id')} if answer else None
        available = tuple(TOOL_ARGUMENTS)
        retried_travel = False
        if answer and answer.get('source_role')=='CAREGIVER':
            action = dict(tool='ask_coordination_question',args=dict(recipient='REQUESTER',
                          question_type='OPTION_CHOICE',options=[answer['option_id']],fact_refs=[]))
        elif answer and answer['answer_type']=='TIME_WINDOW':
            if ordinal==0:
                patch = dict(answer['time_window'])
                if case['trigger']=='PREFERRED_WORKER_UNAVAILABLE' and facts.get('worker_preference'):
                    patch['worker_id'] = facts['worker_preference']['worker_id']
                action = dict(tool='simulate_request',args=dict(patch=patch))
            else:
                last = receipts[-1]['result']
                action = (dict(tool='ask_coordination_question',args=dict(recipient='REQUESTER',
                          question_type='OPTION_CHOICE',options=[last['simulation_id']],fact_refs=[]))
                          if last['options'] else dict(tool='handoff_to_staff',args=dict(reason_code='NO_FEASIBLE_OPTION')))
        elif not answer and case['trigger']=='PREFERRED_WORKER_UNAVAILABLE' and facts.get('worker_preference'):
            preference = facts['worker_preference']
            hypotheses = []
            if preference['alternate_window']:
                hypotheses.append(dict(preference['alternate_window'],worker_id=preference['worker_id']))
            if preference.get('alternate_worker_id'):
                hypotheses.append(dict(worker_id=preference['alternate_worker_id']))
            if ordinal<len(hypotheses):
                action = dict(tool='simulate_request',args=dict(patch=hypotheses[ordinal]))
            else:
                options = [item['result']['simulation_id'] for item in event_receipts if item['result']['options']]
                action = (dict(tool='ask_coordination_question',args=dict(recipient='REQUESTER',
                               question_type='OPTION_CHOICE',options=options,fact_refs=[preference['ref']]))
                          if options else dict(tool='handoff_to_staff',args=dict(reason_code='NO_FEASIBLE_OPTION')))
        elif not answer and (retry_patch := self._travel_retry_patch(facts, event_receipts, policy)):
            action = dict(tool='simulate_request',args=dict(patch=retry_patch))
            retried_travel = True
        else:
            action = self.model.decide(dict(facts=facts, results=receipts, answer=public_answer,
                                           previous_tool_turn=previous,facts_preloaded=True), available,
                                       budget=dict(case_id=case['case_id'],operation_id=key,
                                                   remaining_tools=remaining_tools,
                                                   policy_version=case['policy_version'],prompt_version=case['prompt_version'],
                                                   # 作为 fence 回调，在数据库操作时重新核验当前作业租约。
                                                   fence=lambda db:w._verify_coordination_lease(db,job)))
        with w.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            current = w._verify_coordination_lease(db, job)
            if current['version'] != case['version'] or w.state(db)[0] != facts['revision']:
                raise WorkflowError('VERSION_CONFLICT', '模型调用期间事实已经变化')
            parts = self._authorize_turn(case, key, action, remaining_tools)
            step_no = case['step_count']+1
            step = dict(parts[0], operation_id=key, input_hash=digest(facts), observed_revision=facts['revision'], step_no=step_no,
                        fact_refs=facts['diagnosis']['fact_refs'], model_version=case['model_route'], created_at=w.now())
            if len(parts)>1:
                step['additional_tools'] = parts[1:]
            if retried_travel:
                step['decision_basis'] = 'CURRENT_POSITION_TRAVEL'
            db.execute('INSERT INTO coordination_steps VALUES(?,?,?)', (case['case_id'],step_no,canonical(step)))
            w._save_coordination_case(db, case, step_count=step_no,
                                      fact_refs=sorted(set(case['fact_refs']) | set(step['fact_refs'])))

    # 针对通勤失败生成可重试的试算条件。供 _decide 调用。
    def _travel_retry_patch(self, facts, receipts, policy):
        """Try one full system-derived hypothesis after a narrowly scoped travel failure."""
        windows = facts.get('trial_windows', [])
        trials = [receipt['result'] for receipt in receipts if 'simulation_id' in (receipt.get('result') or {})]
        if not windows or len(trials)!=1 or trials[0]['options'] or policy.simulations_per_activation<2:
            return None
        with self.workflow.connect() as db:
            row = db.execute('SELECT body FROM simulations WHERE id=?',(trials[0]['simulation_id'],)).fetchone()
        if not row:
            return None
        trial = json.loads(row['body'])
        task = facts['task']
        patch = trial['patch']
        if (trial['code'] not in ('NO_CANDIDATE_IN_DOMAIN','PROVEN_INFEASIBLE_IN_SCOPE')
                or 'CURRENT_POSITION_TRAVEL' not in trial['reason_codes'] or trial['revision']!=facts['revision']
                or set(patch)-{'start','end','duration_minutes'}
                or patch.get('duration_minutes',task['duration_minutes'])!=task['duration_minutes']):
            return None
        start, end = (timestamp(patch.get(key,task['time_window'][key])) for key in ('start','end'))
        for window in windows:
            left,right = timestamp(window['start']),timestamp(window['end'])
            if left<=start and end<=right and (left<start or end<right):
                return window
        return None

    # 校验本轮工具动作的权限及参数。供 _decide 调用。
    def _authorize_turn(self, case, key, action, remaining_tools):
        batch = isinstance(action,dict) and set(action)=={'tool_calls'}
        actions = action['tool_calls'] if batch else [action]
        if not isinstance(actions,list) or not actions or len(actions)>remaining_tools:
            raise WorkflowError('BUDGET_EXHAUSTED', '工具数量超过本轮预算', 429)
        scope = self._scope(case)
        parts = []
        for index, item in enumerate(actions):
            if (not isinstance(item,dict) or not {'tool','args'}<=set(item)<= {'tool','args','provider_call'}
                    or (batch and not item.get('provider_call'))):
                raise WorkflowError('INVALID_TOOL_ARGUMENTS', '模型动作不符合契约', 422)
            call = authorize_tool_call(item['tool'], dict(case_id=scope.case_id, operation_id=self._tool_key(key,index),
                expected_case_version=scope.case_version, expected_request_version=scope.request_version,
                args=item['args']), scope)
            if index<len(actions)-1 and call.name in TOOL_STOPS_ACTIVATION:
                raise WorkflowError('INVALID_TOOL_ARGUMENTS', '询问、等待、保存草稿或接管必须是本批最后一项', 422)
            part = dict(action=call.name,args=call.args)
            if item.get('provider_call'):
                part['provider_call'] = item['provider_call']
            parts.append(part)
        return parts

    # 调度当前轮的工具步骤并确定下一节点。供 execute_tool 调用。
    def _execute(self, job, ordinal):
        w = self.workflow
        key = self._key(job, ordinal)
        with w.connect() as db:
            case = w._verify_coordination_lease(db, job)
            row = db.execute("""SELECT body FROM coordination_steps WHERE case_id=?
                             AND json_extract(body,'$.operation_id')=?""", (case['case_id'],key)).fetchone()
            step = json.loads(row['body'])
        parts = [step, *step.get('additional_tools', [])]
        for index, part in enumerate(parts):
            route = self._execute_step(job, self._tool_key(key,index), part, step, final=index==len(parts)-1)
            if route!='DECIDE':
                return route
        return 'DECIDE'

    # 执行单个获准工具动作并持久化结果。供 _execute 调用。
    def _execute_step(self, job, key, part, step, *, final):
        w = self.workflow
        with w.connect() as db:
            case = w._verify_coordination_lease(db, job)
            previous = db.execute('SELECT result FROM tool_operations WHERE operation_id=?', (key,)).fetchone()
            if previous:
                return json.loads(previous['result'])['route']
            self._verify_step_revision(db, step)
        name, args = part['action'], part['args']
        data = None
        if name in ('get_request_context','diagnose_unassigned','list_adjustable_options'):
            facts = w.coordination_request_context(case['submission_id'],case['request_version'],COORDINATOR,
                                                   args.get('calculation_id'))
            data = {'get_request_context':facts,'diagnose_unassigned':facts['diagnosis'],
                    'list_adjustable_options':facts['adjustable']}[name]
        if name=='simulate_request':
            with w.connect() as db:
                prefix = step['operation_id'].rsplit(':',1)[0]+':'
                count = db.execute("""SELECT COUNT(*) FROM tool_operations WHERE case_id=? AND tool_name='simulate_request'
                                     AND substr(operation_id,1,?)=?""",
                                  (case['case_id'],len(prefix),prefix)).fetchone()[0]
            policy = resolve_policy(case['policy_version'],case['prompt_version'])
            seconds = args.get('budget_seconds',policy.seconds_per_simulation)
            if count>=policy.simulations_per_activation or (
                    type(seconds) in (int,float) and seconds>policy.seconds_per_simulation):
                raise WorkflowError('BUDGET_EXHAUSTED', '达到本轮试算预算', 429)
            trial = w.simulate_request(dict(args, operation_id=key, submission_id=case['submission_id'],
                                       expected_request_version=case['request_version'],budget_seconds=seconds),
                                       # 作为 fence 回调，在数据库操作时重新核验当前作业租约。
                                       COORDINATOR, fence=lambda db: w._verify_coordination_lease(db,job))
            data = dict(simulation_id=trial['id'], code=trial['code'], options=[
                {k:a[k] for k in ('start','end')} for a in trial['assignments']], reserved=False)
        with w.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            case = w._verify_coordination_lease(db, job)
            self._verify_step_revision(db, step)
            w._simulation_submission(db, case['submission_id'], case['request_version'])
            route = 'DECIDE'
            if name=='simulate_request':
                w._save_coordination_case(db, case, attempted_simulation_ids=case['attempted_simulation_ids']+[data['simulation_id']])
            elif name=='ask_coordination_question':
                reply = w._coordination_reply(db,job['event'])
                if reply:
                    case['handled_answer_id'] = reply['answer_id']
                question = w._open_coordination_question(db, case, args)
                data, route = {k:question[k] for k in ('question_id','expires_at')}, 'WAIT'
            elif name=='save_change_draft':
                answer = w._coordination_reply(db, job['event'])
                if (not answer or answer.get('source_role','FAMILY')!='FAMILY' or answer['answer_id']!=args['answer_id']
                        or answer['answer_type']!='ACCEPT_OPTION' or answer['option_id']!=args['simulation_id']):
                    raise WorkflowError('CONSENT_REQUIRED', '须引用实际答复接受的选项')
                record, _, _, entry = w._change_target(db,case['submission_id'],case['request_version'])
                w._verify_coordination_respondent(db,record,entry['fit_input']['task'],answer)
                trial = db.execute('SELECT body FROM simulations WHERE id=?', (args['simulation_id'],)).fetchone()
                draft = w.save_request_change(dict(submission_id=case['submission_id'], expected_request_version=case['request_version'],
                                              patch=json.loads(trial['body'])['patch'], source_ref=answer['answer_id'],
                                              simulation_id=args['simulation_id']), COORDINATOR, connection=db)
                w._save_coordination_case(db, case, status='WAITING_STAFF', pending_change_id=draft['id'],
                                          handled_answer_id=answer['answer_id'])
                data, route = {'change_id':draft['id']}, 'WAIT'
            elif name=='register_wait':
                q = db.execute("SELECT body FROM coordination_questions WHERE id=? AND case_id=? AND status='AVAILABLE'",
                               (args['question_id'],case['case_id'])).fetchone()
                due = reply_deadline(json.loads(q['body']))[0] if q else None
                if due is None or due<=timestamp(w.now()) or due!=timestamp(args['expires_at']):
                    raise WorkflowError('INVALID_TOOL_ARGUMENTS', '须引用当前已发送且未到期的问题', 422)
                data, route = {'question_id':args['question_id']}, 'WAIT'
            elif name=='handoff_to_staff':
                reason = args['reason_code']
                if not isinstance(reason,str) or reason not in ('NO_FEASIBLE_OPTION','DATA_REQUIRED','REQUESTER_HANDOFF','UNCLEAR_REPLY'):
                    raise WorkflowError('INVALID_TOOL_ARGUMENTS', '请提供允许的接管理由', 422)
                w._save_coordination_case(db, case, status='HANDED_OFF', owner_mode='MANUAL', stop_reason=reason)
                data, route = {'reason_code':reason}, 'END'
            w._save_coordination_case(db, case, tool_call_count=case['tool_call_count']+1)
            outcome = dict(tool_result(self._scope(case), result=data, fact_refs=step['fact_refs']), route=route)
            db.execute('INSERT INTO tool_operations VALUES(?,?,?,?,?,?,?)',
                       (key,case['case_id'],name,digest(args),'DONE',canonical(outcome),w.now()))
            if final:
                step.update(outcome='OK', result_ref=step['operation_id'])
                db.execute('UPDATE coordination_steps SET body=? WHERE case_id=? AND step_no=?',
                           (canonical(step),case['case_id'],step['step_no']))
        return route

    # 核对工具步骤所依据的站点版本。供 _execute_step 调用。
    def _verify_step_revision(self, db, step):
        if 'observed_revision' in step and self.workflow.state(db)[0]!=step['observed_revision']:
            raise WorkflowError('VERSION_CONFLICT', '工具执行前站点资料已更新')

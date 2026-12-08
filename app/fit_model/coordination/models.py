"""DeepSeek tool-call transport for isolated, synthetic coordination demos."""

from datetime import timedelta, timezone
from dataclasses import replace
import json
import math
import re
from time import perf_counter, sleep
from urllib.error import HTTPError, URLError
from urllib.request import Request, build_opener
from uuid import uuid4

from ..agent.agent_model import (DEEPSEEK_ENDPOINT, DEEPSEEK_MODEL, NoRedirect, SYSTEM_PROMPT,
                           extraction_payload, parse_extraction_response)
from ..agent.agent_privacy import POLICY_VERSION as INTAKE_DATA_POLICY
from ..matching.engine import canonical, timestamp
from ..core.workflow_contracts import COORDINATOR, WorkflowError
from .contracts import TOOL_ARGUMENTS, TOOL_STOPS_ACTIVATION
from .policy import STABLE, resolve_policy
from .privacy import CoordinationPrivacy
from .simulation import PATCH_FIELDS, digest


USAGE_FIELDS = ('prompt_tokens','completion_tokens','prompt_cache_hit_tokens','prompt_cache_miss_tokens')
CAPABILITIES = dict(supports_tools=True, supports_json_object=True, supports_strict_schema=False,
                    supports_thinking_tools=True, usage_fields=USAGE_FIELDS)
IDENTIFIER = re.compile(r'[A-Za-z0-9_.:-]{1,160}')
BUSINESS_TZ = timezone(timedelta(hours=8))
RETRY_CODES = frozenset({'PROVIDER_RATE_LIMIT','PROVIDER_UNAVAILABLE'})
CONTEXT_TOOLS = frozenset({'get_request_context','diagnose_unassigned','list_adjustable_options'})

DESCRIPTIONS = {
    'get_request_context':'查询当前需求事实',
    'diagnose_unassigned':'查询已有计算的未安排原因',
    'list_adjustable_options':'查询可询问的调整字段',
    'simulate_request':'按指定条件做限定试算，结果尚未预留。原时段受限且有 unverified_trial_windows 时，优先复制其中一个完整窗口的 start 和 end，保留服务时长，由求解器安排具体开始时间。',
    'ask_coordination_question':'用已验证的试算选项询问当事人',
    'save_change_draft':'按实际接受的选项生成待提交草稿',
    'register_wait':'等待已发送问题的答复',
    'handoff_to_staff':'暂停自动协调并转工作人员',
}


# 生成指定协调工具的参数约束。供 outbound_tool_schema、_action 调用。
def tool_schema(name, adjustable):
    string = {'type':'string','maxLength':160}
    strings = {'type':'array','maxItems':12,'items':string}
    properties = dict(calculation_id=string, simulation_id=string, answer_id=string, question_id=string,
                      expires_at=string, options=strings, fact_refs=strings, recipient={'enum':['REQUESTER','SELECTED_CAREGIVER']},
                      question_type={'enum':['OPTION_CHOICE']},
                      reason_code={'enum':['NO_FEASIBLE_OPTION','DATA_REQUIRED','REQUESTER_HANDOFF','UNCLEAR_REPLY']},
                      scope={'enum':['TARGET_ONLY','SITE_IMPACT']}, backend={'enum':['EXACT_GRID','CP_SAT']},
                      budget_seconds={'type':'number','minimum':0,'maximum':3},
                      patch={'type':'object','additionalProperties':False,'properties':{
                          field: {'type':'integer','minimum':15,'maximum':1440} if field=='duration_minutes' else string
                          for field in sorted(PATCH_FIELDS & set(adjustable))}})
    required, optional = TOOL_ARGUMENTS[name]
    return dict(type='function',function=dict(name=name,description=DESCRIPTIONS[name],parameters=dict(
        type='object',additionalProperties=False,required=sorted(required),
        properties={key:properties[key] for key in sorted(required|optional)})))


# 按当前上下文生成可发给模型的工具定义。供 DeepSeekCoordinator.decide 调用。
def outbound_tool_schema(name, context):
    schema = tool_schema(name,context['adjustable'])
    parameters = schema['function']['parameters']
    properties = parameters['properties']
    answer = context.get('answer',{})
    simulations = [item['simulation_id'] for item in context['simulations'] if item['options']]
    references = dict(calculation_id=[context['diagnosis']['calculation']],
                      simulation_id=[answer.get('option_id')] if answer.get('answer_type')=='ACCEPT_OPTION' else [],
                      answer_id=[answer.get('answer_id')] if answer.get('answer_type')=='ACCEPT_OPTION' else [],
                      question_id=[item['question_id'] for item in context['questions']])
    for key, values in references.items():
        if key in properties:
            choices = [value for value in values if value is not None]
            if choices:
                properties[key] = dict(type='string',enum=choices)
            elif key in parameters['required']:
                return None
            else:
                del properties[key]
    if 'options' in properties:
        if not simulations:
            return None
        properties['options'] = dict(type='array',minItems=1,maxItems=3,items=dict(type='string',enum=simulations))
    if 'fact_refs' in properties:
        facts = context['diagnosis']['facts']
        if facts:
            properties['fact_refs']['items'] = dict(type='string',enum=facts)
        else:
            properties['fact_refs']['maxItems'] = 0
    if 'patch' in properties and 'worker_id' in properties['patch']['properties']:
        if context['required_worker']:
            properties['patch']['properties']['worker_id'] = dict(type='string',enum=[context['required_worker']])
        else:
            del properties['patch']['properties']['worker_id']
    return schema


# 递归核对工具参数与约束是否相符。供 _action 调用。
def _matches(value,schema):
    if 'enum' in schema:
        return value in schema['enum']
    kind = schema['type']
    if kind=='object':
        return (isinstance(value,dict) and set(schema.get('required',[]))<=set(value)<=set(schema['properties'])
                and all(_matches(item,schema['properties'][key]) for key,item in value.items()))
    if kind=='array':
        return (isinstance(value,list) and len(value)<=schema['maxItems'] and
                all(_matches(item,schema['items']) for item in value))
    if kind=='string':
        return isinstance(value,str) and 0<len(value)<=schema['maxLength']
    return (type(value) in ((int,) if kind=='integer' else (int,float)) and
            schema['minimum']<=value<=schema['maximum'] and math.isfinite(value))


# 解析对象键值并拒绝重复键。在 models._json 中作为回调使用。
def _unique_object(pairs):
    result = dict(pairs)
    if len(result)!=len(pairs):
        raise ValueError('duplicate JSON field')
    return result


# 解析带重复键检查的 JSON 数据。供 budget_status、_detect_alias_change 调用。
def _json(raw):
    return json.loads(raw,object_pairs_hook=_unique_object)


# 判断外部标识是否可安全保存。供 _settle、_action 调用。
def _safe_identifier(value):
    return value if isinstance(value,str) and IDENTIFIER.fullmatch(value) else None


class DeepSeekCoordinator:
    route = 'deepseek-coordinator'
    capabilities = CAPABILITIES
    available_policy_versions = (STABLE,)

    # 初始化协调模型客户端、限额与网络参数。创建 DeepSeekCoordinator 实例时调用。
    def __init__(self, workflow, config, *, daily_limit, case_limit=18, evaluation_limit=None,
                 opener=None, sleeper=sleep):
        if (not config.public_status()['configured'] or config.provider!='deepseek' or
                config.endpoint!=DEEPSEEK_ENDPOINT):
            raise WorkflowError('MODEL_CONFIGURATION','协调演示需要已配置的官方 DeepSeek Flash 接口',503)
        if type(daily_limit) is not int or daily_limit<1 or type(case_limit) is not int or case_limit<1:
            raise ValueError('positive coordination call budgets required')
        if evaluation_limit is not None and (type(evaluation_limit) is not int or evaluation_limit<1):
            raise ValueError('positive evaluation call budget required')
        self.workflow = workflow
        self.config = config
        self.daily_limit = daily_limit
        self.case_limit = case_limit
        self.evaluation_limit = evaluation_limit
        self.evaluation_source = 'LIVE_DEEPSEEK' if opener is None else 'MOCK_PROVIDER_TRANSPORT'
        self.opener = opener or build_opener(NoRedirect())
        self.sleeper = sleeper

    # 汇总当前协调模型的预算使用情况。处理时调用 timestamp。
    def budget_status(self):
        day = timestamp(self.workflow.now()).astimezone(BUSINESS_TZ).date().isoformat()
        with self.workflow.connect() as db:
            calls = db.execute("""SELECT status,created_at,body FROM model_calls WHERE business_day=?
                                  ORDER BY rowid DESC""",(day,)).fetchall()
            evaluation_calls = self._evaluation_call_count(db) if self.evaluation_limit is not None else None
        bodies = [_json(row['body']) for row in calls]
        estimates = [body.get('cost_upper_usd') for body in bodies]
        recent = [row['status'] for row in calls if row['status']!='RESERVED'][:3]
        circuit = len(recent)==3 and all(status in RETRY_CODES for status in recent)
        report = dict(business_day=day, calls_today=len(calls), daily_limit=self.daily_limit,
                    case_limit=self.case_limit, warning_80_percent=len(calls)*5>=self.daily_limit*4,
                    can_start_case=len(calls)<self.daily_limit and not circuit, circuit_open=circuit,
                    cost_upper_usd=sum(value for value in estimates if value is not None),
                    calls_without_cost=sum(value is None for value in estimates))
        report['recent_calls'] = [dict(status=row['status'], created_at=row['created_at'],
            **{key: body.get(key) for key in ('requested_model','returned_model','purpose','usage','cost_upper_usd')})
            for row, body in zip(calls[:20], bodies[:20])]
        report['alias_change'] = next((body['alias_change'] for body in bodies if body.get('alias_change')), None)
        if evaluation_calls is not None:
            report.update(evaluation_calls=evaluation_calls,evaluation_limit=self.evaluation_limit)
        return report

    # 统计评估用途已发生的模型调用。供 budget_status、_reserve 调用。
    @staticmethod
    def _evaluation_call_count(db):
        return db.execute("""SELECT COUNT(*) FROM model_calls
            WHERE json_extract(body,'$.purpose')='EVALUATE_EXTRACT'""").fetchone()[0]

    # 在外发模型请求之前预留调用额度。供 extract_for_evaluation、DeepSeekCoordinator.decide 调用。
    def _reserve(self, budget, payload, policy, *, purpose='COORDINATE'):
        w = self.workflow
        case_id, operation_id = budget['case_id'],budget['operation_id']
        now = w.now()
        day = timestamp(now).astimezone(BUSINESS_TZ).date().isoformat()
        with w.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            if budget.get('fence'):
                budget['fence'](db)
            if w.state(db)[1]['rules'].get('synthetic_demo') is not True:
                raise WorkflowError('MODEL_DATA_SCOPE','真实模型只用于明确标记的合成演示站点',403)
            if purpose=='EVALUATE_EXTRACT':
                if db.execute("""SELECT 1 FROM model_calls WHERE operation_id=?
                        AND json_extract(body,'$.purpose')='EVALUATE_EXTRACT' LIMIT 1""",
                        (operation_id,)).fetchone():
                    raise WorkflowError('EVALUATION_ALREADY_RESERVED','该评测已预留调用，请核对原账本',409)
                if self.evaluation_limit is not None and self._evaluation_call_count(db)>=self.evaluation_limit:
                    raise WorkflowError('EVALUATION_BUDGET_EXHAUSTED','本批次评测的总调用额度已用完',429)
            today = db.execute('SELECT COUNT(*) FROM model_calls WHERE business_day=?',(day,)).fetchone()[0]
            for_case = db.execute('SELECT COUNT(*) FROM model_calls WHERE case_id=?',(case_id,)).fetchone()[0]
            if today>=self.daily_limit or for_case>=self.case_limit:
                raise WorkflowError('MODEL_BUDGET_EXHAUSTED','协调调用预算已用完，请转人工',429)
            recent = db.execute("""SELECT status FROM model_calls WHERE business_day=? AND status!='RESERVED'
                                   ORDER BY rowid DESC LIMIT 3""",(day,)).fetchall()
            if len(recent)==3 and all(row['status'] in RETRY_CODES for row in recent):
                raise WorkflowError('MODEL_CIRCUIT_OPEN','模型连续不可用，请转人工',503)
            call_id = 'model-'+uuid4().hex
            body = dict(provider='deepseek',purpose=purpose,requested_model=policy.model,
                        payload_sha256=digest(payload),data_policy=policy.data_policy,policy_version=policy.version,
                        prompt_version=policy.prompt_version,tool_schema_version=policy.tool_schema_version,
                        warning_80_percent=(today+1)*5>=self.daily_limit*4)
            if purpose=='EVALUATE_EXTRACT':
                body['evaluation_source'] = self.evaluation_source
            body['request_parameters'] = {key:payload[key] for key in (
                'temperature','top_p','max_tokens','thinking','stream','response_format','tool_choice') if key in payload}
            body['request_parameters']['timeout_seconds'] = min(20,self.config.timeout)
            db.execute("INSERT INTO model_calls VALUES(?,?,?,?,'RESERVED',?,?)",
                       (call_id,case_id,operation_id,day,now,canonical(body)))
            return call_id, body

    # 结算调用状态并保存响应元数据。供 extract_for_evaluation、DeepSeekCoordinator.decide 调用。
    def _settle(self, call_id, body, status, envelope=None, provider_call_id=None):
        if envelope is not None:
            usage = envelope.get('usage')
            usage = usage if isinstance(usage,dict) else {}
            usage = {key:usage[key] for key in USAGE_FIELDS if type(usage.get(key)) is int and usage[key]>=0}
            estimate = None
            if 'prompt_tokens' in usage and 'completion_tokens' in usage:
                hit = min(usage['prompt_tokens'],usage.get('prompt_cache_hit_tokens',0))
                miss = usage['prompt_tokens']-hit
                # Peak-rate upper estimate in USD, independent of calendar holidays.
                estimate = (hit*0.006+miss*0.30+usage['completion_tokens']*1.20)/1_000_000
            body.update(usage=usage,returned_model=_safe_identifier(envelope.get('model')),
                        system_fingerprint=_safe_identifier(envelope.get('system_fingerprint')),
                        tool_call_id=_safe_identifier(provider_call_id),cost_upper_usd=estimate,
                        price_basis='deepseek-flash-peak-2026-11-11')
        with self.workflow.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            if status=='OK' and body.get('returned_model'):
                self._detect_alias_change(db, call_id, body)
            db.execute('UPDATE model_calls SET status=?,body=? WHERE id=?',(status,canonical(body),call_id))

    # 检查服务方返回的模型别名是否变化。供 _settle 调用。
    def _detect_alias_change(self, db, call_id, body):
        previous_row = db.execute("""SELECT body FROM model_calls WHERE status='OK'
            AND json_extract(body,'$.requested_model')=? AND json_extract(body,'$.purpose')=?
            AND json_extract(body,'$.returned_model') IS NOT NULL
            ORDER BY COALESCE(json_extract(body,'$.observed_at'),created_at) DESC, rowid DESC LIMIT 1""",
            (body['requested_model'],body['purpose'])).fetchone()
        body['observed_at'] = self.workflow.now()
        if previous_row is None:
            return
        previous = _json(previous_row['body'])
        fields = ('returned_model','system_fingerprint')
        changed = {key: dict(before=previous[key], after=body[key]) for key in fields
                   if previous.get(key) and body.get(key) and previous[key]!=body[key]}
        if changed:
            observation = dict(at=body['observed_at'], requested_model=body['requested_model'], changes=changed)
            body['alias_change'] = observation
            self.workflow.audit(db, COORDINATOR, 'model_alias_changed', dict(call_id=call_id, **observation))

    # 按评估预算执行需求提取并留存调用记录。处理时调用 resolve_policy。
    def extract_for_evaluation(self, context, budget, *, prompt=SYSTEM_PROMPT):
        """Use the intake protocol with a shared, bounded synthetic evaluation ledger."""
        policy = replace(resolve_policy(STABLE),version='intake-extraction-1',
                         prompt_version='intake-'+digest(prompt)[:12],
                         tool_schema_version='intake-json-1',data_policy=INTAKE_DATA_POLICY)
        payload = extraction_payload(context,policy.model,min(1024,self.config.max_tokens),'deepseek',prompt=prompt)
        if len(canonical(payload).encode())>24000:
            raise WorkflowError('MODEL_CONTEXT_BUDGET','评测上下文超过单次预算',429)
        call_id, metadata = self._reserve(budget,payload,policy,purpose='EVALUATE_EXTRACT')
        envelope = None
        try:
            envelope = self._timed_request(payload,metadata)
            result = parse_extraction_response(envelope)
        except WorkflowError as error:
            self._settle(call_id,metadata,error.code,envelope)
            raise
        except (ValueError,TypeError,KeyError,IndexError,AttributeError):
            self._settle(call_id,metadata,'INVALID_MODEL_OUTPUT',envelope)
            raise WorkflowError('INVALID_MODEL_OUTPUT','模型返回格式无效',502) from None
        self._settle(call_id,metadata,'OK',envelope)
        return result,metadata

    # 在可用工具和预算内向模型请求下一步协调动作。处理时调用 resolve_policy。
    def decide(self, context, allowed_tools, budget=None):
        policy = resolve_policy(budget.get('policy_version',STABLE),budget.get('prompt_version'))
        if policy.version not in self.available_policy_versions:
            raise WorkflowError('COORDINATION_POLICY_UNAVAILABLE','该策略尚未通过云端协调验收，请交工作人员处理')
        if policy.model!=DEEPSEEK_MODEL:
            raise WorkflowError('COORDINATION_POLICY_UNAVAILABLE','个案策略所需的模型未配置')
        privacy = CoordinationPrivacy()
        minimized = privacy.project(context)
        names = [name for name in allowed_tools if name in TOOL_ARGUMENTS]
        if context.get('facts_preloaded'):
            names = [name for name in names if name not in CONTEXT_TOOLS]
        tools = [schema for name in names if (schema:=outbound_tool_schema(name,minimized)) is not None]
        if not tools:
            raise WorkflowError('COORDINATION_TOOLS_UNAVAILABLE','当前没有可用的协调工具，请交工作人员核对')
        schemas = {tool['function']['name']:tool['function']['parameters'] for tool in tools}
        payload = dict(model=policy.model,thinking={'type':'disabled'},stream=False,
                       max_tokens=min(512,self.config.max_tokens),tools=tools,tool_choice='required',
                       messages=[{'role':'system','content':policy.prompt},
                                 {'role':'user','content':canonical(minimized)}])
        previous = context.get('previous_tool_turn')
        if previous:
            turns = previous if isinstance(previous, list) else [previous]
            payload['messages'].extend(self._tool_messages(turns, minimized, privacy))
        if len(canonical(payload).encode())>24000:
            raise WorkflowError('MODEL_CONTEXT_BUDGET','协调上下文超过单次预算',429)
        for attempt in range(2):
            call_id, body = self._reserve(budget,payload,policy)
            envelope = None
            provider_ids = []
            try:
                envelope = self._timed_request(payload,body)
                choice = envelope['choices'][0]
                calls = choice['message'].get('tool_calls')
                limit = min(policy.tools_per_activation, budget.get('remaining_tools', policy.tools_per_activation))
                if choice['finish_reason']!='tool_calls' or not isinstance(calls,list) or not calls:
                    raise ValueError('tool calls required')
                if len(calls)>limit:
                    raise WorkflowError('BUDGET_EXHAUSTED','模型返回的工具数量超过本轮预算',429)
                actions = []
                for tool in calls:
                    action = self._action(tool, schemas, minimized['adjustable'], privacy)
                    provider_ids.append(action['provider_call']['id'])
                    actions.append(action)
                if len(set(provider_ids)) != len(provider_ids) or any(
                        action['tool'] in TOOL_STOPS_ACTIVATION for action in actions[:-1]):
                    raise ValueError('invalid tool call order or identifiers')
            except (ValueError, KeyError, TypeError, IndexError, AttributeError):
                error = WorkflowError('INVALID_MODEL_OUTPUT','模型返回格式无效',502)
            except WorkflowError as failure:
                error = failure
            else:
                body['tool_call_ids'] = provider_ids
                self._settle(call_id,body,'OK',envelope,provider_ids[0])
                return actions[0] if len(actions)==1 else {'tool_calls':actions}
            self._settle(call_id,body,error.code,envelope,next(iter(provider_ids),None))
            if attempt or error.code not in RETRY_CODES|{'INVALID_MODEL_OUTPUT'}:
                raise error
            if error.code=='INVALID_MODEL_OUTPUT':
                payload['messages'][0]['content'] += '请严格遵守工具参数定义，仅调用一个工具。'
            else:
                self.sleeper(0.5)

    # 校验模型选择的工具并还原本地参数。供 DeepSeekCoordinator.decide 调用。
    @staticmethod
    def _action(tool, schemas, adjustable, privacy):
        identifier = _safe_identifier(tool.get('id'))
        if not identifier or tool['type']!='function':
            raise ValueError('invalid function call')
        name = tool['function']['name']
        if not isinstance(name,str) or name not in schemas:
            raise WorkflowError('TOOL_FORBIDDEN','该工具未向协调 Agent 开放',403)
        arguments = _json(tool['function']['arguments'])
        if not _matches(arguments,tool_schema(name,adjustable)['function']['parameters']):
            raise ValueError('invalid arguments')
        restored = privacy.restore_arguments(name,arguments)
        if not _matches(arguments,schemas[name]):
            raise WorkflowError('SCOPE_DENIED','工具参数超出当前公开的事实和选项范围',403)
        if name=='simulate_request':
            for field in {'start','latest_start','end'} & arguments['patch'].keys():
                arguments['patch'][field] = timestamp(arguments['patch'][field]).isoformat()
        if 'expires_at' in arguments:
            arguments['expires_at'] = timestamp(arguments['expires_at']).isoformat()
        return dict(tool=name,args=restored,provider_call=dict(
            id=identifier,type='function',function=dict(name=name,arguments=canonical(arguments))))

    # 将既往工具动作和结果编成模型消息。供 DeepSeekCoordinator.decide 调用。
    @staticmethod
    def _tool_messages(turns, minimized, privacy):
        messages = [{'role':'assistant','content':None,'tool_calls':[turn['call'] for turn in turns]}]
        for turn in turns:
            call, receipt = turn['call'], turn['receipt']
            name, result = call['function']['name'], receipt['result']
            summary = {'ok':receipt['ok']}
            if name=='simulate_request':
                summary['simulation'] = next(item for item in minimized['simulations']
                    if item['simulation_id']==privacy.alias('SIM',result['simulation_id']))
            elif name in ('ask_coordination_question','register_wait'):
                summary['question'] = next(item for item in minimized['questions']
                    if item['question_id']==privacy.alias('QUESTION',result['question_id']))
            elif name=='get_request_context':
                summary['facts'] = {key:minimized[key] for key in ('as_of','service_type','window','duration_minutes',
                                                                  'required_worker','adjustable','diagnosis')}
            elif name=='diagnose_unassigned':
                summary['diagnosis'] = minimized['diagnosis']
            elif name=='list_adjustable_options':
                summary['adjustable'] = minimized['adjustable']
            messages.append({'role':'tool','tool_call_id':call['id'],'content':canonical(summary)})
        return messages

    # 记录模型请求耗时及调用情况。供 extract_for_evaluation、DeepSeekCoordinator.decide 调用。
    def _timed_request(self, payload, ledger):
        began = perf_counter()
        try:
            return self._request(payload)
        finally:
            ledger['model_seconds'] = perf_counter()-began

    # 向协调模型服务发送请求并验证响应。供 _timed_request 调用。
    def _request(self,payload):
        request = Request(DEEPSEEK_ENDPOINT,data=canonical(payload).encode(),
                          headers={'Content-Type':'application/json','Accept':'application/json',
                                   'Authorization':'Bearer '+self.config.api_key})
        try:
            with self.opener.open(request,timeout=min(20,self.config.timeout)) as response:
                raw = response.read(262145)
            if len(raw)>262144:
                raise ValueError('oversize provider response')
            value = _json(raw)
            if not isinstance(value,dict):
                raise ValueError('invalid provider response')
            return value
        except HTTPError as error:
            if error.code in (401,403):
                raise WorkflowError('MODEL_CONFIGURATION','请检查 DeepSeek 接口授权',503) from None
            if error.code==429:
                raise WorkflowError('PROVIDER_RATE_LIMIT','模型服务限流',429) from None
            if error.code>=500:
                raise WorkflowError('PROVIDER_UNAVAILABLE','模型服务暂不可用',503) from None
            raise WorkflowError('MODEL_REQUEST_REJECTED','模型供应商拒绝了当前调用',502) from None
        except (URLError, TimeoutError, ConnectionError, OSError):
            raise WorkflowError('PROVIDER_UNAVAILABLE','模型连接暂不可用',503) from None

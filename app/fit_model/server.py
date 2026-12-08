"""Loopback-only 01-06 workbench with automatic local operator identity."""
import argparse
import errno
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import logging
import re
import socket
import sqlite3
from pathlib import Path
from http.cookies import SimpleCookie
from threading import Event, Thread
from urllib.parse import parse_qs, urlsplit
from .matching.engine import InputError
from .matching.questions import select_questions, record_answer
from .matching.storage import RunStore
from .workflow import Workflow
from .core.workflow_base import sqlite_busy
from .core.workflow_contracts import WorkflowError
from .travel.travel_jobs import TravelJobs
from .web.http_routes import STATIC_FILES, WORKFLOW_ROUTES, workflow_routes
from .travel.maps import MapError
from .web.public_errors import public_error_message
from .web.agent_http import agent_get, agent_post
from .matching.care_skills import INDIVIDUAL_SKILLS, SKILL_GROUPS
from .matching.languages import ALIASES

PACKAGE_ROOT = Path(__file__).resolve().parent
ROOT = PACKAGE_ROOT.parent
FRONTEND = PACKAGE_ROOT / 'frontend'
CHANGE_PATH = re.compile(r'/request-changes/(change-[0-9a-f]{32})(?:/(submit|review|withdraw))?')
CASE_PATH = re.compile(r'/coordination/cases/(coord-[0-9a-f]{32})(?:/(answers|verified-answer|read|pause|handoff|resume|close))?')
COORDINATION_WORKBENCH_OPERATIONS = {'/coordination/cases':'create','/coordination/settings':'settings',
                                    '/coordination/policy-releases':'release'}
FEEDBACK_REVIEW_PATH = re.compile(r'/service-feedback/(feedback-[0-9a-f]{32})/review')
EVIDENCE_RECEIPT_OPERATIONS = {'/service-feedback/submissions':'submit','/services/fulfillment-review':'fulfillment',
                               '/evidence/publish':'publish','/evidence/revoke':'revoke'}


# 循环处理自动排班恢复、确认提交等后台作业。在 serve_site 中作为回调使用。
def run_business_jobs(workflow, stop):
    while not stop.is_set():
        processes = (workflow._process_confirmation_jobs, workflow._recover_task_automation, workflow._process_personnel_jobs, workflow._process_conflict_review)
        for process in processes:
            try:
                process()
            except Exception as error:
                logging.getLogger(__name__).warning('%s failed: %s', process.__name__, type(error).__name__)
        stop.wait(2)


# 循环驱动协调执行器处理案件。在 serve_site 中作为回调使用。
def run_coordination_jobs(runner, stop):
    while not stop.is_set():
        try:
            runner.run_once()
        except Exception as error:
            logging.getLogger(__name__).warning('Coordination worker failed: %s',type(error).__name__)
        stop.wait(2)


class CareHTTPServer(ThreadingHTTPServer):
    # Windows SO_REUSEADDR permits two processes to bind the same port, causing
    # requests to reach stale code. Reserve the listener exclusively instead.
    allow_reuse_address = not hasattr(socket, 'SO_EXCLUSIVEADDRUSE')

    # 配置并绑定站点监听地址。由 HTTP 服务器初始化流程调用。
    def server_bind(self):
        if hasattr(socket, 'SO_EXCLUSIVEADDRUSE'):
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()


# 注册业务路由并构造站点 HTTP 请求处理类。供 serve_site 调用。
def handler(store, workflow=None, coordination_runner=None):
    from .coordination.policy import POLICIES

    travel_jobs = TravelJobs(workflow) if workflow else None
    routes = workflow_routes(workflow, travel_jobs) if workflow else {}
    policy_versions = getattr(getattr(coordination_runner,'model',None),'available_policy_versions',POLICIES)

    # 判断当前案件能否使用相应协调策略。供 get_page、do_POST 调用。
    def policy_available(case):
        policy = POLICIES.get(case.get('policy_version'))
        return bool(policy and policy.version in policy_versions and case.get('prompt_version')==policy.prompt_version)

    class Handler(BaseHTTPRequestHandler):
        # 校验请求的主机信息。供 get_page、do_POST 调用。
        def valid_host(self):
            host=self.headers.get('Host','').split(':')[0]
            if workflow and host not in ('127.0.0.1','localhost'):
                self.respond(403,{'error':'HOST_DENIED'});return False
            if workflow and self.client_address[0] not in ('127.0.0.1', '::1'):
                self.respond(403,{'error':'LOCAL_ACCESS_ONLY'});return False
            return True
        # 确定本次请求使用的操作者身份。供 require_account、get_page 调用。
        def operator(self):
            # Management is a shared local workspace. Only personal/shared
            # intake routes use the caregiver session to identify their owner.
            personal=self.path.startswith('/caregiver/')
            shared=self.path.startswith(('/intake/workers','/intake/certificates','/intake/history/'))
            portal=self.headers.get('X-Workbench-Portal')
            admin_page=self.headers.get('Referer','').startswith(f"http://{self.headers.get('Host')}/workflow/admin")
            if not personal and (not shared or portal=='admin' or (not portal and admin_page)):
                return 'local-admin'
            account=self.current_account()
            return account['id'] if account else 'local-admin'
        # 从请求 Cookie 中读取会话令牌。供 current_account、do_POST 调用。
        def session_token(self):
            cookie=SimpleCookie()
            try:cookie.load(self.headers.get('Cookie',''))
            except Exception:return ''
            return cookie['care_session'].value if 'care_session' in cookie else ''
        # 按令牌查找当前登录账号。供 operator、require_account 调用。
        def current_account(self):
            return workflow.session_account(self.session_token()) if workflow else None
        # 核验登录状态以及入口所需角色。供 get_page、do_POST 调用。
        def require_account(self, role=None):
            if role=='ADMIN' or (role is None and self.operator()=='local-admin' and self.headers.get('X-Workbench-Portal')!='caregiver'):
                return dict(id='local-admin',role='ADMIN')
            account=self.current_account()
            if not account:raise WorkflowError('LOGIN_REQUIRED','请先登录',401)
            if role and account['role']!=role:raise WorkflowError('FORBIDDEN','请用对应的个人账号登录后操作',403)
            return account
        # 核对写请求的来源。供 get_page、do_POST 调用。
        def valid_origin(self):
            origin = self.headers.get('Origin')
            if (origin and origin != f"http://{self.headers.get('Host')}") or self.headers.get('Sec-Fetch-Site') == 'cross-site':
                self.respond(403, {'error': 'CROSS_ORIGIN_DENIED'});return False
            return True
        # 设置响应头并发送页面、数据或文件。供 valid_host、valid_origin 调用。
        def respond(self, status, value, content_type="application/json; charset=utf-8"):
            body = value if isinstance(value, bytes) else value.encode() if isinstance(value, str) else json.dumps(value, ensure_ascii=False, allow_nan=False).encode()
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            if hasattr(self,'session_cookie'):self.send_header('Set-Cookie',self.session_cookie)
            self.end_headers()
            self.wfile.write(body)

        # 将错误整理为界面可读的响应。供 respond_workflow_error、do_GET 调用。
        def respond_error(self, status, code, detail=None, user_message=None, *, retryable=None, current_version=None, field=None):
            message=public_error_message(code,detail,user_message)
            personal=self.path.startswith(('/caregiver/','/agent/')) or self.headers.get('X-Workbench-Portal')=='caregiver'
            if personal:
                logger=logging.getLogger(__name__)
                log=logger.warning if user_message else logger.info
                log('Caregiver request failed: path=%s code=%s detail=%s',self.path,code,detail)
            result = dict(error=code,code=code,detail=message if personal else detail,user_message=message,
                          retryable=status in (429,503) if retryable is None else retryable,
                          current_version=current_version)
            if field is not None:
                result['field'] = field
            self.respond(status, result)

        # 把业务异常转换成对应状态码的错误响应。供 do_GET、do_POST 调用。
        def respond_workflow_error(self, error):
            self.respond_error(error.status,error.code,error.detail,retryable=error.retryable,
                               current_version=error.current_version)

        # 接收读取请求并统一处理异常。由 HTTP 服务器在收到 GET 请求时调用，交给 get_page 分发。
        def do_GET(self):
            try:self.get_page()
            except WorkflowError as exc:self.respond_workflow_error(exc)
            except sqlite3.OperationalError as exc:
                if not sqlite_busy(exc):raise
                self.respond_error(503,'SQLITE_BUSY',user_message='站点数据暂时繁忙，请稍后刷新。')

        # 按请求路径返回页面、静态资源或业务查询结果。供 do_GET 调用。
        def get_page(self):
            if not self.valid_host():return
            page_path = self.path.split('?', 1)[0].rstrip('/') or '/'
            if workflow and page_path.startswith(('/auth/','/agent/','/family/','/caregiver/','/public/','/system/','/intake/','/maps/')):
                if not self.valid_origin():return
            if workflow and page_path in ('/workflow/elder/agent','/workflow/admin/agent'):
                self.respond(200,(FRONTEND / 'agent' / 'agent.html').read_text(encoding='utf-8'),'text/html; charset=utf-8');return
            if workflow and page_path=='/workflow/elder/reschedule':
                if (self.current_account() or {}).get('role')!='FAMILY':
                    self.send_response(302);self.send_header('Location','/workflow/elder/login');self.end_headers();return
                self.respond(200,(FRONTEND/'agent'/'reschedule.html').read_text(encoding='utf-8'),'text/html; charset=utf-8');return
            if workflow and page_path in ('/workflow/elder/coordination','/workflow/admin/coordination','/workflow/caregiver/coordination'):
                if page_path.startswith('/workflow/elder') and (self.current_account() or {}).get('role')!='FAMILY':
                    self.send_response(302);self.send_header('Location','/workflow/elder/login');self.end_headers();return
                if page_path.startswith('/workflow/caregiver') and (self.current_account() or {}).get('role')!='CAREGIVER':
                    self.send_response(302);self.send_header('Location','/workflow/login');self.end_headers();return
                if page_path=='/workflow/admin/coordination' and '?' not in self.path:
                    self.respond(200,(FRONTEND/'coordination'/'conflicts.html').read_text(encoding='utf-8'),'text/html; charset=utf-8');return
                self.respond(200,(FRONTEND / 'coordination' / 'coordination.html').read_text(encoding='utf-8'),'text/html; charset=utf-8');return
            if workflow and page_path.startswith('/agent/'):
                agent_get(self,workflow,page_path);return
            if workflow and page_path=='/auth/session':
                with workflow.connect() as db:initialized=bool(db.execute("SELECT 1 FROM accounts WHERE role='ADMIN'").fetchone())
                self.respond(200,dict(account=self.current_account(),admin_initialized=initialized));return
            if workflow and page_path=='/workflow/admin/login':
                self.send_response(302);self.send_header('Location','/workflow/admin');self.end_headers();return
            if workflow and page_path in ('/workflow/login','/workflow/elder/login'):
                self.respond(200,(FRONTEND / 'auth' / 'auth.html').read_text(encoding='utf-8'),'text/html; charset=utf-8');return
            if workflow and page_path=='/caregiver/state':
                account=self.require_account('CAREGIVER')
                self.respond(200,workflow.caregiver_state(account['id']));return
            if workflow and page_path=='/family/state':
                account=self.require_account('FAMILY')
                self.respond(200,workflow.family_state(account['id']));return
            change_route = CHANGE_PATH.fullmatch(page_path)
            case_route = CASE_PATH.fullmatch(page_path)
            if workflow and page_path in COORDINATION_WORKBENCH_OPERATIONS:
                query = parse_qs(urlsplit(self.path).query,keep_blank_values=True)
                if 'request_id' in query:
                    if not self.valid_origin():return
                    actor = (self.current_account() or self.require_account('ADMIN'))['id']
                    self.respond(200,workflow.coordination_workbench_receipt(
                        COORDINATION_WORKBENCH_OPERATIONS[page_path],query['request_id'][0],actor));return
            if workflow and ((case_route and case_route[2]) or (change_route and change_route[2])):
                if not self.valid_origin():return
                actor = (self.current_account() or self.require_account('ADMIN'))['id']
                request_id = parse_qs(urlsplit(self.path).query).get('request_id',[''])[0]
                if case_route:
                    action = 'coordination_answer' if case_route[2] in ('read','answers') else 'coordination_manage'
                    object_key, object_id = 'case_id',case_route[1]
                else:
                    action = 'intake_review' if change_route[2]=='review' else 'request_change_submit'
                    object_key, object_id = 'change_id',change_route[1]
                self.respond(200,workflow.coordination_operation_recorded(
                    action,object_key,object_id,request_id,actor));return
            if workflow and page_path=='/coordination/conflicts':
                if not self.valid_origin():return
                actor=(self.current_account() or self.require_account('ADMIN'))['id']
                self.respond(200,workflow.conflict_list(actor));return
            if workflow and page_path=='/coordination/budget':
                if not self.valid_origin():return
                actor = (self.current_account() or self.require_account('ADMIN'))['id']
                workflow.allow(actor,'coordination_manage')
                budget_status = getattr(coordination_runner.model,'budget_status',None) if coordination_runner else None
                budget = budget_status() if budget_status else {'enabled':False}
                self.respond(200,dict(budget,worker_available=coordination_runner is not None));return
            if workflow and page_path=='/coordination/policy-releases':
                if not self.valid_origin():return
                actor = (self.current_account() or self.require_account('ADMIN'))['id']
                self.respond(200,workflow.coordination_policy_releases(actor,available_versions=policy_versions));return
            if workflow and (page_path=='/coordination/cases' or (case_route and not case_route[2])):
                if not self.valid_origin():return
                actor = (self.current_account() or self.require_account('ADMIN'))['id']
                if case_route:
                    detail = workflow.coordination_case_state(case_route[1],actor)
                    if 'staff_summary' in detail:
                        detail['policy_available'] = policy_available(detail['case'])
                    self.respond(200,detail);return
                query = parse_qs(urlsplit(self.path).query)
                filters = {key: query[key][0] for key in ('status','created_from','created_to') if key in query}
                for key in ('limit','cursor'):
                    if key in query:
                        value = query[key][0]
                        if not re.fullmatch(r'[0-9]{1,19}', value):
                            raise WorkflowError('INVALID_INPUT','个案分页参数无效',422)
                        filters[key] = int(value)
                self.respond(200,workflow.coordination_case_list(actor, **filters));return
            if workflow and page_path=='/request-changes':
                if not self.valid_origin():return
                actor = (self.current_account() or self.require_account('ADMIN'))['id']
                query = parse_qs(urlsplit(self.path).query)
                if query.get('view') == ['pending'] and 'submission_id' not in query and 'request_id' not in query:
                    self.respond(200,workflow.request_change_review_queue(actor));return
                submission_id = query.get('submission_id',[''])[0]
                if not 0 < len(submission_id) <= 160:
                    raise WorkflowError('INVALID_INPUT','请选择服务需求',422)
                if 'request_id' in query:
                    self.respond(200,workflow.coordination_operation_recorded(
                        'request_change_submit','submission_id',submission_id,query['request_id'][0],actor));return
                self.respond(200,workflow.request_change_overview(submission_id,actor));return
            if workflow and change_route and change_route[2] is None:
                if not self.valid_origin():return
                actor = (self.current_account() or self.require_account('ADMIN'))['id']
                self.respond(200,workflow.request_change_state(change_route[1],actor));return
            if workflow and page_path=='/coordination/simulations':
                if not self.valid_origin():return
                actor = (self.current_account() or self.require_account('ADMIN'))['id']
                operation_id = parse_qs(urlsplit(self.path).query).get('operation_id', [''])[0]
                self.respond(200,workflow.simulation_receipt(operation_id,actor));return
            feedback_route = FEEDBACK_REVIEW_PATH.fullmatch(page_path)
            if workflow and (feedback_route or page_path in EVIDENCE_RECEIPT_OPERATIONS):
                if not self.valid_origin():return
                actor = (self.current_account() or self.require_account('ADMIN'))['id']
                query = parse_qs(urlsplit(self.path).query,keep_blank_values=True)
                operation = 'verify' if feedback_route else EVIDENCE_RECEIPT_OPERATIONS[page_path]
                self.respond(200,workflow.evidence_operation_recorded(operation,query.get('request_id',[''])[0],actor,
                    feedback_id=feedback_route[1] if feedback_route else None,kind=query.get('kind',[None])[0]));return
            if workflow and (page_path=='/evidence/runs' or page_path.startswith('/evidence/comparisons/')):
                if not self.valid_origin():return
                if (self.current_account() or {}).get('role') in ('FAMILY', 'CAREGIVER'):
                    raise WorkflowError('FORBIDDEN','此操作需要工作人员权限',403)
                actor=self.require_account('ADMIN')['id']
                if page_path=='/evidence/runs':
                    task_id=parse_qs(urlsplit(self.path).query).get('task_id',[''])[0]
                    self.respond(200,workflow.calculation_runs(task_id,actor));return
                self.respond(200,workflow.calculation_comparison(page_path.rsplit('/',1)[-1],actor));return
            if workflow and page_path=='/public/state':
                # The anonymous landing page never exposes personal applications.
                self.respond(200,dict(intake=[],revision=0,snapshot=None,assignments=[],services=[],
                    proposals=[],confirmations=[],outbox=[],admission_checks={},audit_count=0,server_time=workflow.now()));return
            if workflow and page_path.startswith(('/system/','/intake/','/maps/','/fit/')) and (self.current_account() or {}).get('role')=='FAMILY':
                raise WorkflowError('AGENT_FORBIDDEN','请通过需求助手查看自己有权访问的资料。',403)
            if workflow and not (page_path.startswith('/workflow') or page_path.startswith('/static/') or page_path in ('/','/health','/example')):
                self.require_account(None if page_path.startswith('/intake/history/') or page_path.startswith('/intake/certificates/') else 'ADMIN')
            if workflow and page_path.startswith('/maps/jobs/'):
                if not self.valid_origin():return
                data = travel_jobs.get(page_path.rsplit('/',1)[-1])
                if data:self.respond(200,data)
                else:self.respond(404,dict(error='UNKNOWN_TRAVEL_JOB',detail='后台已重启或查询记录已清理，请重新生成排班建议'))
                return
            if workflow and page_path.startswith('/intake/certificates/'):
                if not self.valid_origin():return
                photo = workflow.certificate(page_path.rsplit('/', 1)[-1], self.operator())
                if photo:self.respond(200, photo[0], photo[1])
                else:self.respond(404, {'error':'NOT_FOUND'})
                return
            if workflow and page_path.startswith('/intake/history/'):
                if not self.valid_origin():return
                self.respond(200, workflow.profile_history(page_path.rsplit('/', 1)[-1], self.operator()))
                return
            if page_path in STATIC_FILES:
                filename, content_type = STATIC_FILES[page_path]
                self.respond(200, (PACKAGE_ROOT / filename).read_text(encoding='utf-8'), content_type)
                return
            if workflow and page_path in WORKFLOW_ROUTES:
                if page_path.startswith('/workflow/elder') or page_path in ('/workflow/requests','/workflow/request-records'):
                    account=self.current_account()
                    if not account or account['role']!='FAMILY':
                        self.send_response(302);self.send_header('Location','/workflow/elder/login');self.end_headers();return
                caregiver=page_path.startswith('/workflow/caregiver') or page_path=='/workflow/workers'
                if caregiver:
                    account=self.current_account()
                    if not account or account['role']!='CAREGIVER':
                        self.send_response(302);self.send_header('Location','/workflow/login');self.end_headers();return
                page = (FRONTEND / 'workbench' / 'workflow.html').read_text(encoding='utf-8')
                catalog = json.dumps(dict(groups=SKILL_GROUPS, individual=INDIVIDUAL_SKILLS)).replace('<', '\\u003c')
                languages = json.dumps(ALIASES).replace('<', '\\u003c')
                page = page.replace('{"groups":{},"individual":[]}', catalog, 1)
                page = page.replace('id="language-catalog" type="application/json">{}',
                                    'id="language-catalog" type="application/json">'+languages, 1)
                self.respond(200,page,'text/html; charset=utf-8')
                return
            if workflow and self.path == '/system/example':
                from examples.workflow_example import live_example
                self.respond(200,live_example(workflow.now()));return
            if workflow and self.path == '/system/state':
                if not self.valid_origin():return
                try:self.respond(200,workflow.inspect(self.operator()))
                except WorkflowError as exc:self.respond(exc.status,dict(error=exc.code,detail=exc.detail))
                return
            if self.path == "/":
                self.respond(200, (FRONTEND / 'matching_demo' / 'index.html').read_text(encoding="utf-8"), "text/html; charset=utf-8")
            elif self.path == "/health": self.respond(200, {"status": "ok", "scope": "01-06" if workflow else "01-03", "mode": "local-prototype"})
            elif self.path == "/example": self.respond(200, json.loads((ROOT / "examples" / "t1.json").read_text(encoding="utf-8")))
            else: self.respond(404, {"error": "NOT_FOUND"})

        # 校验写请求并按路径交给相应业务函数。由 HTTP 服务器在收到 POST 请求时调用，再按路径分发业务操作。
        def do_POST(self):
            if not self.valid_host():return
            if not self.valid_origin():return
            if workflow and self.headers.get_content_type() != 'application/json':
                self.respond(415, {'error': 'JSON_REQUIRED'})
                return
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if not 0 < length <= 2_000_000:
                    self.respond(413, {"error": "INVALID_BODY_SIZE"})
                    return
                # 供 json.loads 拒绝写请求中的非标准数值常量。
                payload = json.loads(self.rfile.read(length), parse_constant=lambda v: (_ for _ in ()).throw(ValueError(v)))
                if not isinstance(payload,dict):
                    raise InputError('请求内容须为对象')
                if workflow and self.path.startswith('/agent/'):
                    agent_post(self,workflow,payload);return
                if workflow and self.path=='/coordination/conflicts/review':
                    actor=(self.current_account() or self.require_account('ADMIN'))['id']
                    self.respond(200,workflow.review_conflict(payload,actor));return
                if workflow and self.path=='/family/profile':
                    account=self.require_account('FAMILY')
                    self.respond(200,workflow.save_family_profile(payload,account['id']));return
                if workflow and self.path=='/family/tasks':
                    account=self.require_account('FAMILY')
                    self.respond(200,workflow.submit_intake(payload,account['id'],'TASK'));return
                if workflow and self.path=='/family/service-location':
                    account=self.require_account('FAMILY')
                    self.respond(200,workflow.service_location_options(payload,account['id']));return
                if workflow and self.path=='/family/tasks/delete':
                    account=self.require_account('FAMILY')
                    self.respond(200,workflow.delete_returned_task(payload,account['id']));return
                if workflow and self.path=='/request-changes':
                    actor = (self.current_account() or self.require_account('ADMIN'))['id']
                    self.respond(200,workflow.save_request_change(payload,actor));return
                change_route = CHANGE_PATH.fullmatch(self.path)
                if workflow and change_route and change_route[2]:
                    actor = (self.current_account() or self.require_account('ADMIN'))['id']
                    change_action = {'submit': workflow.submit_request_change, 'review': workflow.review_request_change,
                                     'withdraw': workflow.withdraw_request_change}[change_route[2]]
                    self.respond(200,change_action(dict(payload, change_id=change_route[1]),actor));return
                case_route = CASE_PATH.fullmatch(self.path)
                if workflow and (self.path in ('/coordination/cases','/coordination/settings','/coordination/policy-releases') or
                                 (case_route and case_route[2])):
                    actor = (self.current_account() or self.require_account('ADMIN'))['id']
                    if self.path=='/coordination/cases':
                        workflow.allow(actor,'coordination_manage')
                        handoff_reason = (coordination_runner.budget_handoff_reason() if coordination_runner
                                          else 'COORDINATION_RUNTIME_UNAVAILABLE')
                        self.respond(200,workflow.create_coordination_case(payload,actor,handoff_reason=handoff_reason));return
                    if self.path=='/coordination/settings':
                        self.respond(200,workflow.set_coordination_pause(payload,actor));return
                    if self.path=='/coordination/policy-releases':
                        self.respond(200,workflow.release_coordination_policy(payload,actor,available_versions=policy_versions));return
                    if case_route[2]=='answers':
                        self.respond(200,workflow.answer_coordination_question(dict(payload,case_id=case_route[1]),actor));return
                    if case_route[2]=='verified-answer':
                        self.respond(200,workflow.answer_coordination_question(
                            dict(payload,case_id=case_route[1]),actor,staff_recorded=True));return
                    if case_route[2]=='read':
                        self.respond(200,workflow.read_coordination_question(dict(payload,case_id=case_route[1]),actor));return
                    if case_route[2]=='resume':
                        workflow.allow(actor,'coordination_manage')
                        if coordination_runner is None:
                            raise WorkflowError('COORDINATION_UNAVAILABLE','当前未启动协调工作器，请继续人工处理',503)
                        detail = workflow.coordination_case_state(case_route[1],actor)
                        if not policy_available(detail['case']):
                            raise WorkflowError('COORDINATION_POLICY_UNAVAILABLE','当前运行模式无法使用此个案的原策略，请继续人工处理',409)
                        if coordination_runner.budget_handoff_reason():
                            raise WorkflowError('MODEL_BUDGET_UNAVAILABLE','当前自动协调预算或服务不可用，请继续人工处理',429)
                    self.respond(200,workflow.coordination_control(dict(payload,case_id=case_route[1],
                        action=case_route[2].upper()),actor));return
                if workflow and self.path in ('/coordination/simulations','/intake/quotes','/intake/quotes/confirm'):
                    if (self.current_account() or {}).get('role') in ('FAMILY', 'CAREGIVER'):
                        raise WorkflowError('FORBIDDEN','此操作需要工作人员权限',403)
                if workflow and self.path=='/service-feedback/submissions':
                    actor = (self.current_account() or self.require_account('ADMIN'))['id']
                    self.respond(200, workflow.submit_service_feedback(payload, actor));return
                if workflow and self.path=='/family/confirm':
                    account=self.require_account('FAMILY')
                    self.respond(200,routes[self.path](payload,account['id']));return
                if workflow and self.path.startswith('/service-feedback/') and self.path.endswith('/review'):
                    if (self.current_account() or {}).get('role') in ('FAMILY', 'CAREGIVER'):
                        raise WorkflowError('FORBIDDEN','只有授权工作人员可以核查反馈',403)
                    account = self.require_account('ADMIN')
                    feedback_id = self.path.split('/')[2]
                    self.respond(200, workflow.review_service_feedback(dict(payload, feedback_id=feedback_id), account['id']));return
                if workflow and self.path.startswith('/auth/'):
                    if (self.current_account() or {}).get('role')=='FAMILY' and self.path not in ('/auth/login','/auth/logout','/auth/register-family'):
                        raise WorkflowError('AGENT_FORBIDDEN','需求助手账号不能开通或认领管理与护工身份。',403)
                    if self.path=='/auth/logout':
                        workflow.logout(self.session_token());self.session_cookie='care_session=; Path=/; HttpOnly; SameSite=Strict; Max-Age=0'
                        self.respond(200,dict(status='LOGGED_OUT'));return
                    if self.path=='/auth/create-caregiver':
                        account=self.require_account('ADMIN')
                        self.respond(200,workflow.create_account(payload,actor=account['id']));return
                    if self.path in ('/auth/register','/auth/bootstrap','/auth/register-family'):
                        if self.path=='/auth/register' and payload.get('worker_id'):raise WorkflowError('FORBIDDEN','已有档案由管理员绑定账号',403)
                        if self.path=='/auth/register-family' and set(payload)-{'username','password','basic_profile'}:
                            raise WorkflowError('AGENT_FORBIDDEN','注册账号不能认领现有服务对象或改变角色。',403)
                        workflow.create_account(payload,'ADMIN' if self.path=='/auth/bootstrap' else 'FAMILY' if self.path=='/auth/register-family' else 'CAREGIVER')
                    elif self.path!='/auth/login':
                        self.respond(404,dict(error='NOT_FOUND'));return
                    token,account=workflow.login(payload)
                    self.session_cookie='care_session='+token+'; Path=/; HttpOnly; SameSite=Strict; Max-Age=43200'
                    self.respond(200,dict(account=account));return
                if workflow:
                    if (self.current_account() or {}).get('role')=='FAMILY':
                        raise WorkflowError('AGENT_FORBIDDEN','请通过需求助手提交自己的申请。',403)
                    if self.path=='/intake/tasks':
                        if self.current_account():self.require_account('ADMIN')
                    elif self.path in ('/caregiver/confirm','/caregiver/services/events'):self.require_account('CAREGIVER')
                    elif self.path in ('/intake/workers','/intake/certificates'):self.require_account()
                    else:self.require_account('ADMIN')
                if workflow and self.path.startswith('/fit/'):
                    workflow.allow(self.operator(),'read')
                if workflow and self.path in routes: result=routes[self.path](payload,self.operator())
                elif self.path == "/fit/evaluate": result = store.save(payload)
                elif self.path == "/fit/questions": result = select_questions(payload)
                elif self.path == "/fit/answer": result = record_answer(**payload)
                elif self.path == "/fit/replay": result = store.replay(payload["run_id"])
                elif self.path == "/fit/recompute": result = store.recompute(payload["previous_run_id"], payload["input"])
                else:
                    self.respond(404, {"error": "NOT_FOUND"})
                    return
                self.respond(200, result)
            except WorkflowError as exc:
                self.respond_workflow_error(exc)
            except MapError as exc:
                self.respond_error(exc.status,exc.code,exc.detail)
            except KeyError as exc:
                self.respond_error(422,'MISSING_OR_UNKNOWN_KEY',str(exc))
            except (InputError, ValueError, TypeError, AttributeError) as exc:
                self.respond_error(422,'INVALID_INPUT',str(exc),getattr(exc,'user_message',None),
                                   field=getattr(exc,'field',None))
            except sqlite3.OperationalError as exc:
                if sqlite_busy(exc):
                    self.respond_error(503,'SQLITE_BUSY',user_message='站点数据暂时繁忙，请稍后按原操作重试。')
                else:
                    logging.getLogger(__name__).exception('Database operation failed: path=%s',self.path)
                    self.respond_error(500,'COMPUTATION_OR_STORAGE_ERROR')
            except Exception:
                logging.getLogger(__name__).exception('Request processing failed: path=%s',self.path)
                self.respond_error(500,'COMPUTATION_OR_STORAGE_ERROR')

        # 覆盖 HTTP 请求日志回调。由 HTTP 请求处理器的日志机制调用。
        def log_message(self, *args):
            pass
    return Handler


# 解析站点启动参数并校验服务配置。由本模块的命令行入口调用。
def main():
    from .coordination.policy import POLICIES

    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=8030)
    parser.add_argument("--db", default=str(ROOT / "data" / "fit_runs.sqlite3"))
    parser.add_argument('--fit-only',action='store_true',help='run legacy 01-03 only')
    parser.add_argument('--coordination-demo',action='store_true',help='enable DeepSeek for an isolated synthetic site')
    parser.add_argument('--coordination-daily-calls',type=int,help='explicit daily call limit for the synthetic demo')
    parser.add_argument('--coordination-policy',choices=tuple(POLICIES),
                        help='require the specified policy to be active in the synthetic database')
    args = parser.parse_args()
    if args.coordination_demo:
        db_path = Path(args.db).resolve()
        allowed = (ROOT.parent/'audit',ROOT/'artifacts')
        if (args.fit_only or not args.coordination_daily_calls or args.coordination_daily_calls<1 or
                not any(db_path.is_relative_to(path.resolve()) for path in allowed)):
            parser.error('coordination demo requires an isolated database and an explicit positive daily call limit')

    try:
        server = CareHTTPServer(("127.0.0.1", args.port), BaseHTTPRequestHandler)
    except OSError as error:
        if error.errno == errno.EADDRINUSE:
            reason = '已被占用'
        elif getattr(error, 'winerror', None) == 10013:
            reason = '无法绑定，可能被独占或保留'
        else:
            raise
        address = f'http://127.0.0.1:{args.port}'
        page = '' if args.fit_only else '/workflow'
        raise SystemExit(
            f'启动失败：端口 {args.port} {reason}。如果护理排班系统已在运行，请打开 {address}{page}。\n'
            '如需重启，请在原启动窗口按 Ctrl+C 停止原实例，再运行启动命令。'
        ) from None

    with server:
        serve_site(server, args, parser)


# 初始化站点、后台作业及 HTTP 服务。供 server.main 调用。
def serve_site(server, args, parser):
    Path(args.db).parent.mkdir(parents=True, exist_ok=True)
    workflow=None if args.fit_only else Workflow(args.db)
    runner = None
    if args.coordination_demo:
        from .coordination.models import DeepSeekCoordinator
        from .coordination.runner import CoordinationRunner
        try:
            from langgraph.checkpoint.sqlite import SqliteSaver
            with workflow.connect() as db:
                if workflow.state(db)[1]['rules'].get('synthetic_demo') is not True:
                    parser.error('coordination demo requires a site marked synthetic_demo')
                if args.coordination_policy and workflow._active_coordination_policy(db)!=args.coordination_policy:
                    parser.error('release the requested policy through the administrative policy endpoint first')
            model = DeepSeekCoordinator(workflow,workflow._agent_model,daily_limit=args.coordination_daily_calls)
            db_path = Path(args.db).resolve()
            runner = CoordinationRunner(workflow,model,db_path.with_name(db_path.stem+'-checkpoints.sqlite3'))
        except (ImportError,WorkflowError):
            parser.error('coordination demo requires the locked coordination dependencies, a synthetic site and DeepSeek Flash configuration')
    server.RequestHandlerClass = handler(RunStore(args.db),workflow,runner)
    stop_jobs = Event()
    worker = Thread(target=run_business_jobs, args=(workflow, stop_jobs), name='care-business-jobs',
                    daemon=True) if workflow else None
    if worker:
        worker.start()
    coord_worker = Thread(target=run_coordination_jobs,args=(runner,stop_jobs),name='care-coordination',
                          daemon=True) if runner else None
    if coord_worker:
        coord_worker.start()
    print(f"Care {'01-03' if args.fit_only else '01-06'}: http://127.0.0.1:{server.server_port}{'' if args.fit_only else '/workflow'}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        stop_jobs.set()
        if worker:
            worker.join(timeout=2)
        if coord_worker:
            coord_worker.join(timeout=2)


if __name__ == "__main__": main()

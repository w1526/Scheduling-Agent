"""HTTP routing for the narrow Agent surface; actor comes only from the server."""
from ..core.workflow_contracts import WorkflowError
from urllib.parse import parse_qs, unquote, urlsplit


# 从登录态和助手入口确定业务操作者。供 agent_get、agent_post 调用。
def agent_actor(request):
    account = request.current_account()
    if request.path.startswith('/agent/staff/'):
        if account and account['role'] == 'FAMILY':
            raise WorkflowError('AGENT_FORBIDDEN', '请使用需求助手入口查看自己的资料。', 403)
        # This is the existing explicitly selected local management workspace.
        return account['id'] if account and account['role'] == 'ADMIN' else 'local-admin'
    if not account:
        raise WorkflowError('LOGIN_REQUIRED', '请先登录老人或家属的需求助手账号。', 401)
    if account['role'] != 'FAMILY':
        raise WorkflowError('AGENT_FORBIDDEN', '请使用老人或家属的需求助手账号。', 403)
    return account['id']


# 分发助手的档案、会话、进度和回执查询。供 get_page 调用。
def agent_get(request, workflow, path):
    actor = agent_actor(request)
    route = path.replace('/agent/staff/', '/agent/', 1)
    parts = [unquote(part) for part in route.strip('/').split('/')]
    if route == '/agent/state':
        request.respond(200, workflow.agent_overview(actor))
    elif route == '/agent/reschedules':
        request.respond(200, workflow.family_reschedule_notices(actor))
    elif len(parts) == 3 and parts[:2] == ['agent', 'reschedules']:
        request.respond(200, workflow.reschedule_chat(parts[2],actor))
    elif route.startswith('/agent/sessions/'):
        request.respond(200, workflow.agent_session_state(route.rsplit('/', 1)[-1], actor))
    elif len(parts) == 4 and parts[:2] == ['agent', 'profiles'] and parts[3] in ('requests', 'followups'):
        query = parse_qs(urlsplit(request.path).query)
        try:
            limit = int(query.get('limit', ['20'])[0])
            before = int(query['before'][0]) if 'before' in query else None
        except (ValueError, TypeError):
            raise WorkflowError('AGENT_INVALID_PAGE', '请使用有效的记录分页范围。', 422) from None
        operation = workflow.agent_request_history if parts[3] == 'requests' else workflow.agent_followups
        request.respond(200, operation(parts[2], actor, limit=limit, before=before))
    elif len(parts) == 3 and parts[:2] == ['agent', 'requests']:
        request.respond(200, workflow.agent_request_progress(parts[2], actor))
    elif len(parts) == 4 and parts[:2] == ['agent', 'operations']:
        request.respond(200, workflow.agent_operation_result(parts[2], parts[3], actor))
    else:
        request.respond(404, dict(error='NOT_FOUND'))


# 分发助手的档案、对话、草稿及需求提交请求。供 do_POST 调用。
def agent_post(request, workflow, payload):
    actor = agent_actor(request)
    route = request.path.replace('/agent/staff/', '/agent/', 1)
    operations = {
        '/agent/profiles': workflow.create_elder_profile,
        '/agent/sessions': workflow.create_agent_session,
        '/agent/draft': workflow.save_agent_draft,
        '/agent/service-location': workflow.service_location_options,
        '/agent/messages': workflow.send_agent_message,
        '/agent/resume': workflow.resume_agent_message,
        '/agent/submit': workflow.submit_agent_request,
        '/agent/withdraw': workflow.withdraw_agent_draft,
        '/agent/reschedules/message': workflow.send_reschedule_message,
        '/agent/reschedules/decision': workflow.decide_reschedule,
    }
    if request.path == '/agent/staff/grant':
        result = workflow.grant_elder_access(payload, actor)
    elif route in operations:
        result = operations[route](payload, actor)
    else:
        request.respond(404, dict(error='NOT_FOUND'))
        return
    request.respond(200, result)

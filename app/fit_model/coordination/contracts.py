"""Strict, server-bound tool calls for the coordination service."""

from dataclasses import dataclass

from ..core.workflow_contracts import WorkflowError


TOOL_ARGUMENTS = {
    'get_request_context': (frozenset(), frozenset()),
    'diagnose_unassigned': (frozenset(), frozenset({'calculation_id'})),
    'list_adjustable_options': (frozenset(), frozenset()),
    'simulate_request': (frozenset({'patch'}), frozenset({'scope', 'budget_seconds', 'backend'})),
    'ask_coordination_question': (frozenset({'recipient', 'question_type', 'options', 'fact_refs'}), frozenset()),
    'save_change_draft': (frozenset({'simulation_id', 'answer_id'}), frozenset()),
    'register_wait': (frozenset({'question_id', 'expires_at'}), frozenset()),
    'handoff_to_staff': (frozenset({'reason_code'}), frozenset({'fact_refs'})),
}
TOOL_CALL_FIELDS = frozenset({'case_id', 'operation_id', 'expected_case_version', 'expected_request_version', 'args'})
TOOL_STOPS_ACTIVATION = frozenset({'ask_coordination_question', 'save_change_draft', 'register_wait', 'handoff_to_staff'})


@dataclass(frozen=True)
class ToolScope:
    """Loaded by the service from the current case, never from a model response."""

    case_id: str
    case_version: int
    request_version: int
    site_id: str
    submission_id: str
    allowed_patch_fields: frozenset[str]
    owner_mode: str
    ownership_epoch: int


@dataclass(frozen=True)
class ToolCall:
    name: str
    operation_id: str
    args: dict


# 根据工具权限和案件范围核验调用参数。供 _authorize_turn 调用。
def authorize_tool_call(name, payload, scope):
    if not isinstance(name, str) or name not in TOOL_ARGUMENTS:
        raise WorkflowError('TOOL_FORBIDDEN', '该工具未向协调 Agent 开放', 403)
    if not isinstance(payload, dict) or set(payload) != TOOL_CALL_FIELDS:
        raise WorkflowError('INVALID_TOOL_ARGUMENTS', '工具调用必须符合约定字段', 422)
    if payload['case_id'] != scope.case_id:
        raise WorkflowError('SCOPE_DENIED', '该个案不在授权范围', 403)
    if scope.owner_mode != 'AUTOMATIC':
        raise WorkflowError('OWNERSHIP_CHANGED', '个案已暂停或由工作人员接管', 409)
    versions = payload['expected_case_version'], payload['expected_request_version']
    if any(type(value) is not int for value in versions):
        raise WorkflowError('INVALID_TOOL_ARGUMENTS', '工具版本须为整数', 422)
    if versions != (scope.case_version, scope.request_version):
        raise WorkflowError('VERSION_CONFLICT', '个案或需求版本已更新', 409)
    operation_id, args = payload['operation_id'], payload['args']
    required, optional = TOOL_ARGUMENTS[name]
    if (not isinstance(operation_id, str) or not 0 < len(operation_id.strip()) <= 160 or
            not isinstance(args, dict) or not required <= set(args) <= required | optional):
        raise WorkflowError('INVALID_TOOL_ARGUMENTS', '工具参数缺失或超出契约', 422)
    if name == 'simulate_request':
        patch = args['patch']
        if not isinstance(patch, dict) or not set(patch) <= scope.allowed_patch_fields:
            raise WorkflowError('SCOPE_DENIED', '试算字段超出个案允许范围', 403)
    return ToolCall(name, operation_id, dict(args))


# 封装协调工具的执行结果。供 _execute_step 调用。
def tool_result(scope, *, code='OK', result=None, fact_refs=(), retryable=False, brief_reason=''):
    return dict(ok=code=='OK', code=code, result=result, fact_refs=list(fact_refs), retryable=retryable,
                observed_versions=dict(case_version=scope.case_version, request_version=scope.request_version,
                                       ownership_epoch=scope.ownership_epoch), brief_reason=brief_reason)

from dataclasses import replace

import pytest

from fit_model.coordination.contracts import ToolScope, authorize_tool_call, tool_result
from fit_model.workflow_contracts import WorkflowError


def test_tool_authority_is_injected_and_cannot_be_overridden():
    scope = ToolScope('case-a', 2, 3, 'site-a', 'submission-a', frozenset({'start', 'end'}), 'AUTOMATIC', 1)
    call = dict(case_id='case-a', operation_id='op', expected_case_version=2,
                expected_request_version=3, args={'patch': {'end': '2026-10-28T14:00:00+08:00'}})
    validated = authorize_tool_call('simulate_request', call, scope)
    assert validated.operation_id == 'op'
    assert tool_result(scope)['observed_versions']['ownership_epoch'] == 1

    for name, payload, authority, status in (
        ('commit', call, scope, 403),
        ('simulate_request', dict(call, actor='local-admin'), scope, 422),
        ('simulate_request', dict(call, case_id='other-site-case'), scope, 403),
        ('simulate_request', dict(call, args=dict(call['args'], submission_id='unrelated')), scope, 422),
        ('simulate_request', dict(call, args={'patch': {'worker_id': 'unrelated'}}), scope, 403),
        ('simulate_request', call, replace(scope, owner_mode='MANUAL'), 409),
        ('simulate_request', call, replace(scope, request_version=4), 409),
    ):
        with pytest.raises(WorkflowError) as denied:
            authorize_tool_call(name, payload, authority)
        assert denied.value.status == status

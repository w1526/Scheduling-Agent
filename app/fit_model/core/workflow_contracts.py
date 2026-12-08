"""Shared workflow errors and role permissions; no dependency on the facade."""
class WorkflowError(Exception):
    # 保存业务错误代码、说明及对应的 HTTP 状态。创建 WorkflowError 实例时调用。
    def __init__(self,code,detail,status=409,*,current_version=None,retryable=None,assignment_id=None):
        self.code,self.detail,self.status=code,detail,status
        self.current_version = current_version
        self.assignment_id = assignment_id
        self.retryable = status in (429, 503) if retryable is None else retryable
        super().__init__(detail)

BUSINESS_WORKER = 'system:business-jobs'
BUSINESS_WORKER_PERMISSIONS = frozenset({'automation_recover', 'read', 'solve', 'travel_auto', 'commit'})
COORDINATOR = 'system:coordination'
COORDINATOR_PERMISSIONS = frozenset({'coordination_simulate'})

PERMISSIONS={
    'agent_read':{'ADMIN','FAMILY'}, 'agent_write':{'ADMIN','FAMILY'},
    'agent_draft':{'ADMIN','FAMILY'}, 'agent_message':{'ADMIN','FAMILY'},
    'agent_submit':{'ADMIN','FAMILY'},
    'feedback_submit':{'ADMIN','RECORDER','FAMILY','CAREGIVER'},
    'calculation_compare':{'ADMIN','SCHEDULER'},
    'coordination_simulate':{'ADMIN','SCHEDULER'},
    'coordination_manage':{'ADMIN'},
    'coordination_answer':{'FAMILY','CAREGIVER'},
    'request_change_submit':{'ADMIN','FAMILY'},
    'reschedule_conversation':{'FAMILY'},
    'housekeeping':{'ADMIN','SCHEDULER'},
    'caregiver_confirm':{'CAREGIVER'},
    'family_confirm':{'FAMILY'},
    'family_profile':{'FAMILY'}, 'family_submit':{'FAMILY'}, 'family_delete_task':{'FAMILY'},
    'intake_submit':{'ADMIN'}, 'intake_review':{'ADMIN'}, 'intake_return_elapsed':{'ADMIN'},
    'travel_auto':{'ADMIN','SCHEDULER'},
    'snapshot':{'ADMIN'}, 'solve':{'ADMIN','SCHEDULER'}, 'confirm':{'ADMIN','SCHEDULER'},
    'commit':{'ADMIN','SCHEDULER'}, 'cancel':{'ADMIN','SCHEDULER'},
    'event':{'ADMIN','RECORDER','CAREGIVER'}, 'feedback':{'ADMIN','RECORDER'},
    'completion':{'ADMIN','REVIEWER'}, 'completion_identity':{'ADMIN','REVIEWER'},
    'dispatch':{'ADMIN','RECORDER'},
    'review':{'ADMIN','REVIEWER'}, 'publish':{'ADMIN','REVIEWER'},
    'notify':{'ADMIN','NOTIFIER'}, 'read':{'ADMIN','SCHEDULER','RECORDER','REVIEWER','NOTIFIER'},
}



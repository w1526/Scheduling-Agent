"""Explicit static-file allowlist and business API registration.

Authentication, origin and request-size checks belong to the HTTP handler and
must run before invoking these bound operations.
"""
WORKFLOW_PAGES = {'overview', 'workers', 'requests', 'review', 'tasks', 'schedule', 'confirmations', 'services', 'feedback', 'archive', 'notifications', 'settings'}
WORKFLOW_ROUTES = {'/workflow', *('/workflow/'+p for p in WORKFLOW_PAGES)} | {
    '/workflow/elder', '/workflow/elder/records', '/workflow/elder/schedule',
    '/workflow/caregiver', '/workflow/caregiver/records',
    '/workflow/caregiver/register',
    '/workflow/admin', '/workflow/admin/review-detail',
    *('/workflow/admin/'+p for p in WORKFLOW_PAGES - {'workers', 'requests'}),
}
STATIC_FILES = {
    '/static/family-profile.js': ('frontend/shared/family-profile.js', 'text/javascript; charset=utf-8'),
    '/static/agent.js': ('frontend/agent/agent.js', 'text/javascript; charset=utf-8'),
    '/static/reschedule.js': ('frontend/agent/reschedule.js', 'text/javascript; charset=utf-8'),
    '/static/reschedule-notices.js': ('frontend/agent/reschedule-notices.js', 'text/javascript; charset=utf-8'),
    '/static/task-form.js': ('frontend/shared/task-form.js', 'text/javascript; charset=utf-8'),
    '/static/agent.css': ('frontend/agent/agent.css', 'text/css; charset=utf-8'),
    '/static/conflicts.js': ('frontend/coordination/conflicts.js', 'text/javascript; charset=utf-8'),
    '/static/coordination.js': ('frontend/coordination/coordination.js', 'text/javascript; charset=utf-8'),
    '/static/agent-operations.js': ('frontend/agent/agent-operations.js', 'text/javascript; charset=utf-8'),
    '/static/agent-progress.js': ('frontend/agent/agent-progress.js', 'text/javascript; charset=utf-8'),
    '/static/agent-progress.css': ('frontend/agent/agent-progress.css', 'text/css; charset=utf-8'),
    '/static/messages.js': ('frontend/shared/messages.js', 'text/javascript; charset=utf-8'),
    '/static/navigation.js': ('frontend/workbench/navigation.js', 'text/javascript; charset=utf-8'),
    '/static/workflow.css': ('frontend/workbench/workflow.css', 'text/css; charset=utf-8'),
    '/static/workflow.js': ('frontend/workbench/workflow.js', 'text/javascript; charset=utf-8'),
    '/static/intake.js': ('frontend/workbench/intake.js', 'text/javascript; charset=utf-8'),
    '/static/accounts.js': ('frontend/workbench/accounts.js', 'text/javascript; charset=utf-8'),
    '/static/auth.js': ('frontend/auth/auth.js', 'text/javascript; charset=utf-8'),
    '/static/maps.js': ('frontend/workbench/maps.js', 'text/javascript; charset=utf-8'),
    '/static/service-location.js': ('frontend/shared/service-location.js', 'text/javascript; charset=utf-8'),
    '/static/service-location.css': ('frontend/shared/service-location.css', 'text/css; charset=utf-8'),
    '/static/maps.css': ('frontend/workbench/maps.css', 'text/css; charset=utf-8'),
    '/static/vendor/leaflet/leaflet.js': ('static/vendor/leaflet/leaflet.js', 'text/javascript; charset=utf-8'),
    '/static/vendor/leaflet/leaflet.css': ('static/vendor/leaflet/leaflet.css', 'text/css; charset=utf-8'),
    '/static/vendor/tabler.min.css': ('static/vendor/tabler.min.css', 'text/css; charset=utf-8'),
}


# 将各业务写入路径绑定到对应的工作流函数。供 handler 调用。
def workflow_routes(workflow, travel_jobs):
    return {
        '/caregiver/confirm': workflow.confirm,
        '/family/confirm': workflow.confirm,
        '/caregiver/services/events': workflow.event,
        '/services/completion': workflow.complete_service,
        '/services/completion/verify-identity': workflow.verify_completion_identity,
        '/intake/certificates': workflow.upload_certificate,
        # 收到护工登记请求时调用 submit_intake 并指定 WORKER。
        '/intake/workers': (lambda p,a:workflow.submit_intake(p,a,'WORKER')),
        # 收到护理需求时调用 submit_intake 并指定 TASK。
        '/intake/tasks': (lambda p,a:workflow.submit_intake(p,a,'TASK')),
        '/intake/setup': workflow.setup_intake,
        '/intake/review': workflow.review_intake,
        '/intake/tasks/return-elapsed': workflow.return_elapsed_task,
        '/intake/automation': workflow.run_task_automation,
        '/intake/quotes': workflow.record_quote,
        '/intake/quotes/confirm': workflow.confirm_quote,
        '/intake/admission': workflow.review_admission,
        '/intake/travel': workflow.set_travel,
        '/maps/search': workflow.search_map,
        '/maps/service-location': workflow.service_location_options,
        '/maps/service-location/confirm': workflow.confirm_reviewed_service_location,
        '/maps/route': workflow.estimate_travel,
        '/maps/apply': workflow.apply_map_travel,
        '/maps/prepare': travel_jobs.start,
        '/maps/location': workflow.save_map_location,
        '/system/snapshot': workflow.import_snapshot,
        '/schedule/solve': workflow.plan_with_travel,
        # 收到重排请求时调用 plan_with_travel 并启用重排。
        '/schedule/replan': (lambda p,a:workflow.plan_with_travel(p,a,replan=True)),
        '/schedule/commit': workflow.commit,
        '/schedule/cancel': workflow.cancel,
        '/schedule/housekeeping': workflow.housekeeping,
        '/coordination/simulations': workflow.simulate_request,
        '/workers/dispatch': workflow.update_dispatch,
        '/services/events': workflow.event,
        # 收到服务反馈时调用 evidence_record 并选择反馈证据。
        '/services/feedback': (lambda p,a:workflow.evidence_record(p,a,'feedback')),
        # 收到履约审核时调用 evidence_record 并选择履约证据。
        '/services/fulfillment-review': (lambda p,a:workflow.evidence_record(p,a,'fulfillment')),
        '/evidence/publish': workflow.publish,
        '/evidence/revoke': workflow.revoke_evidence,
        '/evidence/comparisons': workflow.compare_calculations,
        '/evidence/recompute': workflow.recompute,
        '/notifications/receipt': workflow.notification,
    }

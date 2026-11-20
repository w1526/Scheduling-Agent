"""Explicit static-file allowlist and business API registration.

Authentication, origin and request-size checks belong to the HTTP handler and
must run before invoking these bound operations.
"""
WORKFLOW_PAGES = {'overview', 'workers', 'requests', 'review', 'tasks', 'schedule', 'confirmations', 'services', 'feedback', 'archive', 'notifications', 'settings'}
WORKFLOW_ROUTES = {'/workflow', *('/workflow/'+p for p in WORKFLOW_PAGES)} | {
    '/workflow/elder', '/workflow/elder/records',
    '/workflow/caregiver', '/workflow/caregiver/records',
    '/workflow/caregiver/register',
    '/workflow/admin', '/workflow/admin/review-detail',
    *('/workflow/admin/'+p for p in WORKFLOW_PAGES - {'workers', 'requests'}),
}
STATIC_FILES = {
    '/static/family-profile.js': ('family-profile.js', 'text/javascript; charset=utf-8'),
    '/static/agent.js': ('agent.js', 'text/javascript; charset=utf-8'),
    '/static/agent.css': ('agent.css', 'text/css; charset=utf-8'),
    '/static/coordination.js': ('coordination.js', 'text/javascript; charset=utf-8'),
    '/static/agent-operations.js': ('agent-operations.js', 'text/javascript; charset=utf-8'),
    '/static/agent-progress.js': ('agent-progress.js', 'text/javascript; charset=utf-8'),
    '/static/agent-progress.css': ('agent-progress.css', 'text/css; charset=utf-8'),
    '/static/messages.js': ('messages.js', 'text/javascript; charset=utf-8'),
    '/static/navigation.js': ('navigation.js', 'text/javascript; charset=utf-8'),
    '/static/workflow.css': ('workflow.css', 'text/css; charset=utf-8'),
    '/static/workflow.js': ('workflow.js', 'text/javascript; charset=utf-8'),
    '/static/intake.js': ('intake.js', 'text/javascript; charset=utf-8'),
    '/static/accounts.js': ('accounts.js', 'text/javascript; charset=utf-8'),
    '/static/auth.js': ('auth.js', 'text/javascript; charset=utf-8'),
    '/static/maps.js': ('maps.js', 'text/javascript; charset=utf-8'),
    '/static/maps.css': ('maps.css', 'text/css; charset=utf-8'),
    '/static/vendor/leaflet/leaflet.js': ('vendor/leaflet/leaflet.js', 'text/javascript; charset=utf-8'),
    '/static/vendor/leaflet/leaflet.css': ('vendor/leaflet/leaflet.css', 'text/css; charset=utf-8'),
    '/static/vendor/tabler.min.css': ('vendor/tabler.min.css', 'text/css; charset=utf-8'),
}


def workflow_routes(workflow, travel_jobs):
    return {
        '/caregiver/confirm': workflow.confirm,
        '/caregiver/services/events': workflow.event,
        '/services/completion': workflow.complete_service,
        '/intake/certificates': workflow.upload_certificate,
        '/intake/workers': (lambda p,a:workflow.submit_intake(p,a,'WORKER')),
        '/intake/tasks': (lambda p,a:workflow.submit_intake(p,a,'TASK')),
        '/intake/setup': workflow.setup_intake,
        '/intake/review': workflow.review_intake,
        '/intake/automation': workflow.run_task_automation,
        '/intake/quotes': workflow.record_quote,
        '/intake/quotes/confirm': workflow.confirm_quote,
        '/intake/admission': workflow.review_admission,
        '/intake/travel': workflow.set_travel,
        '/maps/search': workflow.search_map,
        '/maps/route': workflow.estimate_travel,
        '/maps/apply': workflow.apply_map_travel,
        '/maps/prepare': travel_jobs.start,
        '/maps/location': workflow.save_map_location,
        '/system/snapshot': workflow.import_snapshot,
        '/schedule/solve': workflow.plan_with_travel,
        '/schedule/replan': (lambda p,a:workflow.plan_with_travel(p,a,replan=True)),
        '/schedule/confirm': workflow.confirm,
        '/schedule/commit': workflow.commit,
        '/schedule/cancel': workflow.cancel,
        '/schedule/housekeeping': workflow.housekeeping,
        '/coordination/simulations': workflow.simulate_request,
        '/workers/dispatch': workflow.update_dispatch,
        '/services/events': workflow.event,
        '/services/feedback': (lambda p,a:workflow.evidence_record(p,a,'feedback')),
        '/services/fulfillment-review': (lambda p,a:workflow.evidence_record(p,a,'fulfillment')),
        '/evidence/publish': workflow.publish,
        '/evidence/revoke': workflow.revoke_evidence,
        '/evidence/comparisons': workflow.compare_calculations,
        '/evidence/recompute': workflow.recompute,
        '/notifications/receipt': workflow.notification,
    }

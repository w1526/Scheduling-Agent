"""Isolated account UI fixture, populated using the real scheduling workflow."""
import sys
from pathlib import Path
from http.server import ThreadingHTTPServer
from fit_model.agent_model import ChatModel
from fit_model.workflow import Workflow
from fit_model.engine import timestamp
from fit_model.server import handler
from examples.workflow_example import site_example
from tests.test_workflow import accept
from tests.test_intake import approve, submit, worker_data

root=Path(sys.argv[1]);root.mkdir(parents=True,exist_ok=True)
w=Workflow(root/'ui.sqlite3',clock=lambda:timestamp('2026-10-23T10:00:00+08:00'),automatic_travel=False,
           agent_model=ChatModel(endpoint='',model='',api_key=''))
admin=w.create_account(dict(username='manager',password='manager-password1'),'ADMIN')
w.import_snapshot(dict(request_id='seed',expected_revision=0,snapshot=site_example()),'local-admin')
if '--pending' not in sys.argv:
    p=w.plan(dict(request_id='plan'),'local-admin');accept(w,p)
    w.commit(dict(commit_key='commit',proposal_id=p['proposal_id'],proposal_version=1),'local-admin')
for name,wid in [('alice','ZHAO'),('bob','LI')]:
    a=w.create_account(dict(username=name,password=name+'-password1',worker_id=wid),actor=admin['id'])
    data=worker_data();data.update(name=name,availability=[])
    w.submit_intake(dict(request_id=name,data=data),a['id'],'WORKER')
if '--probe-auto-draft' in sys.argv:
    data = dict(worker_data(), base_location='测试住所')
    worker = w.submit_intake(dict(request_id='accepted-worker', data=data), 'local-admin', 'WORKER')
    approve(w, worker)
    submit(w, 'TASK', 'automatic-draft-probe')
if '--pending' in sys.argv:w.plan(dict(request_id='pending'),'local-admin')
server=ThreadingHTTPServer(('127.0.0.1',0),handler(w.runs,w))
print(server.server_port,flush=True)
try:server.serve_forever()
finally:server.server_close()

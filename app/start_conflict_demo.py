"""Start the current application with two competing synthetic requests."""
from datetime import timedelta
from pathlib import Path
from tempfile import mkdtemp
from threading import Event, Thread
import webbrowser

from examples.workflow_example import live_example
from fit_model.matching.engine import timestamp
from fit_model.server import CareHTTPServer, handler, run_business_jobs
from fit_model.workflow import Workflow


def link_demo_requests(workflow):
    """Give the two imported synthetic tasks an intake record for the change workflow."""
    with workflow.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        _,snapshot=workflow.state(db)
        assert snapshot['rules'].get('synthetic_demo') and snapshot['site_id']=='DEMO_SITE'
        for entry in snapshot['tasks']:
            task=entry['fit_input']['task']
            tid=task['task_id']
            if db.execute("SELECT 1 FROM intake_submissions WHERE kind='TASK' AND json_extract(body,'$.entity_id')=?",(tid,)).fetchone():
                continue
            data=dict(elder_name=task['elder_name'],submitted_by='SELF',service_type=task['service_type'],
                      items=task['items'],duration_minutes=task['duration_minutes'],location=task['location'],**task['time_window'])
            workflow._store_intake(db,dict(submission_id='intake-demo-'+tid,kind='TASK',status='APPROVED',
                version=1,entity_id=tid,elder_id=task['elder_id'],data=data,reviewed_items=task['items'],
                submitted_at=workflow.now(),updated_at=workflow.now(),reviews=[]))
        workflow._upgrade_admission_flow(db)


def prepare_demo(workflow):
    snapshot = live_example(workflow.now())
    snapshot['rules']['synthetic_demo'] = True
    worker = snapshot['workers']['LI']
    worker['name'] = '李护工'
    worker['dispatch_state'] = dict(status='AT_LOCATION',location='BASE',observed_at=workflow.now(),
                                    available_at=workflow.now(),confirmed_by='demo',evidence_ref='demo-position')
    for i,entry in enumerate(snapshot['tasks']):
        task = entry['fit_input']['task']
        task.update(elder_name=['陈阿姨','周伯伯'][i],required_worker_id='LI')
        entry['priority'] = i
        task['time_window']['end'] = (timestamp(task['time_window']['start'])+timedelta(minutes=90)).isoformat()
    workflow.import_snapshot(dict(request_id='conflict-demo-site',snapshot=snapshot,expected_revision=0),'local-admin')
    link_demo_requests(workflow)
    workflow.plan(dict(request_id='conflict-demo-baseline'),'local-admin')
    workflow._process_conflict_review()


def main(*, open_browser=True):
    artifacts=Path(__file__).resolve().parent/'artifacts'
    artifacts.mkdir(exist_ok=True)
    data=Path(mkdtemp(prefix='conflict-review-',dir=artifacts))/'demo.sqlite3'
    workflow=Workflow(data,automatic_travel=False)
    prepare_demo(workflow)
    stop=Event()
    with CareHTTPServer(('127.0.0.1',0),handler(workflow.runs,workflow)) as server:
        worker=Thread(target=run_business_jobs,args=(workflow,stop),daemon=True)
        worker.start()
        url=f'http://127.0.0.1:{server.server_port}/workflow/admin/coordination'
        print(f'冲突审核工作台  {url}\n本次演示数据  {data}\n演示期间请保留窗口，按 Ctrl+C 停止。',flush=True)
        try:
            if open_browser:
                webbrowser.open(url)
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            stop.set()
            worker.join(timeout=3)


if __name__=='__main__':
    main()

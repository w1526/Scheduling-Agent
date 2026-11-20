"""Measure acknowledged HTTP writes on an isolated synthetic site."""

import argparse
from collections import defaultdict
from http.server import ThreadingHTTPServer
import json
from pathlib import Path
from threading import Thread
from time import perf_counter
from urllib.request import Request, urlopen

from fit_model.coordination.runner import CoordinationRunner
from fit_model.server import handler
from tests.coordination_evaluation import _distribution
from tests.test_coordination_runtime import ADMIN, FakeModel, available_option, prepare_coordination_scenario
from tests.test_intake import approve, task_data


def measure(root, count):
    workflow, _, family, initial, checkpoint = prepare_coordination_scenario(root)
    token, _ = workflow.login(dict(username='fixture-family',password='pass1234'))
    runner = CoordinationRunner(workflow,FakeModel(),checkpoint)
    timings = defaultdict(list)
    with ThreadingHTTPServer(('127.0.0.1',0),handler(workflow.runs,workflow,runner)) as server:
        worker = Thread(target=server.serve_forever,daemon=True)
        worker.start()
        base = f'http://127.0.0.1:{server.server_port}'
        headers = {'Content-Type':'application/json','Cookie':'care_session='+token}

        def post(endpoint, body, metric):
            request = Request(base+endpoint,data=json.dumps(body).encode(),headers=headers)
            started = perf_counter()
            with urlopen(request,timeout=10) as response:
                assert response.status==200
                saved = json.load(response)
            timings[metric].append(perf_counter()-started)
            return saved

        try:
            for index in range(count):
                saved = post('/family/tasks',dict(request_id=f'intake-{index}',
                    data=dict(task_data(),submitted_by='SELF',relationship='')),'family_intake')
                assert saved['status']=='PENDING'
                if index==0:
                    case = initial
                else:
                    approved = approve(workflow,saved)
                    case = workflow.create_coordination_case(dict(request_id=f'case-{index}',
                        submission_id=approved['submission_id'],expected_request_version=approved['version'],
                        trigger='CONSTRAINT_CONFLICT',goal='测试站内答复保存耗时'),ADMIN)
                assert runner.run_once()
                qid,_ = available_option(workflow,case)
                route = '/coordination/cases/'+case['case_id']
                read = post(route+'/read',dict(request_id=f'read-{index}',question_id=qid),'inbox_read')
                assert read['question_id']==qid
                reply = post(route+'/answers',dict(request_id=f'answer-{index}',question_id=qid,
                    expected_request_version=case['request_version'],answer_type='DECLINE'),'inbox_reply')
                assert reply['answer_type']=='DECLINE'
                assert runner.run_once()
        finally:
            server.shutdown()
            worker.join(timeout=5)
    with workflow.connect() as db:
        assert db.execute("SELECT COUNT(*) FROM intake_submissions WHERE kind='TASK'").fetchone()[0]==count+1
        assert db.execute("SELECT COUNT(*) FROM notification_receipts WHERE channel='IN_APP' AND stage='READ' AND actor=?",
                          (family['id'],)).fetchone()[0]==count
        assert db.execute('SELECT COUNT(*) FROM coordination_answers').fetchone()[0]==count
        assert db.execute('SELECT COUNT(*) FROM assignments').fetchone()[0]==0
    return dict(source='local-synthetic-http',concurrent_clients=1,
                p95_limit_seconds=1,metrics={key:_distribution(values) for key,values in timings.items()})


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('directory',type=Path)
    parser.add_argument('--samples',type=int,default=20)
    options = parser.parse_args()
    audit = Path(__file__).resolve().parents[2]/'audit'
    root = options.directory.resolve()
    if not 1<=options.samples<=20 or root==audit or not root.is_relative_to(audit) or root.exists():
        parser.error('choose a new directory below project audit and 1 to 20 samples')
    root.mkdir(parents=True)
    report = measure(root,options.samples)
    encoded = json.dumps(report,indent=2)
    (root/'local-save-latency.json').write_text(encoded+'\n',encoding='utf-8')
    print(encoded)
    return int(any(metric['p95']>=report['p95_limit_seconds'] for metric in report['metrics'].values()))


if __name__=='__main__':
    raise SystemExit(main())

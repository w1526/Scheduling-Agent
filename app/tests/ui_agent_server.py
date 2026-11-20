"""Isolated, restartable Agent browser fixture. Never reads the original database."""
import sys
from pathlib import Path
from datetime import timedelta
from http.server import ThreadingHTTPServer
from fit_model.workflow import Workflow
from fit_model.engine import timestamp
from fit_model.agent_model import ChatModel, ModelUnavailable
from fit_model.server import handler


class FixtureModel:
    def public_status(self):
        return dict(configured=True, mode='MODEL', message='隔离验收模型，不连接外部服务。')

    def extract(self, context):
        message=context['messages'][-1]
        if '坏返回' in message['text']:
            return dict(verified=True)
        if '不可用' in message['text']:
            raise ModelUnavailable('UNAVAILABLE')
        values = (dict(start='2026-10-28T09:00:00+08:00', end='2026-10-28T10:00:00+08:00')
                  if '9点' in message['text'] else
                  dict(service_type='COMPANIONSHIP', items=['陪同散步'], duration_minutes=60))
        requirements=[] if '9点' in message['text'] else [
            dict(category='LANGUAGE',kind='HARD',value='必须会上海话',message_id=message['message_id'],excerpt=message['text'])]
        return dict(fields=[dict(field=k,value=v,message_id=message['message_id'],excerpt=message['text']) for k,v in values.items()],
                    requirements=requirements,clarifications=[] if '9点' in message['text'] else ['明天具体几点开始、几点前结束？'])


root=Path(sys.argv[1]).resolve()
artifacts=(Path(__file__).resolve().parents[1]/'artifacts').resolve()
if not root.is_relative_to(artifacts):
    raise SystemExit('Test database must be inside app/artifacts')
root.mkdir(parents=True,exist_ok=True)
if '--progress-fixture' in sys.argv:
    from tests.test_agent_progress import scheduled_workflow, ended_service
    env, nurse, assignment, proposal = scheduled_workflow(root)
    w = env[0]
    ended_service(env, nurse, assignment)
else:
    model=FixtureModel() if '--fixture-model' in sys.argv else ChatModel(endpoint='',model='',api_key='')
    w=Workflow(root/'agent-ui.sqlite3',clock=lambda:timestamp('2026-10-27T08:00:00+08:00'),
               automatic_travel=False,agent_model=model)
server=ThreadingHTTPServer(('127.0.0.1',0),handler(w.runs,w))
print(server.server_port,flush=True)
try:server.serve_forever()
finally:server.server_close()

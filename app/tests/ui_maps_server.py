"""Isolated map UI fixture; provider calls are deterministic and entirely offline."""
import sys
import time
from pathlib import Path
from datetime import datetime
from http.server import ThreadingHTTPServer
from fit_model.agent_model import ChatModel
from fit_model.workflow import Workflow
from fit_model.server import handler
from tests.map_fixtures import FakeMaps

root=Path(sys.argv[1])
workflow=Workflow(root/'ui.sqlite3',clock=lambda:datetime.fromisoformat((root/'clock.txt').read_text().strip()),
                  map_client=FakeMaps(),automatic_travel='--auto' in sys.argv,
                  agent_model=ChatModel(endpoint='',model='',api_key=''))
if '--auto' in sys.argv:
    original_search=workflow._map_client.search
    def delayed_search(*args,**kwargs):
        time.sleep(.15)
        return original_search(*args,**kwargs)
    workflow._map_client.search=delayed_search
server=ThreadingHTTPServer(('127.0.0.1',0),handler(workflow.runs,workflow))
print(server.server_port,flush=True)
try:server.serve_forever()
finally:server.server_close()

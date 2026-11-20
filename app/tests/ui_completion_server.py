"""Empty isolated site with a file-controlled clock for completion acceptance."""
import sys
from pathlib import Path
from http.server import ThreadingHTTPServer
from fit_model.agent_model import ChatModel
from fit_model.workflow import Workflow
from fit_model.engine import timestamp
from fit_model.server import handler

root=Path(sys.argv[1]);root.mkdir(parents=True,exist_ok=True)
clock=root/'clock.txt'
clock.write_text('2026-10-27T08:00:00+08:00',encoding='utf-8')
w=Workflow(root/'ui.sqlite3',clock=lambda:timestamp(clock.read_text(encoding='utf-8')),automatic_travel=False,
           agent_model=ChatModel(endpoint='',model='',api_key=''))
server=ThreadingHTTPServer(('127.0.0.1',0),handler(w.runs,w))
print(server.server_port,flush=True)
try:server.serve_forever()
finally:server.server_close()

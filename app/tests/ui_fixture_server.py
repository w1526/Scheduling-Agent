"""Isolated browser-test server. Never used by the application entry point."""
import sys
from pathlib import Path
from datetime import datetime
from http.server import ThreadingHTTPServer
from fit_model.agent_model import ChatModel
from fit_model.workflow import Workflow
from fit_model.server import handler

root=Path(sys.argv[1])
workflow=Workflow(root/'ui.sqlite3',clock=lambda:datetime.fromisoformat((root/'clock.txt').read_text().strip()),
                  automatic_travel=False,agent_model=ChatModel(endpoint='',model='',api_key=''))
server=ThreadingHTTPServer(('127.0.0.1',0),handler(workflow.runs,workflow))
print(server.server_port,flush=True)
try:server.serve_forever()
finally:server.server_close()

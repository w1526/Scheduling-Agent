"""Isolated locked service for real start-error browser regression."""
import sys
from pathlib import Path
from http.server import ThreadingHTTPServer
from fit_model.engine import timestamp
from fit_model.server import handler
from tests.test_service_timing import prepared

root=Path(sys.argv[1]);root.mkdir(parents=True,exist_ok=True)
w,clock,snapshot,assignments=prepared(root,window_end='10:00')
snapshot['tasks'][0]['fit_input']['task']['elder_name']='测试老人'
w.import_snapshot(dict(request_id='display-name',expected_revision=w.inspect('local-admin')['revision'],snapshot=snapshot),'local-admin')
w.create_account(dict(username='nurse',password='nurse-password1',worker_id='LI'),actor='local-admin')
clock_file=root/'clock.txt';clock_file.write_text('2026-10-24T13:00:00+08:00',encoding='utf-8')
w.clock=lambda:timestamp(clock_file.read_text(encoding='utf-8'))
server=ThreadingHTTPServer(('127.0.0.1',0),handler(w.runs,w))
print(server.server_port,flush=True)
try:server.serve_forever()
finally:server.server_close()

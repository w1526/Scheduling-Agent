"""An old and new site process must never share a listening port."""
from http.server import BaseHTTPRequestHandler
import sys

import pytest
from fit_model.server import CareHTTPServer, main


def test_second_site_cannot_bind_existing_port():
    with CareHTTPServer(('127.0.0.1', 0), BaseHTTPRequestHandler) as first:
        with pytest.raises(OSError):
            with CareHTTPServer(first.server_address, BaseHTTPRequestHandler):
                pytest.fail('A second site process acquired the same port')


def test_port_conflict_exits_before_database_initialization(tmp_path, monkeypatch):
    database = tmp_path / 'site' / 'fit_runs.sqlite3'
    with CareHTTPServer(('127.0.0.1', 0), BaseHTTPRequestHandler) as first:
        port = first.server_port
        monkeypatch.setattr(sys, 'argv', ['fit_model.server', '--port', str(port), '--db', str(database)])
        with pytest.raises(SystemExit, match=rf'端口 {port} .*http://127\.0\.0\.1:{port}/workflow'):
            main()

    assert not database.parent.exists()

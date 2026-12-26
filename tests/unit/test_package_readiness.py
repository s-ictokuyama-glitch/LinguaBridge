"""配布物の検証では起動したプロセスだけに /ready を問い合わせる。"""
from contextlib import contextmanager
import subprocess
import sys

import pytest

from scripts import build_package, qa_package_smoke


SERVER = """
from http.server import BaseHTTPRequestHandler, HTTPServer
import sys, threading

class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        print(self.path, flush=True)
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b'{"status":"ok"}')

with HTTPServer(('127.0.0.1', 0), Handler) as server:
    print(server.server_port, flush=True)
    thread = threading.Thread(target=server.serve_forever, args=(0.05,))
    thread.start()
    sys.stdin.read()
    server.shutdown()
    thread.join()
"""


@contextmanager
def ready_server(*, child=False):
    command = [sys._base_executable, "-I", "-c", SERVER]
    if child:
        command = [sys.executable, "-c", "import subprocess,sys; subprocess.run(sys.argv[1:], check=True)", *command]
    with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as proc:
        calls = []
        try:
            port = int(proc.stdout.readline())
            yield proc, f"http://127.0.0.1:{port}", calls
        finally:
            proc.stdin.close()
            assert proc.wait(timeout=5) == 0
            calls.extend(proc.stdout.read().splitlines())


@pytest.mark.parametrize("child", [False, True])
def test_ready_accepts_own_server_and_launcher_child(child, monkeypatch):
    monkeypatch.setenv("NO_PROXY", "*")
    with ready_server(child=child) as (proc, url, calls):
        assert qa_package_smoke._wait_ready(url, proc, 3) == {"status": "ok"}
        assert build_package._wait_ready(url + "/ready", proc) == 200
    assert calls == ["/ready", "/ready"]


def test_ready_never_contacts_another_server(monkeypatch):
    monkeypatch.setenv("NO_PROXY", "*")
    monkeypatch.setattr(build_package, "READY_TIMEOUT_S", 0.25)
    with ready_server() as (_, url, calls), ready_server() as (proc, _, _):
        status = build_package._wait_ready(url + "/ready", proc)
        try:
            reply = qa_package_smoke._wait_ready(url, proc, 0.25)
        except TimeoutError:
            reply = None
    assert calls == []
    assert status != 200
    assert reply is None

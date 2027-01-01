"""Shared set-up for the tests: import the UI module against a scratch folder, and isolate every test."""
import http.client
import json
import os
import sys
import tempfile
import threading
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "ui"))

# app.py reads its settings from the environment when it is imported, so point it at a scratch
# folder first: nothing in a test may touch /data or a real state folder.
_SCRATCH = tempfile.mkdtemp(prefix="homelab-cache-import-")
for _name, _value in {"DATA_DIR": _SCRATCH, "STATE_DIR": os.path.join(_SCRATCH, "state"),
                      "CLIENTS_FILE": os.path.join(_SCRATCH, "clients.conf"),
                      "PUBLIC_CERT_DIR": os.path.join(_SCRATCH, "certs")}.items():
    os.environ[_name] = _value
for _name in ("REGISTRIES", "APT_MIRRORS", "UI_ADMIN_TOKEN", "CACHE_MAX_SIZE", "APP_VERSION", "APP_VERSION_URL"):
    os.environ.pop(_name, None)

import app  # noqa: E402  (must come after the environment is set)


class AppTestCase(unittest.TestCase):
    """A fresh data folder, state folder and set of module globals for every test."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="homelab-cache-test-")
        self.addCleanup(self._tmp.cleanup)
        self.tmp = self._tmp.name
        self.data = os.path.join(self.tmp, "data")
        self.state = os.path.join(self.tmp, "state")
        os.makedirs(self.data)
        os.makedirs(self.state)
        for name, value in {"DATA_DIR": self.data, "STATE_DIR": self.state,
                            "CLIENTS_FILE": os.path.join(self.tmp, "clients.conf"),
                            "PUBLIC_CERT_DIR": os.path.join(self.tmp, "certs"),
                            "TRACKER": None, "APT_STATS": None, "DEVICES": None,
                            "ALLOW_DELETE": True, "ADMIN_TOKEN": ""}.items():
            patcher = mock.patch.object(app, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        env = mock.patch.dict(os.environ, {}, clear=False)
        env.start()
        self.addCleanup(env.stop)
        for name in ("REGISTRIES", "APT_MIRRORS", "APT_HTTP_PORT"):
            os.environ.pop(name, None)

    def set_env(self, **values):
        os.environ.update(values)


class Server:
    """The real HTTP handler on a free local port, for tests that go through the API."""

    def __init__(self):
        self.httpd = app.ThreadingHTTPServer(("127.0.0.1", 0), app.Handler)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        self.thread.start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=5)

    def request(self, method, path, body=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            payload = None if body is None else (body if isinstance(body, bytes) else json.dumps(body).encode())
            hdrs = dict(headers or {})
            if payload is not None:
                hdrs.setdefault("Content-Type", "application/json")
            conn.request(method, path, payload, hdrs)
            res = conn.getresponse()
            raw = res.read()
            ctype = res.getheader("Content-Type") or ""
            return res.status, (json.loads(raw) if "json" in ctype and raw else raw), res
        finally:
            conn.close()

    def post(self, path, body, token=None, header=True, extra=None):
        headers = dict(extra or {})
        if header:
            headers["X-Registry-Cache"] = "1"
        if token is not None:
            headers["Authorization"] = f"Bearer {token}"
        status, data, _ = self.request("POST", path, body, headers)
        return status, data

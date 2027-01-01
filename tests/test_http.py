"""The web server: static files, the read API, and the gate in front of everything that changes the cache."""
import json
import os
from unittest import mock

from support import AppTestCase, Server, app
from test_delete import Registry
from test_tracking import T0, blob

WRITE_ROUTES = ("/api/delete", "/api/devices", "/api/failures/clear")


class HttpCase(AppTestCase):
    def setUp(self):
        super().setUp()
        patcher = mock.patch.dict(app._state, data=None, at=0, error=None, thread=None)
        patcher.start()
        self.addCleanup(patcher.stop)
        rescan = mock.patch.object(app, "rescan_now")          # no background scans from a delete
        rescan.start()
        self.addCleanup(rescan.stop)
        self.server = Server()
        self.addCleanup(self.server.close)

    def get(self, path):
        status, body, res = self.server.request("GET", path)
        return status, body


class Reading(HttpCase):
    def test_healthz(self):
        self.assertEqual(self.get("/healthz"), (200, b"ok"))

    def test_the_page_and_its_assets_are_served(self):
        for path, ctype in (("/", "text/html"), ("/app.js", "javascript"), ("/style.css", "text/css"),
                            ("/favicon.svg", "image/svg+xml")):
            with self.subTest(path=path):
                status, body, res = self.server.request("GET", path)
                self.assertEqual(status, 200)
                self.assertIn(ctype, res.getheader("Content-Type"))
                self.assertEqual(res.getheader("X-Content-Type-Options"), "nosniff")
                self.assertTrue(body)

    def test_nothing_outside_the_static_folder_is_served(self):
        for path in ("/../app.py", "/%2e%2e/app.py", "/..%2fapp.py", "/static/../../app.py", "/nope.html",
                     "//etc/passwd", "/.."):
            with self.subTest(path=path):
                status, body = self.get(path)
                self.assertEqual(status, 404)
                self.assertNotIn(b"import hashlib", body)

    def test_snapshot_carries_the_version_and_what_the_ui_may_do(self):
        with mock.patch.object(app, "APP_VERSION", "1.2.3"), \
                mock.patch.object(app, "APP_VERSION_URL", "https://github.com/o/r/tree/v1.2.3"), \
                mock.patch.object(app, "ADMIN_TOKEN", "s3cret"):
            status, data = self.get("/api/cache")
        self.assertEqual(status, 200)
        self.assertEqual((data["version"], data["version_url"]), ("1.2.3", "https://github.com/o/r/tree/v1.2.3"))
        self.assertEqual(data["capabilities"], {"delete": True, "rename": True, "token": True})
        self.assertNotIn("s3cret", json.dumps(data))                           # the token itself is never sent

    def test_failures_api(self):
        app.TRACKER = app.Tracker(self.state, os.path.join(self.state, "a.log"), {})
        self.assertEqual(self.get("/api/failures?scope=docker&id=*")[1]["total"], 0)
        self.assertEqual(self.get("/api/failures?scope=bogus&id=*")[0], 400)
        self.assertEqual(self.get("/api/failures?scope=docker&id=../x")[0], 400)
        app.TRACKER = None
        self.assertEqual(self.get("/api/failures?scope=docker&id=*")[0], 404)

    def test_ca_certificate(self):
        self.assertEqual(self.get("/ca.crt")[0], 404)
        os.makedirs(app.PUBLIC_CERT_DIR)
        with open(os.path.join(app.PUBLIC_CERT_DIR, "ca.crt"), "w") as fh:
            fh.write("-----BEGIN CERTIFICATE-----\n")
        status, body, res = self.server.request("GET", "/ca.crt")
        self.assertEqual(status, 200)
        self.assertIn("attachment", res.getheader("Content-Disposition"))


class Gate(HttpCase):
    """Every route that changes something goes through the same checks."""

    BODIES = {"/api/delete": {"scope": "registry", "registry": "hub"},
              "/api/devices": {"ip": "10.0.0.7", "name": "Laptop"},
              "/api/failures/clear": {"scope": "docker", "id": "*"}}

    def setUp(self):
        super().setUp()
        app.DEVICES = app.DeviceNames(os.path.join(self.state, "devices.json"))
        app.TRACKER = app.Tracker(self.state, os.path.join(self.state, "a.log"), {})
        self.set_env(REGISTRIES="hub|Docker Hub|registry-1.docker.io")
        self.reg = Registry(self.data)
        self.reg.image("library/app", "1", [b"layer"])

    def untouched(self):
        self.assertEqual(app.DEVICES.names(), {})
        self.assertEqual([t for t, _, _ in self.reg.store.tags("library/app")], ["1"])

    def test_switched_off(self):
        app.ALLOW_DELETE = False
        for route, body in self.BODIES.items():
            with self.subTest(route=route):
                self.assertEqual(self.server.post(route, body)[0], 403)
        self.untouched()

    def test_the_custom_header_is_required(self):
        for route, body in self.BODIES.items():
            with self.subTest(route=route):
                self.assertEqual(self.server.post(route, body, header=False)[0], 403)
        self.untouched()

    def test_cross_origin_requests_are_refused(self):
        for route, body in self.BODIES.items():
            with self.subTest(route=route):
                status, _ = self.server.post(route, body, extra={"Origin": "https://evil.example"})
                self.assertEqual(status, 403)
        self.untouched()

    def test_same_origin_is_allowed(self):
        origin = f"http://127.0.0.1:{self.server.port}"
        status, _ = self.server.post("/api/devices", self.BODIES["/api/devices"], extra={"Origin": origin})
        self.assertEqual(status, 200)

    def test_the_admin_token(self):
        app.ADMIN_TOKEN = "s3cret"
        for route, body in self.BODIES.items():
            for token in (None, "", "wrong", "s3cre", "s3cret-and-more", "S3CRET"):
                with self.subTest(route=route, token=token):
                    self.assertEqual(self.server.post(route, body, token=token)[0], 401)
            with self.subTest(route=route, token="ok"):
                self.assertEqual(self.server.post(route, body, token="s3cret")[0], 200)
        self.assertEqual(app.DEVICES.names(), {"10.0.0.7": "Laptop"})

    def test_a_token_in_any_other_form_is_not_accepted(self):
        app.ADMIN_TOKEN = "s3cret"
        status, _ = self.server.post("/api/devices", self.BODIES["/api/devices"],
                                     extra={"Authorization": "Basic czNjcmV0"})
        self.assertEqual(status, 401)
        status, _ = self.server.post("/api/devices", self.BODIES["/api/devices"], extra={"Authorization": "s3cret"})
        self.assertEqual(status, 401)

    def test_no_token_configured_means_the_header_check_alone(self):
        for route, body in self.BODIES.items():
            with self.subTest(route=route):
                self.assertEqual(self.server.post(route, body)[0], 200)

    def test_bad_bodies(self):
        for route in WRITE_ROUTES:
            for body in (b"", b"not json", b"[1, 2]", b'"text"', b"null", b"x" * 5000):
                with self.subTest(route=route, body=body[:12]):
                    self.assertEqual(self.server.post(route, body)[0], 400)
        self.untouched()

    def test_unknown_routes(self):
        self.assertEqual(self.server.post("/api/nothing", {})[0], 404)
        self.assertEqual(self.server.request("GET", "/api/delete")[0], 404)   # writes are POST only


class ClearErrors(HttpCase):
    def setUp(self):
        super().setUp()
        self.log = os.path.join(self.state, "access.log")
        app.TRACKER = app.Tracker(self.state, self.log, {"registry-1.docker.io": "docker"})
        with open(self.log, "w") as fh:
            for line in (blob(T0), blob(T0 + 1, status=429), blob(T0 + 2, status=502, ip="10.0.0.9")):
                fh.write(json.dumps(line) + "\n")
        app.TRACKER.poll()

    def test_clearing_resets_what_the_page_shows(self):
        before = self.get("/api/failures?scope=docker&id=docker")[1]
        self.assertEqual(before["total"], 2)
        status, data = self.server.post("/api/failures/clear", {"scope": "docker", "id": "docker"})
        self.assertEqual((status, data["result"]), (200, {"cleared": 2}))
        self.assertEqual(data["snapshot"]["stats"]["totals"]["docker"][4], 0)
        self.assertEqual(self.get("/api/failures?scope=docker&id=docker")[1]["total"], 0)

    def test_bad_requests(self):
        for req in ({"scope": "docker"}, {"scope": "x", "id": "*"}, {"scope": "docker", "id": "A B"}):
            with self.subTest(req=req):
                self.assertEqual(self.server.post("/api/failures/clear", req)[0], 400)
        self.assertEqual(self.get("/api/failures?scope=docker&id=docker")[1]["total"], 2)

    def test_apt_scope_without_apt_stats_is_not_found(self):
        self.assertEqual(self.server.post("/api/failures/clear", {"scope": "apt", "id": "*"})[0], 404)


class Deleting(HttpCase):
    def test_delete_over_http(self):
        self.set_env(REGISTRIES="hub|Docker Hub|registry-1.docker.io")
        reg = Registry(self.data)
        reg.image("library/app", "1", [b"layer"])
        status, data = self.server.post("/api/delete", {"scope": "tag", "registry": "hub", "repo": "library/app", "tag": "1"})
        self.assertEqual(status, 200)
        self.assertEqual(data["result"]["tags"], 1)
        self.assertEqual(reg.store.repositories(), [])

    def test_errors_map_to_status_codes(self):
        self.set_env(REGISTRIES="hub|Docker Hub|registry-1.docker.io")
        self.assertEqual(self.server.post("/api/delete", {"scope": "bogus"})[0], 400)
        self.assertEqual(self.server.post("/api/delete", {"scope": "repo", "registry": "nope", "repo": "a/b"})[0], 404)
        self.assertEqual(self.server.post("/api/delete", {"scope": "repo", "registry": "hub", "repo": "a/b"})[0], 404)


if __name__ == "__main__":
    import unittest
    unittest.main()

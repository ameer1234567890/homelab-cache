"""Settings, parsing and small pure helpers."""
import os
import subprocess
import sys
import unittest

from support import ROOT, AppTestCase, app


class ParseSize(unittest.TestCase):
    def test_sizes(self):
        cases = {"": 0, "0": 0, "  ": 0, "500MB": 500 * 10**6, "50GB": 50 * 10**9, "1.5TB": 1500 * 10**9,
                 "20GiB": 20 * 2**30, "10 mb": 10 * 10**6, "2k": 2000, "100": 100}
        for text, expected in cases.items():
            with self.subTest(text=text):
                self.assertEqual(app.parse_size(text), expected)

    def test_rejects_garbage(self):
        for text in ("lots", "5XB", "GB", "-5GB", "1..5GB", "5 GB extra"):
            with self.subTest(text=text), self.assertRaises(ValueError):
                app.parse_size(text)


class Formatting(unittest.TestCase):
    def test_fmt_bytes(self):
        self.assertEqual(app.fmt_bytes(0), "0 B")
        self.assertEqual(app.fmt_bytes(999), "999 B")
        self.assertEqual(app.fmt_bytes(1500), "1.5 kB")
        self.assertEqual(app.fmt_bytes(2_500_000_000), "2.5 GB")

    def test_short_ua(self):
        self.assertEqual(app.short_ua(""), "")
        self.assertEqual(app.short_ua(None), "")
        self.assertEqual(app.short_ua("docker/24.0.7 go/go1.20 git-commit/x os/linux"), "docker 24.0.7")
        self.assertEqual(app.short_ua("containerd/1.7.2"), "containerd 1.7.2")
        self.assertEqual(app.short_ua("apt 2.6.1 (amd64)"), "apt 2.6.1 (amd64)")
        self.assertEqual(app.short_ua("SomeTool/1.0 extra words"), "SomeTool/1.0")

    def test_failure_meaning(self):
        self.assertIn("rate limiting", app.failure_meaning(429, "docker"))
        self.assertIn("closed the connection", app.failure_meaning(499, "docker"))
        self.assertIn("mirror", app.failure_meaning(503, "apt"))
        self.assertTrue(app.failure_meaning(418, "docker"))   # unknown codes still get a reason
        self.assertTrue(app.failure_meaning(599, "apt"))


class Registries(AppTestCase):
    def test_lines_and_comments(self):
        self.set_env(REGISTRIES="# a comment\n\nghcr|GitHub|ghcr.io\nquay|Quay|quay.io\nplain\n")
        regs = {r["id"]: r for r in app.parse_registries()}
        self.assertEqual(set(regs), {"ghcr", "quay", "plain"})
        self.assertEqual(regs["ghcr"]["upstream"], "ghcr.io")
        self.assertEqual(regs["ghcr"]["name"], "GitHub")
        self.assertEqual(regs["plain"]["name"], "plain")          # the name falls back to the id
        self.assertIsNone(regs["plain"]["endpoint"])

    def test_unknown_folders_are_picked_up(self):
        self.set_env(REGISTRIES="ghcr|GitHub|ghcr.io")
        os.makedirs(os.path.join(self.data, "stray"))
        os.makedirs(os.path.join(self.data, ".hidden"))
        open(os.path.join(self.data, "afile"), "w").close()
        self.assertEqual({r["id"] for r in app.parse_registries()}, {"ghcr", "stray"})

    def test_apt_mirrors(self):
        self.set_env(APT_MIRRORS="debian|Debian|deb.debian.org\nbad|Bad|-not a host\nshort|only\n")
        self.assertEqual(app.parse_apt_mirrors(), [{"id": "debian", "name": "Debian", "host": "deb.debian.org"}])

    def test_apt_port(self):
        self.assertEqual(app.apt_http_port(), 80)
        for value, expected in (("8081", 8081), ("abc", 80), ("0", 80), ("70000", 80)):
            with self.subTest(value=value):
                self.set_env(APT_HTTP_PORT=value)
                self.assertEqual(app.apt_http_port(), expected)


class ClientNames(AppTestCase):
    def test_file_names(self):
        with open(app.CLIENTS_FILE, "w") as fh:
            fh.write("# comment\n192.168.1.5|Living room PC\n\nbroken line\n192.168.1.6 | NAS \n|nameless\n10.0.0.1|\n")
        self.assertEqual(app.load_client_file_names(), {"192.168.1.5": "Living room PC", "192.168.1.6": "NAS"})

    def test_missing_file_is_fine(self):
        self.assertEqual(app.load_client_file_names(), {})

    def test_ui_names_override_the_file(self):
        with open(app.CLIENTS_FILE, "w") as fh:
            fh.write("192.168.1.5|From file\n192.168.1.6|Other\n")
        app.DEVICES = app.DeviceNames(os.path.join(self.state, "devices.json"))
        app.DEVICES.set("192.168.1.5", "From UI")
        self.assertEqual(app.load_client_names(), {"192.168.1.5": "From UI", "192.168.1.6": "Other"})


class Devices(AppTestCase):
    def setUp(self):
        super().setUp()
        self.path = os.path.join(self.state, "devices.json")
        app.DEVICES = app.DeviceNames(self.path)

    def test_names_survive_a_restart(self):
        app.run_devices({"ip": "10.0.0.7", "name": "  Laptop "})
        self.assertEqual(app.DeviceNames(self.path).names(), {"10.0.0.7": "Laptop"})

    def test_empty_name_removes_it(self):
        app.run_devices({"ip": "10.0.0.7", "name": "Laptop"})
        app.run_devices({"ip": "10.0.0.7", "name": ""})
        self.assertEqual(app.DEVICES.names(), {})

    def test_validation(self):
        bad = [{"ip": "not-an-ip", "name": "x"}, {"ip": "", "name": "x"}, {"ip": "10.0.0.1", "name": "x" * 61},
               {"ip": "10.0.0.1", "name": "bad\x07name"}, {}]
        for req in bad:
            with self.subTest(req=req), self.assertRaises(ValueError):
                app.run_devices(req)

    def test_limit(self):
        app.DeviceNames.MAX = 2
        self.addCleanup(setattr, app.DeviceNames, "MAX", 1000)
        app.DEVICES.set("10.0.0.1", "a")
        app.DEVICES.set("10.0.0.2", "b")
        with self.assertRaises(ValueError):
            app.DEVICES.set("10.0.0.3", "c")
        app.DEVICES.set("10.0.0.1", "renamed")               # renaming an existing one is still fine


class VersionSettings(unittest.TestCase):
    """The footer version comes from the build; it is read when the module loads, so use a fresh interpreter."""

    def load(self, **env):
        clean = {k: v for k, v in os.environ.items() if not k.startswith("APP_VERSION")}
        clean.update(env)
        code = "import app; print(app.APP_VERSION); print(app.APP_VERSION_URL)"
        out = subprocess.run([sys.executable, "-c", code], cwd=os.path.join(ROOT, "ui"), env=clean,
                             capture_output=True, text=True, check=True).stdout.splitlines()
        return out[0], (out[1] if len(out) > 1 else "")

    def test_defaults(self):
        self.assertEqual(self.load(), ("dev", ""))

    def test_from_the_build(self):
        url = "https://github.com/o/r/tree/v1.2.3"
        self.assertEqual(self.load(APP_VERSION="1.2.3", APP_VERSION_URL=url), ("1.2.3", url))

    def test_only_web_links_are_accepted(self):
        for bad in ("javascript:alert(1)", "data:text/html,x", "ftp://host/x", "//evil.example/x"):
            with self.subTest(url=bad):
                self.assertEqual(self.load(APP_VERSION="1", APP_VERSION_URL=bad)[1], "")

    def test_blank_version_means_dev(self):
        self.assertEqual(self.load(APP_VERSION="  ")[0], "dev")


if __name__ == "__main__":
    unittest.main()

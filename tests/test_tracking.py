"""Statistics built from the nginx access logs, the failed-request report and clearing it."""
import json
import os
import time

from support import AppTestCase, app

DIGEST_A = "sha256:" + "a" * 64
DIGEST_B = "sha256:" + "b" * 64
T0 = 1_700_000_000.0


def blob(t, status=200, ip="10.0.0.2", digest=DIGEST_A, host="registry-1.docker.io", nbytes=1000, **extra):
    return dict({"h": host, "u": f"/v2/library/alpine/blobs/{digest}", "m": "GET", "s": status, "t": t, "ip": ip,
                 "ua": "docker/24.0.7 go/go1.20", "rt": 0.5, "b": nbytes}, **extra)


def apt(t, status=200, cache="HIT", uri="/debian/pool/main/h/htop/htop_3.2.2_amd64.deb", method="GET",
        ip="10.0.0.3", host="deb.debian.org", nbytes=500):
    return {"h": host, "u": uri, "m": method, "s": status, "t": t, "ip": ip, "c": cache,
            "ua": "APT-HTTP/1.3 (2.6.1)", "b": nbytes}


class LogCase(AppTestCase):
    def write_log(self, path, lines, newline=True):
        with open(path, "a", encoding="utf-8") as fh:
            for line in lines:
                fh.write((line if isinstance(line, str) else json.dumps(line)) + ("\n" if newline else ""))


class DockerTracking(LogCase):
    def setUp(self):
        super().setUp()
        self.log = os.path.join(self.state, "access.log")
        self.tracker = app.Tracker(self.state, self.log, {"registry-1.docker.io": "docker", "ghcr.io": "ghcr"})
        app.TRACKER = self.tracker

    def totals(self, regid="docker"):
        return self.tracker.stats_snapshot()["totals"].get(regid)

    def test_not_enabled_without_a_log(self):
        self.assertFalse(self.tracker.enabled)
        self.tracker.poll()                                    # must not raise
        self.assertEqual(self.tracker.stats_snapshot()["totals"], {})

    def test_first_download_is_a_miss_and_a_repeat_is_a_hit(self):
        self.write_log(self.log, [blob(T0, nbytes=1000), blob(T0 + 60, nbytes=1000)])
        self.tracker.poll()
        # [hits, misses, bytes from cache, bytes from upstream, failures]
        self.assertEqual(self.totals(), [1, 1, 1000, 1000, 0])

    def test_unrelated_lines_are_ignored(self):
        self.write_log(self.log, [
            blob(T0, host="unknown.example"),                              # a host the cache does not serve
            dict(blob(T0), u="/v2/"),                                      # not a manifest or blob request
            dict(blob(T0), m="DELETE"),
            dict(blob(T0), u="/v2/Bad_Repo/blobs/" + DIGEST_A),            # invalid repository name
            "this is not json", "{broken",
            blob(T0 + 1),                                                  # the one good line
        ])
        self.tracker.poll()
        self.assertEqual(self.totals(), [0, 1, 0, 1000, 0])

    def test_a_partial_last_line_waits_for_its_newline(self):
        self.write_log(self.log, [blob(T0)])
        self.write_log(self.log, [json.dumps(blob(T0 + 100))[:25]], newline=False)
        self.tracker.poll()
        self.assertEqual(self.totals()[1], 1)
        with open(self.log, "a") as fh:
            fh.write(json.dumps(blob(T0 + 100))[25:] + "\n")
        self.tracker.poll()
        self.assertEqual(sum(self.totals()[:2]), 2)

    def test_polling_twice_does_not_count_twice(self):
        self.write_log(self.log, [blob(T0)])
        self.tracker.poll()
        self.tracker.poll()
        self.assertEqual(self.totals(), [0, 1, 0, 1000, 0])

    def test_a_truncated_log_is_read_again_from_the_start(self):
        self.write_log(self.log, [blob(T0), blob(T0 + 100, digest=DIGEST_B)])
        self.tracker.poll()
        with open(self.log, "w") as fh:                        # rotated: smaller than the saved offset
            fh.write(json.dumps(blob(T0 + 200, digest="sha256:" + "c" * 64)) + "\n")
        self.tracker.poll()
        self.assertEqual(sum(self.totals()[:2]), 3)

    def test_failed_downloads_are_counted_and_recorded(self):
        self.write_log(self.log, [blob(T0, status=429), blob(T0 + 1, status=429, ip="10.0.0.9"),
                                  blob(T0 + 2, status=502, digest=DIGEST_B), blob(T0 + 3, host="ghcr.io", status=404)])
        self.tracker.poll()
        self.assertEqual(self.totals()[4], 3)
        self.assertEqual(self.totals("ghcr")[4], 1)
        rows = self.tracker.failures("docker")
        self.assertEqual(sorted(r["status"] for r in rows), [429, 429, 502])
        self.assertEqual({r["source"] for r in self.tracker.failures("*")}, {"docker", "ghcr"})

    def test_failure_report(self):
        with open(app.CLIENTS_FILE, "w") as fh:
            fh.write("10.0.0.9|Workshop PC\n")
        self.write_log(self.log, [blob(T0, status=429), blob(T0 + 1, status=429, ip="10.0.0.9"),
                                  blob(T0 + 2, status=502, digest=DIGEST_B)])
        self.tracker.poll()
        report = app.failure_report("docker", "docker", 0)
        self.assertEqual(report["total"], 3)
        self.assertEqual([i["t"] for i in report["items"]], sorted((i["t"] for i in report["items"]), reverse=True))
        self.assertEqual(report["by_status"][0]["status"], 429)
        self.assertEqual(report["by_status"][0]["count"], 2)
        self.assertIn("rate limiting", report["by_status"][0]["meaning"])
        self.assertIn("Workshop PC", {c["name"] for c in report["by_client"]})
        self.assertEqual(app.failure_report("docker", "docker", T0 + 1.5)["total"], 1)     # `since` filters

    def test_failure_report_validation(self):
        for scope, ident in (("nope", "docker"), ("docker", "../x"), ("docker", "UPPER"), ("docker", "")):
            with self.subTest(scope=scope, ident=ident), self.assertRaises(ValueError):
                app.failure_report(scope, ident, 0)
        app.TRACKER = None
        with self.assertRaises(app.NotFound):
            app.failure_report("docker", "*", 0)

    def test_clear_one_registry_keeps_the_rest(self):
        self.write_log(self.log, [blob(T0), blob(T0 + 1, status=429), blob(T0 + 2, host="ghcr.io", status=429)])
        self.tracker.poll()
        self.assertEqual(app.run_clear_failures({"scope": "docker", "id": "docker"}), {"cleared": 1})
        self.assertEqual(self.tracker.failures("docker"), [])
        self.assertEqual(self.totals(), [0, 1, 0, 1000, 0])                # the successful download is still counted
        for counts in self.tracker.stats_snapshot()["days"]["docker"].values():
            self.assertEqual(counts[4], 0)
        self.assertEqual(self.totals("ghcr")[4], 1)                        # other registries untouched
        self.assertEqual(len(self.tracker.failures("ghcr")), 1)

    def test_clear_everything(self):
        self.write_log(self.log, [blob(T0, status=429), blob(T0 + 1, host="ghcr.io", status=500)])
        self.tracker.poll()
        self.assertEqual(app.run_clear_failures({"scope": "docker", "id": "*"}), {"cleared": 2})
        self.assertEqual(self.tracker.failures("*"), [])
        self.assertEqual([v[4] for v in self.tracker.stats_snapshot()["totals"].values()], [0, 0])

    def test_clearing_nothing_is_fine(self):
        self.assertEqual(app.run_clear_failures({"scope": "docker", "id": "docker"}), {"cleared": 0})
        self.assertEqual(app.run_clear_failures({"scope": "docker", "id": "*"}), {"cleared": 0})

    def test_a_clear_is_saved_and_survives_a_restart(self):
        self.write_log(self.log, [blob(T0, status=429)])
        self.tracker.poll()
        self.tracker.save(force=True)
        self.tracker.clear_failures("docker")
        reloaded = app.Tracker(self.state, self.log, {"registry-1.docker.io": "docker"})
        self.assertEqual(reloaded.failures("*"), [])
        self.assertEqual(reloaded.stats_snapshot()["totals"]["docker"][4], 0)

    def test_clear_validation(self):
        bad = [{}, {"scope": "nope", "id": "*"}, {"scope": "docker"}, {"scope": "docker", "id": "../../x"},
               {"scope": "docker", "id": 5}, {"scope": "docker", "id": ["*"]}]
        for req in bad:
            with self.subTest(req=req), self.assertRaises(ValueError):
                app.run_clear_failures(req)
        app.TRACKER = None
        with self.assertRaises(app.NotFound):
            app.run_clear_failures({"scope": "docker", "id": "*"})

    def test_clients_and_software_are_remembered(self):
        self.write_log(self.log, [blob(T0, ip="10.0.0.2")])
        self.tracker.poll()
        self.assertIn("10.0.0.2", self.tracker.seen())
        self.assertEqual(app.short_ua(self.tracker.client_software()["10.0.0.2"]), "docker 24.0.7")


class AptTracking(LogCase):
    def setUp(self):
        super().setUp()
        self.log = os.path.join(self.state, "apt-access.log")
        self.stats = app.AptStats(self.state, self.log, {"deb.debian.org": "debian"})
        app.APT_STATS = self.stats

    def totals(self):
        return self.stats.state["totals"].get("debian")

    def test_hits_misses_and_failures(self):
        self.write_log(self.log, [
            apt(T0, cache="MISS", nbytes=500), apt(T0 + 1, cache="HIT", nbytes=500),
            apt(T0 + 2, cache="REVALIDATED", status=304, nbytes=0),
            apt(T0 + 3, status=404, cache="MISS"),                 # normal for apt: not a failure
            apt(T0 + 4, status=502, cache="MISS"),
            apt(T0 + 5, method="HEAD"),                            # ignored
            apt(T0 + 6, host="other.example"),                     # not a configured mirror
        ])
        self.stats.poll()
        # [from cache, from mirror, bytes from cache, bytes from mirror, failures]
        self.assertEqual(self.totals(), [2, 1, 500, 500, 1])
        self.assertEqual([r["status"] for r in self.stats.failures("debian")], [502])

    def test_clear(self):
        self.write_log(self.log, [apt(T0, cache="MISS"), apt(T0 + 1, status=503), apt(T0 + 2, status=500)])
        self.stats.poll()
        self.assertEqual(app.run_clear_failures({"scope": "apt", "id": "debian"}), {"cleared": 2})
        self.assertEqual(self.stats.failures("*"), [])
        self.assertEqual(self.totals(), [0, 1, 0, 500, 0])
        for counts in self.stats.state["days"]["debian"].values():
            self.assertEqual(counts[4], 0)

    def test_apt_scope_needs_apt_stats(self):
        app.APT_STATS = None
        with self.assertRaises(app.NotFound):
            app.run_clear_failures({"scope": "apt", "id": "*"})

    def test_a_clear_is_saved(self):
        self.write_log(self.log, [apt(T0, status=502)])
        self.stats.poll()
        self.stats.clear_failures("*")
        with open(os.path.join(self.state, "apt-stats.json"), encoding="utf-8") as fh:
            self.assertEqual(json.load(fh)["failures"], {})


class Bounds(LogCase):
    def test_failure_lists_are_capped(self):
        tracker = app.Tracker(self.state, os.path.join(self.state, "x.log"), {})
        for i in range(tracker.MAX_FAILURES + 50):
            tracker._record_failure("docker", [float(i), "10.0.0.2", 429, "r", DIGEST_A, 0.1])
        rows = tracker.failures("docker")
        self.assertEqual(len(rows), tracker.MAX_FAILURES)
        self.assertEqual(rows[-1]["t"], float(tracker.MAX_FAILURES + 49))     # the newest are the ones kept


if __name__ == "__main__":
    import unittest
    unittest.main()

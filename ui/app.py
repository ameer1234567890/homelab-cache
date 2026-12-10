#!/usr/bin/env python3
"""Web UI for a set of Docker registry pull-through caches.

* Reads the registries' on-disk storage (docker/registry/v2/...) directly. In proxy mode the
  registry's tag API asks the upstream, which says nothing about what is cached locally.
* Ingests nginx's JSON access log to learn which client requested what, and why a layer that a
  manifest lists is not cached.
* Can delete images, whole registries, or everything. A pull-through registry refuses API deletes,
  so files are removed directly and unreferenced blobs are swept.

Standard library only.
"""
import bisect
import hashlib
import hmac
import ipaddress
import json
import mimetypes
import os
import posixpath
import re
import shutil
import ssl
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlparse

DATA_DIR = os.environ.get("DATA_DIR", "/data")
PUBLIC_CERT_DIR = os.environ.get("PUBLIC_CERT_DIR", "/run/public-certs")
STATIC_DIR = os.path.realpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "static"))
STATE_DIR = os.environ.get("STATE_DIR", os.path.join(DATA_DIR, ".registry-cache"))
ACCESS_LOG = os.environ.get("ACCESS_LOG", os.path.join(STATE_DIR, "access.log"))
CLIENTS_FILE = os.environ.get("CLIENTS_FILE", "/etc/registry-cache/clients.conf")
CACHE_TTL = os.environ.get("CACHE_TTL", "")
SCAN_TTL = int(os.environ.get("SCAN_TTL", "30"))
PORT = int(os.environ.get("PORT", "8080"))
ALLOW_DELETE = os.environ.get("UI_ALLOW_DELETE", "true").strip().lower() not in ("0", "false", "no", "off")
ADMIN_TOKEN = os.environ.get("UI_ADMIN_TOKEN", "")
APP_VERSION = os.environ.get("APP_VERSION", "").strip() or "dev"
APP_VERSION_URL = os.environ.get("APP_VERSION_URL", "").strip()
if not APP_VERSION_URL.startswith(("https://", "http://")):
    APP_VERSION_URL = ""  # only ever link to a web page
LOG_MAX_BYTES = int(os.environ.get("ACCESS_LOG_MAX_MB", "20")) * 1024 * 1024

MAX_JSON_BYTES = 4 * 1024 * 1024
INDEX_TYPES = {
    "application/vnd.oci.image.index.v1+json",
    "application/vnd.docker.distribution.manifest.list.v2+json",
}
HEX64 = re.compile(r"^[0-9a-f]{64}$")
DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
TAG_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}$")
_SEG = r"[a-z0-9]+(?:(?:[._]|__|-+)[a-z0-9]+)*"
REPO_RE = re.compile(rf"^{_SEG}(?:/{_SEG})*$")
LOG_URI = re.compile(r"^/v2/(.+)/(manifests|blobs)/([^/?#]+)")


class NotFound(Exception):
    pass


# --------------------------------------------------------------------------- config
def parse_registries():
    """REGISTRIES = lines of `id|name|hostname`; unknown folders in DATA_DIR are added.

    The hostname is what clients type (ghcr.io), so it doubles as the registry's endpoint.
    """
    regs = []
    for line in os.environ.get("REGISTRIES", "").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        parts = [p.strip() for p in line.split("|")]
        parts += [""] * (3 - len(parts))
        rid, name, upstream = parts[:3]
        if rid:
            regs.append({"id": rid, "name": name or rid, "upstream": upstream, "endpoint": upstream or None})
    known = {r["id"] for r in regs}
    try:
        for entry in sorted(os.listdir(DATA_DIR)):
            if entry not in known and not entry.startswith(".") \
                    and os.path.isdir(os.path.join(DATA_DIR, entry)):
                regs.append({"id": entry, "name": entry, "upstream": "", "endpoint": None})
    except OSError:
        pass
    return regs


def parse_apt_mirrors():
    """APT_MIRRORS = lines of `id|name|hostname` (set by entrypoint.sh); empty when apt caching is off."""
    mirrors = []
    for line in os.environ.get("APT_MIRRORS", "").splitlines():
        parts = [p.strip() for p in line.split("|")]
        if len(parts) >= 3 and parts[0] and HOSTNAME_RE.match(parts[2]):
            mirrors.append({"id": parts[0], "name": parts[1] or parts[0], "host": parts[2]})
    return mirrors


def apt_http_port():
    """The host port clients use for apt (80 unless APT_HTTP_PORT says otherwise)."""
    try:
        port = int(os.environ.get("APT_HTTP_PORT", "80"))
    except ValueError:
        return 80
    return port if 0 < port < 65536 else 80


def load_client_file_names():
    """clients.conf: `ip|friendly name` per line (read-only; mounted from the host)."""
    names = {}
    try:
        with open(CLIENTS_FILE, "r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if line and not line.startswith("#") and "|" in line:
                    ip, _, name = line.partition("|")
                    if ip.strip() and name.strip():
                        names[ip.strip()] = name.strip()
    except OSError:
        pass
    return names


def load_client_names():
    """Every friendly name in use: clients.conf, overridden by names given on the Devices tab."""
    names = load_client_file_names()
    if DEVICES:
        names.update(DEVICES.names())
    return names


class DeviceNames:
    """Names given to client addresses on the Devices tab, kept in the state folder (clients.conf is read-only)."""

    MAX = 1000

    def __init__(self, path):
        self.path = path
        self.lock = threading.Lock()
        self._names = {}
        try:
            with open(path, "r", encoding="utf-8") as fh:
                loaded = json.load(fh)
            if isinstance(loaded, dict) and isinstance(loaded.get("names"), dict):
                self._names = {str(k): str(v) for k, v in loaded["names"].items() if str(k) and str(v)}
        except (OSError, ValueError):
            pass

    def names(self):
        with self.lock:
            return dict(self._names)

    def set(self, ip, name):
        """Name an address; an empty name removes the name."""
        with self.lock:
            if name:
                if ip not in self._names and len(self._names) >= self.MAX:
                    raise ValueError(f"At most {self.MAX} devices can be named.")
                self._names[ip] = name
            else:
                self._names.pop(ip, None)
            payload = json.dumps({"v": 1, "names": self._names}, indent=1, sort_keys=True)
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(payload)
        os.replace(tmp, self.path)


DEVICES = None


def note_seen(state, ip, t):
    """Remember when a client address last made a request."""
    seen = state.setdefault("seen", {})
    if t > seen.get(ip, 0):
        seen[ip] = t
    if len(seen) > 2000:
        for old in sorted(seen, key=seen.get)[:200]:
            del seen[old]


def short_ua(ua):
    """A short client description from a User-Agent: `docker 24.0.7`, `apt 2.6.1`, or its first word."""
    ua = (ua or "").strip()
    if not ua:
        return ""
    if ua.startswith("apt "):
        return ua
    docker = re.search(r"\bdocker/([\w.+~-]+)", ua)
    if docker:
        return "docker " + docker.group(1)
    for key in ("containerd", "podman", "skopeo", "buildkit", "crane", "curl"):
        hit = re.search(r"\b" + key + r"/([\w.+~-]+)", ua, re.I)
        if hit:
            return key + " " + hit.group(1)
    return ua.split(" ")[0][:40]


def run_devices(req):
    """Name (or un-name) one client address. Names are plain text, kept as given."""
    ip = str(req.get("ip") or "").strip()
    try:
        ipaddress.ip_address(ip)
    except ValueError:
        raise ValueError("That is not an IP address.")
    name = str(req.get("name") or "").strip()
    if len(name) > 60:
        raise ValueError("A name can be at most 60 characters.")
    if any(ord(c) < 32 or ord(c) == 127 for c in name):
        raise ValueError("A name cannot contain control characters.")
    DEVICES.set(ip, name)
    return {"ip": ip, "name": name}


def device_list():
    """Every client address the cache knows: seen on Docker or apt requests, or named somewhere."""
    file_names = load_client_file_names()
    ui_names = DEVICES.names() if DEVICES else {}
    seen_docker = TRACKER.seen() if TRACKER else {}
    seen_apt = APT_STATS.seen() if APT_STATS else {}
    docker_ua = TRACKER.client_software() if TRACKER else {}
    apt_ua = APT_STATS.client_software() if APT_STATS else {}
    rows = []
    for ip in set(file_names) | set(ui_names) | set(seen_docker) | set(seen_apt):
        rows.append({
            "ip": ip,
            "name": ui_names.get(ip) or file_names.get(ip),
            "source": "ui" if ip in ui_names else "file" if ip in file_names else None,
            "file_name": file_names.get(ip),
            "docker_last": seen_docker.get(ip), "apt_last": seen_apt.get(ip),
            "docker_ua": short_ua(docker_ua.get(ip)) or None, "apt_ua": short_ua(apt_ua.get(ip)) or None,
        })
    rows.sort(key=lambda r: (-(max(r["docker_last"] or 0, r["apt_last"] or 0)), r["ip"]))
    return rows


FAILURE_MEANING = {
    "docker": {
        401: "The upstream registry asked for credentials that the cache did not have, or rejected the ones it sent.",
        403: "The upstream registry refused the request.",
        404: "The layer no longer exists on the upstream registry.",
        429: "The upstream registry is rate limiting the cache. Wait, or add credentials to raise the limit.",
        500: "The upstream registry had an internal error.",
        502: "The cache could not get a valid answer from the upstream registry.",
        503: "The upstream registry was unavailable.",
        504: "The upstream registry did not answer in time.",
    },
    "apt": {
        500: "The mirror had an internal error.",
        502: "The cache could not get a valid answer from the mirror.",
        503: "The mirror was unavailable.",
        504: "The mirror did not answer in time.",
    },
}


def failure_meaning(status, scope):
    """A plain-language reason for the HTTP status a failed request ended with."""
    if status == 499:
        return "The client closed the connection before the download finished."
    known = FAILURE_MEANING.get(scope, {})
    if status in known:
        return known[status]
    return "The server refused or could not find the request." if status < 500 else "The server failed to answer."


def failure_report(scope, ident, since):
    """The recent failed requests of one registry or mirror (or all with `*`), newest first, with a summary."""
    if scope not in ("docker", "apt"):
        raise ValueError("scope must be docker or apt")
    if ident != "*" and not re.fullmatch(r"[a-z0-9-]{1,40}", ident or ""):
        raise ValueError("a valid id is required")
    source = TRACKER if scope == "docker" else APT_STATS
    if source is None:
        raise NotFound("Statistics are not available.")
    names, software = load_client_names(), source.client_software()
    rows = sorted((r for r in source.failures(ident) if r["t"] >= since), key=lambda r: r["t"], reverse=True)
    items = [dict(r, name=names.get(r["ip"]), ua=short_ua(software.get(r["ip"])) or None,
                  meaning=failure_meaning(r["status"], scope)) for r in rows]
    by_status, by_client = {}, {}
    for r in items:
        by_status[r["status"]] = by_status.get(r["status"], 0) + 1
        by_client[r["ip"]] = by_client.get(r["ip"], 0) + 1
    return {
        "scope": scope, "id": ident, "total": len(items), "items": items,
        "by_status": [{"status": s, "count": n, "meaning": failure_meaning(s, scope)}
                      for s, n in sorted(by_status.items(), key=lambda kv: -kv[1])],
        "by_client": [{"ip": ip, "name": names.get(ip), "count": n}
                      for ip, n in sorted(by_client.items(), key=lambda kv: -kv[1])[:8]],
    }


def run_clear_failures(req):
    """Validate a clear-errors request and carry it out. Only the recorded failures go: no cached file is touched."""
    scope, ident = req.get("scope"), req.get("id")
    if scope not in ("docker", "apt"):
        raise ValueError("scope must be docker or apt")
    if ident != "*" and not re.fullmatch(r"[a-z0-9-]{1,40}", ident if isinstance(ident, str) else ""):
        raise ValueError("a valid id is required")
    source = TRACKER if scope == "docker" else APT_STATS
    if source is None:
        raise NotFound("Statistics are not available.")
    return {"cleared": source.clear_failures(ident)}


# --------------------------------------------------------------------------- tracking
class Tracker:
    """Aggregates nginx's JSON access log: who requested which manifest, and which blob fetches failed."""

    SLACK = 120          # seconds of tolerance between a request and the manifest being stored
    COALESCE = 10        # one pull sends several requests; same client within 10 s counts once
    HEAD_KEEP = 20
    MAX_EVENTS = 2000
    MAX_BLOB_RECORDS = 100000

    WRITE_WINDOW = 30    # a blob written within 30 s of a request ending was fetched by that request
    KEEP_DAYS = 90       # days of per-day statistics kept (lifetime totals are kept forever)

    def __init__(self, state_dir, log_path, host_to_id, blob_mtime=None):
        self.dir, self.log_path, self.host_to_id = state_dir, log_path, host_to_id
        self.blob_mtime = blob_mtime          # callable(registry id, digest) -> file mtime or None
        self.path = os.path.join(state_dir, "tracking.json")
        self.lock = threading.Lock()
        self.dirty = False
        self.last_save = 0.0
        self.state = {"v": 1, "since": time.time(), "offset": 0, "inode": 0,
                      "refs": {}, "blobs": {}, "uas": {}, "stats": {"days": {}, "totals": {}}}
        try:
            with open(self.path, "r", encoding="utf-8") as fh:
                loaded = json.load(fh)
            if isinstance(loaded, dict) and loaded.get("v") == 1:
                self.state.update(loaded)
        except (OSError, ValueError):
            pass
        self.state.setdefault("stats", {"days": {}, "totals": {}})      # state files from before statistics existed
        self.state.setdefault("seen", {})
        self.state.setdefault("failures", {})

    @property
    def enabled(self):
        return os.path.exists(self.log_path)

    @property
    def since(self):
        return self.state.get("since")

    # ---- ingestion
    def poll(self):
        try:
            st = os.stat(self.log_path)
        except OSError:
            return
        with self.lock:
            if st.st_ino != self.state["inode"] or st.st_size < self.state["offset"]:
                self.state["offset"], self.state["inode"] = 0, st.st_ino
            while self.state["offset"] < st.st_size:
                with open(self.log_path, "rb") as fh:
                    fh.seek(self.state["offset"])
                    data = fh.read(min(st.st_size - self.state["offset"], 8 * 1024 * 1024))
                end = data.rfind(b"\n")
                if end < 0:
                    break                       # only a partial line so far
                for line in data[:end + 1].splitlines():
                    try:
                        self._ingest(json.loads(line))
                    except (ValueError, KeyError, TypeError):
                        continue
                self.state["offset"] += end + 1
                self.dirty = True
            # Everything is ingested, so the log can be emptied once it grows large.
            if st.st_size > LOG_MAX_BYTES and self.state["offset"] >= st.st_size:
                try:
                    if os.stat(self.log_path).st_size == st.st_size:
                        os.truncate(self.log_path, 0)
                        self.state["offset"] = 0
                except OSError:
                    pass

    def seen(self):
        with self.lock:
            return dict(self.state["seen"])

    def client_software(self):
        with self.lock:
            return dict(self.state["uas"])

    def _ingest(self, o):
        regid = self.host_to_id.get(o.get("h"))
        match = LOG_URI.match(o.get("u") or "")
        if not regid or not match:
            return
        repo, kind, ref = match.groups()
        method = o.get("m")
        if method not in ("GET", "HEAD") or not REPO_RE.match(repo):
            return
        status, t, ip = int(o.get("s") or 0), float(o["t"]), str(o.get("ip") or "")
        ua = (o.get("ua") or "")[:120]
        if ua and ip:
            uas = self.state["uas"]
            uas[ip] = ua
            if len(uas) > 2000:
                uas.pop(next(iter(uas)))
        if ip:
            note_seen(self.state, ip, t)
        if self.state["since"] is None or t < self.state["since"]:
            self.state["since"] = t
        is_digest = bool(DIGEST_RE.match(ref))
        if kind == "manifests":
            if status == 200:
                if method == "GET" and is_digest:
                    self._ok(regid, ref, t)
                self._event(regid, repo, ref, t, ip)
            elif method == "GET" and is_digest:
                self._fail(regid, ref, status, t, ip)
        elif is_digest and method == "GET":
            if status in (200, 206):
                took = float(o.get("rt") or 0)
                self._count(regid, t, self._was_cached(regid, ref, t, took), int(o.get("b") or 0))
                self._ok(regid, ref, t)           # after classifying: a first success must not make itself a hit
            elif status >= 400:
                self._count_failure(regid, t)
                self._fail(regid, ref, status, t, ip)
                self._record_failure(regid, [round(t, 1), ip, status, repo, ref, round(float(o.get("rt") or 0), 1)])

    def _event(self, regid, repo, ref, t, ip):
        evs = self.state["refs"].setdefault(regid, {}).setdefault(repo, {}).setdefault(ref, [])
        if evs and evs[-1][1] == ip and t - evs[-1][0] <= self.COALESCE:
            return
        evs.append([round(t, 1), ip])
        if len(evs) > self.MAX_EVENTS:
            del evs[self.HEAD_KEEP:len(evs) - (self.MAX_EVENTS - self.HEAD_KEEP)]

    def _blob_rec(self, regid, digest):
        recs = self.state["blobs"].setdefault(regid, {})
        if digest not in recs and len(recs) >= self.MAX_BLOB_RECORDS:
            recs.pop(next(iter(recs)))
        return recs.setdefault(digest, {})

    def _ok(self, regid, digest, t):
        rec = self._blob_rec(regid, digest)
        rec["ok"] = min(rec.get("ok", t), round(t, 1))
        fail = rec.get("fail")
        if fail and t >= fail[1]:
            rec.pop("fail")

    def _fail(self, regid, digest, status, t, ip):
        self._blob_rec(regid, digest)["fail"] = [status, round(t), ip]

    # ---- hit / miss statistics
    def _was_cached(self, regid, digest, t, took):
        """Was this layer already in the cache when the client asked for it?

        The registry never says, so it is inferred. The log time is when the request ended, so it began
        at t - took. A blob file older than that existed beforehand: a hit. One written while the request
        ran was fetched from upstream by it: a miss. When the file cannot settle it (replayed log, blob
        since evicted or fetched again later), fall back to whether this layer was served before.
        """
        start = t - max(took, 0.0)
        mtime = self.blob_mtime(regid, digest) if self.blob_mtime else None
        if mtime is not None:
            if mtime < start - 1.0:               # a second of slack for coarse file timestamps: err towards "miss"
                return True
            if mtime <= t + self.WRITE_WINDOW:
                return False
        rec = self.state["blobs"].get(regid, {}).get(digest)
        first = rec.get("ok") if rec else None
        return first is not None and first < start

    def _add_stat(self, regid, t, deltas):
        stats = self.state["stats"]
        day = time.strftime("%Y-%m-%d", time.gmtime(t))
        days = stats["days"].setdefault(regid, {})
        if day not in days and len(days) >= self.KEEP_DAYS:
            for old in sorted(days)[:len(days) - self.KEEP_DAYS + 1]:
                del days[old]
        for arr in (days.setdefault(day, [0, 0, 0, 0, 0]), stats["totals"].setdefault(regid, [0, 0, 0, 0, 0])):
            for i, d in deltas:
                arr[i] += d

    def _count(self, regid, t, hit, nbytes):
        """[hits, misses, bytes served from cache, bytes fetched from upstream, failed requests]"""
        self._add_stat(regid, t, [(0, 1), (2, nbytes)] if hit else [(1, 1), (3, nbytes)])

    def _count_failure(self, regid, t):
        self._add_stat(regid, t, [(4, 1)])

    MAX_FAILURES = 300          # per registry: the most recent failed layer downloads, for the details dialog

    def _record_failure(self, regid, row):
        rows = self.state["failures"].setdefault(regid, [])
        rows.append(row)
        if len(rows) > self.MAX_FAILURES:
            del rows[:len(rows) - self.MAX_FAILURES]

    def failures(self, ident):
        """[time, client, status, repository, layer digest, seconds taken] for one registry, or for all with `*`."""
        with self.lock:
            fails = self.state["failures"]
            ids = list(fails) if ident == "*" else [ident]
            return [dict(zip(("t", "ip", "status", "repo", "digest", "took"), row), source=i)
                    for i in ids for row in fails.get(i, [])]

    def clear_failures(self, ident):
        """Forget the failed requests of one registry (or all with `*`): the details list and the failure counts."""
        with self.lock:
            stats = self.state["stats"]
            ids = set(self.state["failures"]) | set(stats["totals"]) | set(stats["days"]) if ident == "*" else {ident}
            cleared = sum(stats["totals"].get(i, [0] * 5)[4] for i in ids)
            for i in ids:
                self.state["failures"].pop(i, None)
                if i in stats["totals"]:
                    stats["totals"][i][4] = 0
                for counts in stats["days"].get(i, {}).values():
                    counts[4] = 0
            self.dirty = True
        self.save(force=True)
        return cleared

    def stats_snapshot(self):
        with self.lock:
            stats = self.state["stats"]
            return {"days": {r: {d: list(v) for d, v in days.items()} for r, days in stats["days"].items()},
                    "totals": {r: list(v) for r, v in stats["totals"].items()},
                    "since": self.state.get("since")}

    # ---- persistence
    def save(self, force=False):
        with self.lock:
            if not self.dirty or (not force and time.time() - self.last_save < 10):
                return
            payload = json.dumps(self.state, separators=(",", ":"))
            self.dirty = False
            self.last_save = time.time()
        try:
            os.makedirs(self.dir, exist_ok=True)
            tmp = self.path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                fh.write(payload)
            os.replace(tmp, self.path)
        except OSError:
            with self.lock:
                self.dirty = True

    # ---- queries
    def blob_info(self, regid, digest):
        with self.lock:
            rec = self.state["blobs"].get(regid, {}).get(digest)
            return dict(rec) if rec else None

    def tag_times_for(self, regid, repo):
        """ip -> sorted times of every request for a tag (not a digest) in this repository."""
        with self.lock:
            refs = self.state["refs"].get(regid, {}).get(repo, {})
            times = {}
            for ref, lst in refs.items():
                if not DIGEST_RE.match(ref):
                    for t, ip in lst:
                        times.setdefault(ip, []).append(t)
        for lst in times.values():
            lst.sort()
        return times

    def _events(self, regid, repo, tag, digest, tag_times=None):
        """Requests that count as pulls of this tag, oldest first, one per pull, plus client software."""
        if tag_times is None:
            tag_times = self.tag_times_for(regid, repo)
        with self.lock:
            refs = self.state["refs"].get(regid, {}).get(repo, {})
            own = list(refs.get(tag, []))
            by_digest = list(refs.get(digest, []))
            uas = dict(self.state["uas"])

        # When a client pulls tag X, it follows up with a request for X's digest. That follow-up belongs
        # to X's pull, not to every other tag that happens to share the digest.
        def follows_a_tag_pull(t, ip):
            times = tag_times.get(ip, ())
            i = bisect.bisect_left(times, t - self.COALESCE)
            return i < len(times) and times[i] <= t + self.COALESCE

        # A pull by digest alone (a pinned Kubernetes image, say) is not preceded by any tag request.
        evs = own + [e for e in by_digest if not follows_a_tag_pull(e[0], e[1])]
        evs.sort(key=lambda e: e[0])
        merged = []
        for t, ip in evs:                       # a tag request and the digest request that follows it are one pull
            if merged and merged[-1][1] == ip and t - merged[-1][0] <= self.COALESCE:
                continue
            merged.append([t, ip])
        return merged, uas

    def last_pull(self, regid, repo, tag, digest, touched, tag_times=None):
        """When a tag was last pulled. `touched` is the tag file's modification time, which the registry updates
        on every tag request, so it is a good record of the last pull even before tracking began."""
        merged, _ = self._events(regid, repo, tag, digest, tag_times)
        return max([touched] + [e[0] for e in merged])

    def last_digest_pull(self, regid, repo, digest):
        with self.lock:
            evs = self.state["refs"].get(regid, {}).get(repo, {}).get(digest, [])
            return max((e[0] for e in evs), default=0.0)

    def activity(self, regid, repo, tag, digest, cached_at, names):
        """Initial requester and later pulls for the current copy of a tag."""
        merged, uas = self._events(regid, repo, tag, digest)
        empty = {"initial": None, "later": [], "later_total": 0}
        if not merged:
            return empty
        # Only requests since the current copy was stored belong to it (older ones saw a previous copy).
        gen = [e for e in merged if e[0] >= cached_at - self.SLACK]
        if not gen:
            return empty

        def who(ip):
            return {"ip": ip, "name": names.get(ip), "ua": (uas.get(ip) or "").split(" ")[0] or None}

        initial = None
        later = gen
        # The first request is known if tracking was already running when this content was stored (so nothing
        # earlier can be missing), or if it is the very request that caused the store. Otherwise it predates the log.
        since = self.state.get("since")
        covered = (since is not None and since <= cached_at + self.SLACK) or gen[0][0] <= cached_at + self.SLACK
        if covered:
            initial = dict(who(gen[0][1]), t=gen[0][0])
            later = gen[1:]
        hosts = {}
        for t, ip in later:
            h = hosts.setdefault(ip, dict(who(ip), n=0, first=t, last=t))
            h["n"] += 1
            h["last"] = max(h["last"], t)
        return {"initial": initial,
                "later": sorted(hosts.values(), key=lambda h: h["last"], reverse=True),
                "later_total": len(later)}

    def forget(self, regid=None, repo=None, tags=None, digests=None, blobs=None, save=True):
        with self.lock:
            if regid is None:
                self.state["refs"], self.state["blobs"] = {}, {}
            elif repo is None:
                self.state["refs"].pop(regid, None)
                self.state["blobs"].pop(regid, None)
            else:
                repo_refs = self.state["refs"].get(regid, {})
                if tags is None:
                    repo_refs.pop(repo, None)
                else:
                    for ref in list(tags) + list(digests or ()):
                        repo_refs.get(repo, {}).pop(ref, None)
                recs = self.state["blobs"].get(regid, {})
                for d in blobs or ():
                    recs.pop(d, None)
            self.dirty = True
        if save:
            self.save(force=True)


TRACKER = None


def blob_mtime(regid, digest):
    """When a cached blob's file was last written, or None if it is not on disk."""
    hexd = (digest or "").partition(":")[2]
    if not HEX64.match(hexd):
        return None
    try:
        return os.stat(os.path.join(DATA_DIR, regid, "docker", "registry", "v2", "blobs", "sha256",
                                    hexd[:2], hexd, "data")).st_mtime
    except OSError:
        return None


# --------------------------------------------------------------------------- storage
class Store:
    """Accessor for one registry's `docker/registry/v2` tree."""

    def __init__(self, root):
        self.root = root
        self.blob_root = os.path.join(root, "blobs", "sha256")
        self.repo_root = os.path.join(root, "repositories")
        self._sizes = {}

    # ---- blobs
    def blob_path(self, digest):
        algo, _, hexd = (digest or "").partition(":")
        if algo != "sha256" or not HEX64.match(hexd):
            return None
        return os.path.join(self.blob_root, hexd[:2], hexd, "data")

    def size(self, digest):
        """On-disk size of a blob, or None if it is not cached."""
        if digest in self._sizes:
            return self._sizes[digest]
        path = self.blob_path(digest)
        try:
            size = os.stat(path).st_size if path else None
        except OSError:
            size = None
        self._sizes[digest] = size
        return size

    def read_json(self, digest):
        path = self.blob_path(digest)
        if not path:
            return None
        try:
            if os.stat(path).st_size > MAX_JSON_BYTES:
                return None
            with open(path, "rb") as fh:
                data = json.load(fh)
            return data if isinstance(data, dict) else None
        except (OSError, ValueError):
            return None

    def total_blob_bytes(self):
        total = count = 0
        try:
            with os.scandir(self.blob_root) as top:
                for shard in top:
                    if not shard.is_dir():
                        continue
                    with os.scandir(shard.path) as inner:
                        for blob in inner:
                            try:
                                total += os.stat(os.path.join(blob.path, "data")).st_size
                                count += 1
                            except OSError:
                                pass
        except OSError:
            pass
        return total, count

    def remove_blob(self, digest):
        """Delete one blob. Returns (existed, bytes_freed)."""
        path = self.blob_path(digest)
        if not path:
            return False, 0
        try:
            freed = os.stat(path).st_size
        except OSError:
            return False, 0
        folder = os.path.dirname(path)
        shutil.rmtree(folder, ignore_errors=True)
        try:
            os.rmdir(os.path.dirname(folder))        # the two-character shard folder, if now empty
        except OSError:
            pass
        self._sizes.pop(digest, None)
        return True, freed

    # ---- repositories
    def repo_path(self, repo):
        if not REPO_RE.match(repo or ""):
            raise ValueError(f"invalid repository name {repo!r}")
        path = os.path.join(self.repo_root, repo)
        base = os.path.realpath(self.repo_root)
        if not os.path.realpath(path).startswith(base + os.sep):
            raise ValueError("repository path escapes the registry")
        return path

    def repositories(self):
        names = []
        for dirpath, dirnames, _ in os.walk(self.repo_root):
            if "_manifests" in dirnames:
                names.append(os.path.relpath(dirpath, self.repo_root))
            # Keep walking for nested repositories, but never into registry metadata.
            dirnames[:] = [d for d in dirnames if not d.startswith("_")]
        return sorted(n for n in names if n != ".")

    def tags(self, repo):
        tag_dir = os.path.join(self.repo_root, repo, "_manifests", "tags")
        try:
            names = sorted(os.listdir(tag_dir))
        except OSError:
            return
        for name in names:
            link = os.path.join(tag_dir, name, "current", "link")
            try:
                with open(link, "r") as fh:
                    digest = fh.read().strip()
                yield name, digest, os.stat(link).st_mtime
            except OSError:
                continue

    def cached_at(self, repo, digest):
        """When this repository first stored a manifest, or None.

        The registry writes a manifest's revision file once, when it first fetches it. The tag file is different:
        a pull-through registry rewrites it on every tag request, because it re-checks the tag upstream, so its
        modification time only says when the tag was last requested.
        """
        hexd = (digest or "").partition(":")[2]
        if not HEX64.match(hexd):
            return None
        try:
            return os.stat(os.path.join(self.repo_root, repo, "_manifests", "revisions", "sha256", hexd, "link")).st_mtime
        except OSError:
            return None

    def _link_digests(self, repo, *parts):
        try:
            names = os.listdir(os.path.join(self.repo_root, repo, *parts, "sha256"))
        except OSError:
            return []
        return ["sha256:" + n for n in names if HEX64.match(n)]

    def revision_digests(self, repo):
        return self._link_digests(repo, "_manifests", "revisions")

    def layer_digests(self, repo):
        return self._link_digests(repo, "_layers")

    def uploads_active(self, repo, window=900):
        """True if a blob download into this repository started recently."""
        base = os.path.join(self.repo_root, repo, "_uploads")
        now = time.time()
        try:
            for entry in os.scandir(base):
                for p in (entry.path, os.path.join(entry.path, "data")):
                    try:
                        if now - os.stat(p).st_mtime < window:
                            return True
                    except OSError:
                        pass
        except OSError:
            pass
        return False

    # ---- reference graph
    def closure(self, digest, memo, depth=0):
        """(manifest digests, blob digests) a manifest depends on, whether or not they are cached."""
        if digest in memo:
            return memo[digest]
        manifests, blobs = {digest}, set()
        manifest = self.read_json(digest)
        if manifest is not None and depth < 4:
            if "manifests" in manifest or manifest.get("mediaType") in INDEX_TYPES:
                for child in manifest.get("manifests") or []:
                    cd = child.get("digest") if isinstance(child, dict) else None
                    if cd:
                        cm, cb = self.closure(cd, memo, depth + 1)
                        manifests |= cm
                        blobs |= cb
            else:
                blobs.update(d for _, d, _ in image_entries(manifest))
        memo[digest] = (manifests, blobs)
        return memo[digest]

    def protected_digests(self, memo):
        """Every blob and manifest still reachable from any repository of this registry."""
        protected = set()
        for repo in self.repositories():
            protected.update(self.layer_digests(repo))
            for d in self.revision_digests(repo):
                m, b = self.closure(d, memo)
                protected |= m | b
        return protected

    def untagged_roots(self, repo, memo):
        """Manifests in a repository that no tag leads to and no other such manifest contains.

        These are images that were only ever pulled by digest (image@sha256:...). The platform manifests of
        a tagged index are not roots: the tag already covers them.
        """
        reachable = set()
        for _, d, _ in self.tags(repo):
            reachable |= self.closure(d, memo)[0]
        loose = [d for d in self.revision_digests(repo) if d not in reachable]
        inner = set()
        for d in loose:
            inner |= self.closure(d, memo)[0] - {d}
        return [d for d in loose if d not in inner]

    def prune_repo(self, repo):
        """Remove the registry bookkeeping of a repository that has nothing left in it."""
        try:
            rp = self.repo_path(repo)
        except ValueError:
            return
        if any(True for _ in self.tags(repo)) or self.revision_digests(repo):
            return
        for sub in ("_manifests", "_layers", "_uploads"):
            shutil.rmtree(os.path.join(rp, sub), ignore_errors=True)
        base = os.path.realpath(self.repo_root)
        cur = rp
        while os.path.realpath(cur) != base:        # also drop parent folders left empty
            try:
                os.rmdir(cur)
            except OSError:
                break
            cur = os.path.dirname(cur)


# --------------------------------------------------------------------------- analysis
def image_entries(manifest):
    """(kind, digest, entry) for the config and every layer of a single-image manifest."""
    out = []
    config = manifest.get("config")
    if isinstance(config, dict) and config.get("digest"):
        out.append(("config", config["digest"], config))
    for layer in manifest.get("layers") or []:
        if isinstance(layer, dict) and layer.get("digest"):
            out.append(("layer", layer["digest"], layer))
    for layer in manifest.get("fsLayers") or []:          # legacy schema 1
        if isinstance(layer, dict) and layer.get("blobSum"):
            out.append(("layer", layer["blobSum"], {}))
    return out


def is_foreign(entry):
    media = (entry.get("mediaType") or "").lower()
    return bool(entry.get("urls")) or "foreign" in media or "nondistributable" in media


def platform_label(entry):
    plat = entry.get("platform") or {}
    label = "/".join(p for p in (plat.get("os"), plat.get("architecture"), plat.get("variant")) if p)
    return label or "unknown"


class ScanContext:
    """What the scan needs besides the files: tracking history and whether a download is running."""

    def __init__(self, regid, tracker):
        self.regid, self.tracker = regid, tracker
        self.downloading = False

    def reason(self, digest, entry=None):
        """Why an item the manifest lists is not on disk."""
        if entry and is_foreign(entry):
            return {"code": "foreign"}
        info = self.tracker.blob_info(self.regid, digest) if self.tracker else None
        if info:
            fail, ok = info.get("fail"), info.get("ok")
            if fail and (ok is None or fail[1] >= ok):
                return {"code": "failed", "status": fail[0], "t": fail[1], "ip": fail[2]}
        if self.downloading:
            return {"code": "in_progress"}
        if info and info.get("ok") is not None:
            return {"code": "evicted", "t": info["ok"]}
        return {"code": "not_requested"}


def analyse_image(store, ctx, manifest_digest, manifest, label):
    """One platform's worth of data: cached size and, for anything missing, why."""
    entries = image_entries(manifest)
    present, missing = [], []
    for kind, digest, entry in entries:
        if store.size(digest) is not None:
            present.append(digest)
        else:
            size = entry.get("size")
            missing.append({"digest": digest, "kind": kind,
                            "size": size if isinstance(size, int) else None,
                            "reason": ctx.reason(digest, entry)})
    info = {
        "platform": label, "cached": True, "complete": not missing, "missing": missing,
        "size": sum(store.size(d) for d in present) + (store.size(manifest_digest) or 0),
        "layers": sum(1 for kind, _, _ in entries if kind == "layer"),
    }
    return info, present


def analyse_tag(store, ctx, digest):
    """Describe what is cached for the manifest a tag points at."""
    info = {"digest": digest, "kind": "missing", "platforms": [], "layers": 0, "built": None}
    blobs = set()
    manifest = store.read_json(digest)
    if manifest is None:
        return info, blobs
    blobs.add(digest)

    def built_from(cfg_digest):
        cfg = store.read_json(cfg_digest) if cfg_digest else None
        created = cfg.get("created") if cfg else None
        return created if isinstance(created, str) else None

    if manifest.get("mediaType") in INDEX_TYPES or "manifests" in manifest:
        info["kind"] = "index"
        for child in manifest.get("manifests") or []:
            if not isinstance(child, dict):
                continue
            child_digest = child.get("digest")
            label = platform_label(child)
            attestation = (child.get("annotations") or {}).get("vnd.docker.reference.type") \
                == "attestation-manifest" or label == "unknown/unknown"
            child_manifest = store.read_json(child_digest) if child_digest else None
            if child_manifest is None:
                if not attestation and child_digest:
                    size = child.get("size")
                    info["platforms"].append({
                        "platform": label, "cached": False, "complete": False, "size": 0, "layers": 0,
                        "missing": [{"digest": child_digest, "kind": "manifest",
                                     "size": size if isinstance(size, int) else None,
                                     "reason": ctx.reason(child_digest)}]})
                continue
            plat, present = analyse_image(store, ctx, child_digest, child_manifest, label)
            blobs.add(child_digest)
            blobs.update(present)
            if not attestation:
                info["platforms"].append(plat)
                if info["built"] is None:
                    info["built"] = built_from((child_manifest.get("config") or {}).get("digest"))
    else:
        info["kind"] = "image"
        cfg = manifest.get("config") or {}
        cfg_json = store.read_json(cfg.get("digest")) if cfg.get("digest") else None
        label = "unknown"
        if cfg_json:
            label = "/".join(p for p in (cfg_json.get("os"), cfg_json.get("architecture"),
                                         cfg_json.get("variant")) if p) or "unknown"
        plat, present = analyse_image(store, ctx, digest, manifest, label)
        blobs.update(present)
        info["platforms"].append(plat)
        info["layers"] = plat["layers"]
        info["built"] = built_from(cfg.get("digest"))
    return info, blobs


def _platform_of(store, manifest):
    """os/architecture of a single-image manifest, taken from its config blob."""
    cfg = manifest.get("config") or {}
    cfg_json = store.read_json(cfg.get("digest")) if cfg.get("digest") else None
    if not cfg_json:
        return "unknown"
    return "/".join(p for p in (cfg_json.get("os"), cfg_json.get("architecture"), cfg_json.get("variant")) if p) or "unknown"


def _build_steps(store, manifest, layer_count):
    """What built each layer (the `created_by` of the image history), in layer order, or None when it cannot be matched."""
    cfg = manifest.get("config") or {}
    cfg_json = store.read_json(cfg.get("digest")) if cfg.get("digest") else None
    history = cfg_json.get("history") if cfg_json else None
    if not isinstance(history, list):
        return None
    steps = [str((h or {}).get("created_by") or "") for h in history if isinstance(h, dict) and not h.get("empty_layer")]
    if len(steps) != layer_count:
        return None
    clean = []
    for step in steps:
        step = re.sub(r"^/bin/sh -c (#\(nop\)\s*)?", "", step).strip()
        clean.append(step[:300])
    return clean


def tag_layers(regid, repo, tag):
    """Every layer of the image a tag points at, one list per platform: what the manifest says and what is on disk."""
    store = _store_for(regid)
    if not isinstance(tag, str) or not TAG_RE.match(tag):
        raise ValueError("a valid tag is required")
    store.repo_path(repo)                       # rejects names that are invalid or escape the registry folder
    digest = next((d for t, d, _ in store.tags(repo) if t == tag), None)
    if digest is None:
        raise NotFound("That image is no longer in the cache.")
    manifest = store.read_json(digest)
    if manifest is None:
        raise NotFound("The manifest of that image is not on disk.")
    ctx = ScanContext(regid, TRACKER)
    ctx.downloading = store.uploads_active(repo)

    def describe(label, manifest_digest, image):
        entries = image_entries(image)
        layer_count = sum(1 for kind, _, _ in entries if kind == "layer")
        steps = _build_steps(store, image, layer_count)
        items, n = [], 0
        for kind, d, entry in entries:
            disk = store.size(d)
            declared = entry.get("size") if isinstance(entry.get("size"), int) else None
            item = {"kind": kind, "digest": d, "disk": disk, "size": disk if disk is not None else declared,
                    "media": entry.get("mediaType") or None, "foreign": is_foreign(entry)}
            if kind == "layer":
                item["step"] = steps[n] if steps else None
                n += 1
            if disk is None:
                item["reason"] = ctx.reason(d, entry)
            items.append(item)
        return {"platform": label, "manifest": manifest_digest, "manifest_cached": True, "items": items,
                "layer_count": layer_count,
                "size": sum(i["size"] or 0 for i in items), "cached_size": sum(i["disk"] or 0 for i in items)}

    platforms = []
    if manifest.get("mediaType") in INDEX_TYPES or "manifests" in manifest:
        for child in manifest.get("manifests") or []:
            if not isinstance(child, dict) or not child.get("digest"):
                continue
            label = platform_label(child)
            if (child.get("annotations") or {}).get("vnd.docker.reference.type") == "attestation-manifest" \
                    or label == "unknown/unknown":
                continue
            image = store.read_json(child["digest"])
            if image is None:
                platforms.append({"platform": label, "manifest": child["digest"], "manifest_cached": False,
                                  "items": [], "layer_count": 0, "size": 0, "cached_size": 0,
                                  "reason": ctx.reason(child["digest"])})
            else:
                platforms.append(describe(label, child["digest"], image))
    else:
        platforms.append(describe(_platform_of(store, manifest), digest, manifest))
    return {"registry": regid, "repo": repo, "tag": tag, "digest": digest, "platforms": platforms}


def scan_registry(reg, tracker, names):
    root = os.path.join(DATA_DIR, reg["id"], "docker", "registry", "v2")
    store = Store(root)
    ctx = ScanContext(reg["id"], tracker)
    out = dict(reg)
    out.update({"repos": [], "repo_count": 0, "tag_count": 0,
                "disk_bytes": 0, "blob_count": 0, "initialised": os.path.isdir(root)})
    if not out["initialised"]:
        return out

    for name in store.repositories():
        ctx.downloading = store.uploads_active(name)
        repo_blobs, tags, newest = set(), [], 0.0
        for tag, digest, touched in store.tags(name):
            cached_at = store.cached_at(name, digest) or touched
            info, blobs = analyse_tag(store, ctx, digest)
            repo_blobs |= blobs
            info.update({"name": tag, "updated": cached_at,
                         "size": sum(store.size(b) or 0 for b in blobs)})
            if tracker:
                info["activity"] = tracker.activity(reg["id"], name, tag, digest, cached_at, names)
            tags.append(info)
            newest = max(newest, cached_at)
        if not tags:
            continue
        tags.sort(key=lambda t: t["updated"], reverse=True)
        out["repos"].append({"name": name, "tags": tags, "updated": newest,
                             "size": sum(store.size(b) or 0 for b in repo_blobs)})
    out["repo_count"] = len(out["repos"])
    out["tag_count"] = sum(len(r["tags"]) for r in out["repos"])
    out["disk_bytes"], out["blob_count"] = store.total_blob_bytes()
    return out


def scan_all():
    started = time.time()
    names = load_client_names()
    regs = [scan_registry(r, TRACKER, names) for r in parse_registries()]
    disk = None
    try:
        usage = shutil.disk_usage(DATA_DIR)
        disk = {"total": usage.total, "used": usage.used, "free": usage.free}
    except OSError:
        pass
    apt_scan, apt_unlisted, apt_present = scan_apt(parse_apt_mirrors())
    if APT_STATS:
        APT_STATS.prune(apt_present)
    return {"registries": regs, "disk": disk, "scanned_at": time.time(),
            "apt_scan": apt_scan, "apt_unlisted_bytes": apt_unlisted,
            "scan_seconds": round(time.time() - started, 2)}


# --------------------------------------------------------------------------- apt cache
# nginx caches the apt mirrors itself (see APT_REPOSITORIES). Each cached file starts with a small header that
# holds the request it answers ("KEY: <mirror><path>"); the file's name is the md5 of that key. So the cache can
# be listed without any database: read the key of every file once and remember it.
APT_DIR = os.environ.get("APT_DIR", os.path.join(DATA_DIR, ".apt-cache"))
APT_LOG = os.environ.get("APT_LOG", os.path.join(STATE_DIR, "apt-access.log"))
APT_FILE_RE = re.compile(r"^[0-9a-f]{32}$")
APT_PKG_RE = re.compile(r"^([^_]+)_([^_]+)_([^_.]+)\.(?:deb|udeb|ddeb)$")
APT_MAX_PACKAGES = 2000          # per mirror; the newest are listed and the rest are only counted
_apt_keys = {}                   # file name -> (mirror, path). A name never changes meaning, so this is read once.


def apt_limit_bytes():
    try:
        return parse_size(os.environ.get("APT_MAX_SIZE", ""))
    except ValueError:
        return 0


def apt_cache_files():
    """(file name, full path) for every file in nginx's apt cache (two levels of folders: levels=1:2)."""
    try:
        firsts = os.listdir(APT_DIR)
    except OSError:
        return
    for a in firsts:
        try:
            seconds = os.listdir(os.path.join(APT_DIR, a))
        except OSError:
            continue
        for b in seconds:
            folder = os.path.join(APT_DIR, a, b)
            try:
                names = os.listdir(folder)
            except OSError:
                continue
            for name in names:
                if APT_FILE_RE.match(name):
                    yield name, os.path.join(folder, name)


def apt_key(name, path):
    """(mirror hostname, path) a cache file answers, or None if it cannot be read (yet)."""
    known = _apt_keys.get(name)
    if known:
        return known
    try:
        with open(path, "rb") as fh:
            head = fh.read(2048)
    except OSError:
        return None
    start = head.find(b"\nKEY: ")
    end = head.find(b"\n", start + 6) if start >= 0 else -1
    if end < 0:
        return None
    host, _, rest = head[start + 6:end].decode("utf-8", "replace").partition("/")
    key = (host.lower(), "/" + rest.split("?", 1)[0])
    if len(_apt_keys) > 500000:
        _apt_keys.clear()
    _apt_keys[name] = key
    return key


def scan_apt(mirrors):
    """Per mirror id: sizes, counts and the list of cached packages. Also the bytes of unlisted mirrors."""
    by_host = {m["host"]: m["id"] for m in mirrors}
    out = {m["id"]: {"files": 0, "disk_bytes": 0, "pkg_count": 0, "pkg_bytes": 0,
                     "other_files": 0, "other_bytes": 0, "packages": []} for m in mirrors}
    unlisted = 0
    present = set()
    for name, path in apt_cache_files():
        try:
            size = os.stat(path)
        except OSError:
            continue
        key = apt_key(name, path)
        mid = by_host.get(key[0]) if key else None
        if mid is None:
            unlisted += size.st_size
            continue
        rec = out[mid]
        rec["files"] += 1
        rec["disk_bytes"] += size.st_size
        pkg = APT_PKG_RE.match(unquote(posixpath.basename(key[1])))
        if pkg:
            present.add(name)
            rec["pkg_count"] += 1
            rec["pkg_bytes"] += size.st_size
            rec["packages"].append({"file": name, "name": pkg.group(1), "version": pkg.group(2),
                                    "arch": pkg.group(3), "size": size.st_size, "cached": size.st_ctime})
        else:
            rec["other_files"] += 1
            rec["other_bytes"] += size.st_size
    for rec in out.values():
        rec["packages"].sort(key=lambda p: p["cached"], reverse=True)
        rec["truncated"] = rec["pkg_count"] > APT_MAX_PACKAGES
        del rec["packages"][APT_MAX_PACKAGES:]
    return out, unlisted, present


def apt_delete_all():
    """Remove every file in the apt cache, including files of mirrors that are no longer listed."""
    files = freed = 0
    for name, path in list(apt_cache_files()):
        try:
            size = os.stat(path).st_size
            os.remove(path)
        except FileNotFoundError:
            continue
        files += 1
        freed += size
    _apt_keys.clear()
    if APT_STATS:
        APT_STATS.forget_all()
    return {"files": files, "freed_bytes": freed}


def apt_delete(host, only=None):
    """Remove one cached file (`only`, a file name) or everything cached for a mirror."""
    items = [(only, os.path.join(APT_DIR, only[-1], only[-3:-1], only))] if only else list(apt_cache_files())
    files = freed = 0
    for name, path in items:
        key = apt_key(name, path)
        if not key or key[0] != host:
            continue
        try:
            size = os.stat(path).st_size
            os.remove(path)
        except FileNotFoundError:
            continue
        files += 1
        freed += size
        _apt_keys.pop(name, None)
        if APT_STATS:
            APT_STATS.forget(name)
    if only and not files:
        raise NotFound("That file is no longer in the apt cache.")
    return {"files": files, "freed_bytes": freed}


class AptStats:
    """Hits and misses per mirror per day, from the apt request log. Same shape as the registry statistics:
    [requests from the cache, requests from the mirror, bytes from the cache, bytes from the mirror, failures]."""

    HIT = ("HIT", "STALE", "UPDATING", "REVALIDATED")
    KEEP_DAYS = 90
    MAX_FAILURES = 300          # per mirror: the most recent failed requests, for the details dialog

    def failures(self, ident):
        """[time, client, status, path, cache status, method] for one mirror, or for all with `*`."""
        with self.lock:
            fails = self.state["failures"]
            ids = list(fails) if ident == "*" else [ident]
            return [dict(zip(("t", "ip", "status", "uri", "cache", "method"), row), source=i)
                    for i in ids for row in fails.get(i, [])]

    def clear_failures(self, ident):
        """Forget the failed requests of one mirror (or all with `*`): the details list and the failure counts."""
        with self.lock:
            ids = set(self.state["failures"]) | set(self.state["totals"]) | set(self.state["days"]) if ident == "*" else {ident}
            cleared = sum(self.state["totals"].get(i, [0] * 5)[4] for i in ids)
            for i in ids:
                self.state["failures"].pop(i, None)
                if i in self.state["totals"]:
                    self.state["totals"][i][4] = 0
                for counts in self.state["days"].get(i, {}).values():
                    counts[4] = 0
            self.dirty = True
        self.save(force=True)
        return cleared

    def __init__(self, state_dir, log_path, host_to_id):
        self.log_path, self.host_to_id = log_path, host_to_id
        self.path = os.path.join(state_dir, "apt-stats.json")
        self.lock = threading.Lock()
        self.dirty, self.last_save = False, 0.0
        self.state = {"v": 1, "since": time.time(), "offset": 0, "inode": 0, "days": {}, "totals": {},
                      "files": {}, "uas": {}, "seen": {}, "failures": {}}
        try:
            with open(self.path, "r", encoding="utf-8") as fh:
                loaded = json.load(fh)
            if isinstance(loaded, dict) and loaded.get("v") == 1:
                self.state.update(loaded)
        except (OSError, ValueError):
            pass
        self.state.setdefault("files", {})
        self.state.setdefault("uas", {})
        self.state.setdefault("seen", {})
        self.state.setdefault("failures", {})

    @property
    def enabled(self):
        return os.path.exists(self.log_path)

    def poll(self):
        try:
            st = os.stat(self.log_path)
        except OSError:
            return
        with self.lock:
            s = self.state
            if st.st_ino != s["inode"] or st.st_size < s["offset"]:
                s["offset"], s["inode"] = 0, st.st_ino
            while s["offset"] < st.st_size:
                with open(self.log_path, "rb") as fh:
                    fh.seek(s["offset"])
                    data = fh.read(min(st.st_size - s["offset"], 8 * 1024 * 1024))
                end = data.rfind(b"\n")
                if end < 0:
                    break
                for line in data[:end + 1].splitlines():
                    try:
                        self._ingest(json.loads(line))
                    except (ValueError, KeyError, TypeError):
                        continue
                s["offset"] += end + 1
                self.dirty = True
            if st.st_size > LOG_MAX_BYTES and s["offset"] >= st.st_size:
                try:
                    if os.stat(self.log_path).st_size == st.st_size:
                        os.truncate(self.log_path, 0)
                        s["offset"] = 0
                except OSError:
                    pass

    def seen(self):
        with self.lock:
            return dict(self.state["seen"])

    def client_software(self):
        with self.lock:
            return dict(self.state["uas"])

    def _ingest(self, o):
        mid = self.host_to_id.get(o.get("h"))
        if not mid:
            return
        ip = str(o.get("ip") or "")
        if ip:
            note_seen(self.state, ip, float(o.get("t") or 0))
        if o.get("m") == "HEAD":
            return
        status, nbytes, t = int(o.get("s") or 0), int(o.get("b") or 0), float(o["t"])
        self._who(o, mid, status, t)
        if status >= 500:
            delta = (0, 0, 0, 0, 1)
            rows = self.state["failures"].setdefault(mid, [])
            rows.append([round(t, 1), ip, status, str(o.get("u") or "")[:300], str(o.get("c") or ""), str(o.get("m") or "")])
            if len(rows) > self.MAX_FAILURES:
                del rows[:len(rows) - self.MAX_FAILURES]
        elif status in (200, 206, 304):
            delta = (1, 0, nbytes, 0, 0) if o.get("c") in self.HIT else (0, 1, 0, nbytes, 0)
        else:
            return                      # 404s are normal for apt (optional index files); they are not failures
        day = time.strftime("%Y-%m-%d", time.gmtime(t))
        total = self.state["totals"].setdefault(mid, [0] * 5)
        today = self.state["days"].setdefault(mid, {}).setdefault(day, [0] * 5)
        for i, v in enumerate(delta):
            total[i] += v
            today[i] += v
        days = self.state["days"][mid]
        if len(days) > self.KEEP_DAYS + 5:
            for old in sorted(days)[:-self.KEEP_DAYS]:
                del days[old]

    UA_APT = re.compile(r"APT-HTTP/[\d.]+ \(([^)]+)\)")

    def _who(self, o, mid, status, t):
        """Remember which client filled the cache with a package and which clients used it afterwards.
        A package is keyed by the name of its cache file, which is the md5 of what nginx keys it by."""
        uri = str(o.get("u") or "")
        base = unquote(posixpath.basename(uri.split("?", 1)[0]))
        if status not in (200, 206, 304) or not APT_PKG_RE.match(base):
            return
        ip = str(o.get("ip") or "")
        if not ip:
            return
        ua = str(o.get("ua") or "")
        apt = self.UA_APT.search(ua)
        self.state["uas"][ip] = ("apt " + apt.group(1)) if apt else (ua.split(" ")[0][:40] or "")
        name = hashlib.md5((str(o.get("h")) + uri).encode("utf-8", "replace")).hexdigest()
        rec = self.state["files"].setdefault(name, {"f": None, "l": {}})
        status_text = o.get("c")
        if status_text in ("MISS", "EXPIRED", "BYPASS"):
            rec["f"], rec["l"] = [t, ip], {}              # the mirror was asked: a new copy, and this client caused it
        elif status_text in self.HIT:
            use = rec["l"].setdefault(ip, [0, t, t])       # [requests, first, last]
            use[0] += 1
            use[2] = max(use[2], t)

    def activity(self, name, names):
        """Who filled the cache with this package, and who used it afterwards."""
        with self.lock:
            rec = self.state["files"].get(name)
            uas = dict(self.state["uas"])
            if not rec:
                return {"initial": None, "later": [], "later_total": 0}
            first, uses = rec["f"], {ip: list(v) for ip, v in rec["l"].items()}

        def who(ip):
            return {"ip": ip, "name": names.get(ip), "ua": uas.get(ip) or None}

        later = [dict(who(ip), n=v[0], first=v[1], last=v[2]) for ip, v in uses.items()]
        later.sort(key=lambda h: h["last"], reverse=True)
        return {"initial": dict(who(first[1]), t=first[0]) if first else None,
                "later": later, "later_total": sum(h["n"] for h in later)}

    def summary(self, name, names):
        """The short form shown in the package list."""
        with self.lock:
            rec = self.state["files"].get(name)
            if not rec:
                return None
            first, uses = rec["f"], rec["l"]
            total, hosts = sum(v[0] for v in uses.values()), len(uses)
        initial = None
        if first:
            initial = {"ip": first[1], "name": names.get(first[1]), "t": first[0]}
        return {"initial": initial, "later_total": total, "later_hosts": hosts}

    def forget(self, name):
        with self.lock:
            if self.state["files"].pop(name, None) is not None:
                self.dirty = True

    def forget_all(self):
        with self.lock:
            self.state["files"] = {}
            self.dirty = True

    def prune(self, present):
        """Drop records of packages that left the cache (expired or evicted), keeping very recent ones that nginx
        may still be writing."""
        cutoff = time.time() - 3600
        with self.lock:
            files = self.state["files"]
            for name in [n for n in files if n not in present]:
                rec = files[name]
                last = max([rec["f"][0] if rec["f"] else 0] + [v[2] for v in rec["l"].values()])
                if last < cutoff:
                    del files[name]
                    self.dirty = True

    def snapshot(self):
        with self.lock:
            return {"days": {m: {d: list(v) for d, v in days.items()} for m, days in self.state["days"].items()},
                    "totals": {m: list(v) for m, v in self.state["totals"].items()},
                    "since": self.state.get("since")}

    def save(self, force=False):
        with self.lock:
            if not self.dirty or (not force and time.time() - self.last_save < 10):
                return
            payload = json.dumps(self.state, separators=(",", ":"))
            self.dirty = False
            self.last_save = time.time()
        try:
            tmp = self.path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                fh.write(payload)
            os.replace(tmp, self.path)
        except OSError:
            with self.lock:
                self.dirty = True


APT_STATS = None


# --------------------------------------------------------------------------- deleting
_delete_lock = threading.Lock()


def _store_for(regid):
    if regid not in {r["id"] for r in parse_registries()}:
        raise NotFound(f"unknown registry {regid!r}")
    return Store(os.path.join(DATA_DIR, regid, "docker", "registry", "v2"))


def _sweep(store, candidates, memo):
    """Delete the candidate blobs that nothing in the registry references any more."""
    protected = store.protected_digests(memo)
    removed = freed = 0
    gone = set()
    for d in candidates - protected:
        existed, size = store.remove_blob(d)
        if existed:
            removed += 1
            freed += size
        gone.add(d)
    return removed, freed, gone


def _drop_links(rp, manifests, blobs):
    """Remove a repository's revision and layer links for these digests."""
    for d in manifests:
        shutil.rmtree(os.path.join(rp, "_manifests", "revisions", "sha256", d[7:]), ignore_errors=True)
    for d in blobs:
        shutil.rmtree(os.path.join(rp, "_layers", "sha256", d[7:]), ignore_errors=True)


def delete_image(store, repo, tags=None, memo=None):
    """Remove tags (or, with tags=None, the whole repository) and free every blob nothing else uses."""
    rp = store.repo_path(repo)
    current = {n: d for n, d, _ in store.tags(repo)}
    if not os.path.isdir(rp):
        raise NotFound(f"repository {repo!r} is not in the cache")
    if tags is not None:
        absent = [t for t in tags if t not in current]
        if absent:
            raise NotFound(f"tag {absent[0]!r} is not in the cache")
    targets = list(current) if tags is None else list(tags)
    memo = {} if memo is None else memo
    cand_m, cand_b = set(), set()
    for t in targets:
        m, b = store.closure(current[t], memo)
        cand_m |= m
        cand_b |= b

    if tags is None:
        revisions = store.revision_digests(repo)
        for d in revisions:
            m, b = store.closure(d, memo)
            cand_m |= m
            cand_b |= b
        cand_m |= set(revisions)
        cand_b |= set(store.layer_digests(repo))
        for sub in ("_manifests", "_layers", "_uploads"):
            shutil.rmtree(os.path.join(rp, sub), ignore_errors=True)
    else:
        # Work out what stays BEFORE removing the tags: afterwards the deleted image would itself look untagged.
        keep_m, keep_b = set(), set()
        remaining = [d for name, d in current.items() if name not in targets]
        remaining += store.untagged_roots(repo, memo)
        for d in remaining:
            m, b = store.closure(d, memo)
            keep_m |= m
            keep_b |= b
        for t in targets:
            shutil.rmtree(os.path.join(rp, "_manifests", "tags", t), ignore_errors=True)
        _drop_links(rp, cand_m - keep_m, cand_b - keep_b)

    removed, freed, gone = _sweep(store, cand_m | cand_b, memo)
    store.prune_repo(repo)
    return {"tags": len(targets), "blobs": removed, "freed_bytes": freed, "digests": gone,
            "tag_names": targets}


def delete_untagged(store, repo, digest, memo=None):
    """Remove an image that was only ever pulled by digest, and free every blob nothing else uses."""
    rp = store.repo_path(repo)
    memo = {} if memo is None else memo
    roots = store.untagged_roots(repo, memo)
    if digest not in roots:
        raise NotFound(f"{digest} is not an untagged image in {repo!r}")
    m, b = store.closure(digest, memo)
    cand_m, cand_b = set(m), set(b)
    keep_m, keep_b = set(), set()
    for d in [t for _, t, _ in store.tags(repo)] + [r for r in roots if r != digest]:
        km, kb = store.closure(d, memo)
        keep_m |= km
        keep_b |= kb
    _drop_links(rp, cand_m - keep_m, cand_b - keep_b)
    removed, freed, gone = _sweep(store, cand_m | cand_b, memo)
    store.prune_repo(repo)
    return {"tags": 0, "blobs": removed, "freed_bytes": freed, "digests": gone, "tag_names": []}


def wipe_registry(regid):
    store = _store_for(regid)
    repos = store.repositories()
    tags = sum(1 for r in repos for _ in store.tags(r))
    freed = store.total_blob_bytes()[0]
    for sub in ("repositories", "blobs"):
        shutil.rmtree(os.path.join(store.root, sub), ignore_errors=True)
    try:
        os.remove(os.path.join(DATA_DIR, regid, "scheduler-state.json"))
    except OSError:
        pass
    return {"images": len(repos), "tags": tags, "freed_bytes": freed}


def run_delete(req):
    """Validate a delete request and carry it out. Returns a result dict."""
    scope = req.get("scope")
    if scope not in ("tag", "repo", "registry", "all", "apt_file", "apt_mirror", "apt_all"):
        raise ValueError("scope must be one of: tag, repo, registry, all, apt_file, apt_mirror, apt_all")
    with _delete_lock:
        if scope == "apt_all":
            return apt_delete_all()
        if scope in ("apt_file", "apt_mirror"):
            mirror = next((m for m in parse_apt_mirrors() if m["id"] == req.get("mirror")), None)
            if mirror is None:
                raise NotFound("That apt mirror is not configured.")
            name = req.get("file")
            if scope == "apt_file":
                if not isinstance(name, str) or not APT_FILE_RE.match(name):
                    raise ValueError("a valid file is required")
                return apt_delete(mirror["host"], name)
            return apt_delete(mirror["host"])
        if scope == "all":
            total = {"images": 0, "tags": 0, "freed_bytes": 0}
            for reg in parse_registries():
                r = wipe_registry(reg["id"])
                for k in total:
                    total[k] += r[k]
            if TRACKER:
                TRACKER.forget()
            return total
        regid = req.get("registry")
        if not isinstance(regid, str):
            raise ValueError("registry is required")
        if scope == "registry":
            result = wipe_registry(regid)
            if TRACKER:
                TRACKER.forget(regid)
            return result
        if scope in ("repo", "tag"):
            store = _store_for(regid)
            repo, tag = req.get("repo"), req.get("tag")
            if not isinstance(repo, str):
                raise ValueError("repo is required")
            if scope == "tag":
                if not isinstance(tag, str) or not TAG_RE.match(tag):
                    raise ValueError("a valid tag is required")
            res = delete_image(store, repo, [tag] if scope == "tag" else None)
            if TRACKER:
                TRACKER.forget(regid, repo, None if scope == "repo" else res["tag_names"],
                               res["digests"], res["digests"])
            return {"images": 1 if scope == "repo" else 0, "tags": res["tags"],
                    "blobs": res["blobs"], "freed_bytes": res["freed_bytes"]}


# --------------------------------------------------------------------------- size limit
SIZE_RE = re.compile(r"^\s*([0-9]*\.?[0-9]+)\s*(?:([kmgtp])(i?))?b?\s*$", re.I)
EVICT_TO = 0.9            # once over the limit, remove images until the cache is down to 90% of it
PROTECT_SECONDS = 300     # never remove anything pulled in the last five minutes
CHECK_SECONDS = max(1, int(os.environ.get("CACHE_CHECK_SECONDS", "60")))


def parse_size(text):
    """'50GB' -> 50 * 10**9, '20GiB' -> 20 * 2**30, '' or '0' -> 0 (no limit)."""
    text = (text or "").strip()
    if not text:
        return 0
    match = SIZE_RE.match(text)
    if not match:
        raise ValueError(f"{text!r} is not a size; use something like 50GB, 500MB or 1.5TB")
    number, unit, binary = float(match.group(1)), (match.group(2) or "").lower(), bool(match.group(3))
    power = " kmgtp".index(unit) if unit else 0
    return int(number * (1024 if binary else 1000) ** power)


def _limit_from_env():
    try:
        return parse_size(os.environ.get("CACHE_MAX_SIZE", ""))
    except ValueError as exc:
        print(f"CACHE_MAX_SIZE ignored: {exc}", flush=True)
        return 0


MAX_BYTES = _limit_from_env()
_last_cleanup = None      # what the most recent clean-up did, for the UI


def _stores():
    return [(r["id"], Store(os.path.join(DATA_DIR, r["id"], "docker", "registry", "v2")))
            for r in parse_registries()]


def cache_bytes():
    return sum(store.total_blob_bytes()[0] for _, store in _stores())


def eviction_units(memo):
    """Everything that can be removed on its own, each with the time it was last pulled."""
    units = []
    for regid, store in _stores():
        for repo in store.repositories():
            times = TRACKER.tag_times_for(regid, repo) if TRACKER else {}
            # Tags that point at the same image are one unit: removing one frees nothing while another holds the
            # layers, and the image is in use if any of its tags is.
            images = {}
            for tag, digest, touched in store.tags(repo):
                last = TRACKER.last_pull(regid, repo, tag, digest, touched, times) if TRACKER else touched
                group = images.setdefault(digest, {"tags": [], "last": 0.0})
                group["tags"].append(tag)
                group["last"] = max(group["last"], last)
            for group in images.values():
                units.append({"registry": regid, "repo": repo, "kind": "tag", "refs": sorted(group["tags"]),
                              "last": group["last"]})
            for digest in store.untagged_roots(repo, memo):
                link = os.path.join(store.repo_root, repo, "_manifests", "revisions", "sha256", digest[7:], "link")
                try:
                    cached_at = os.stat(link).st_mtime
                except OSError:
                    cached_at = 0.0
                last = max(cached_at, TRACKER.last_digest_pull(regid, repo, digest) if TRACKER else 0.0)
                units.append({"registry": regid, "repo": repo, "kind": "revision", "refs": [digest], "last": last})
    return units


def evict_unit(unit, memo):
    with _delete_lock:
        store = _store_for(unit["registry"])
        if unit["kind"] == "tag":
            res = delete_image(store, unit["repo"], unit["refs"], memo=memo)
        else:
            res = delete_untagged(store, unit["repo"], unit["refs"][0], memo=memo)
        if TRACKER:
            TRACKER.forget(unit["registry"], unit["repo"], res["tag_names"], res["digests"], res["digests"], save=False)
    return res


def enforce_size_limit(now=None):
    """If the cache is over its limit, remove the least recently pulled images until it is under 90% of it."""
    global _last_cleanup
    if not MAX_BYTES:
        return None
    now = time.time() if now is None else now
    total = cache_bytes()
    if total <= MAX_BYTES:
        return None
    target = int(MAX_BYTES * EVICT_TO)
    print(f"[cache limit] {fmt_bytes(total)} is over the {fmt_bytes(MAX_BYTES)} limit; "
          f"removing the least recently pulled images down to {fmt_bytes(target)}", flush=True)
    memo = {}
    units = sorted(eviction_units(memo), key=lambda u: u["last"])
    removed = freed = 0
    blocked = None
    for unit in units:
        if total <= target:
            break
        if now - unit["last"] < PROTECT_SECONDS:      # oldest first, so everything after this is newer still
            blocked = "recent"
            break
        try:
            res = evict_unit(unit, memo)
        except (NotFound, ValueError, OSError) as exc:
            print(f"[cache limit] could not remove {unit['repo']}: {exc}", flush=True)
            continue
        total -= res["freed_bytes"]
        freed += res["freed_bytes"]
        removed += 1
        label = f"{unit['repo']}:{','.join(unit['refs'])}" if unit["kind"] == "tag" else f"{unit['repo']}@{unit['refs'][0][:19]}"
        age = "never pulled since it was cached" if unit["last"] <= 0 else f"last pulled {time.strftime('%Y-%m-%d %H:%M', time.localtime(unit['last']))}"
        print(f"[cache limit] removed {label} ({age}), freed {fmt_bytes(res['freed_bytes'])}", flush=True)
    if TRACKER:
        TRACKER.save(force=True)
    if total > target and blocked is None:
        blocked = "nothing_left"
    if blocked:
        why = ("everything left was pulled in the last five minutes" if blocked == "recent"
               else "there is nothing more that can be removed")
        print(f"[cache limit] still {fmt_bytes(total)}: {why}", flush=True)
    _last_cleanup = {"at": time.time(), "images": removed, "freed_bytes": freed, "blocked": blocked}
    start_scan(force=True)
    return _last_cleanup


def fmt_bytes(n):
    for unit in ("B", "kB", "MB", "GB", "TB"):
        if n < 1000 or unit == "TB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1000


def janitor_loop():
    time.sleep(min(5, CHECK_SECONDS))
    while True:
        try:
            enforce_size_limit()
        except Exception as exc:  # never let the clean-up take the UI down
            print(f"[cache limit] {type(exc).__name__}: {exc}", flush=True)
        time.sleep(CHECK_SECONDS)


# --------------------------------------------------------------------------- client setup script
_HERE = os.path.dirname(os.path.abspath(__file__))
CLIENT_SETUP_FILE = next((p for p in (os.environ.get("CLIENT_SETUP_FILE", ""),
                                      os.path.join(_HERE, "client-setup.sh"),
                                      os.path.join(_HERE, "..", "client", "setup.sh")) if p and os.path.isfile(p)), "")
# A Host header ends up inside a shell script, so only plain host names, IPv4 and [IPv6] with an optional port pass.
HOST_HEADER_RE = re.compile(r"^(?:[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?|\[[0-9A-Fa-f:]+\])(?::[0-9]{1,5})?$")
HOSTNAME_RE = re.compile(r"^[a-z0-9][a-z0-9.-]*$")


def ca_fingerprint():
    """SHA-256 fingerprint of the published root certificate, formatted like openssl does, or None."""
    try:
        with open(os.path.join(PUBLIC_CERT_DIR, "ca.crt"), "r", encoding="ascii", errors="ignore") as fh:
            match = re.search(r"-----BEGIN CERTIFICATE-----.+?-----END CERTIFICATE-----", fh.read(), re.S)
        if not match:
            return None
        digest = hashlib.sha256(ssl.PEM_cert_to_DER_cert(match.group(0))).digest()
        return ":".join(f"{b:02X}" for b in digest)
    except (OSError, ValueError):
        return None


def render_client_setup(host_header, proto):
    """The client setup script with this cache's address, download URL and registry names filled in."""
    if not CLIENT_SETUP_FILE:
        raise NotFound("the client setup script is not part of this build")
    if not HOST_HEADER_RE.match(host_header or ""):
        raise ValueError("the Host header is not a plain host name or address")
    if proto not in ("http", "https"):
        proto = "http"
    address = re.sub(r":[0-9]{1,5}$", "", host_header).strip("[]")
    hosts = [r["upstream"] for r in parse_registries() if r["upstream"] and HOSTNAME_RE.match(r["upstream"])]
    with open(CLIENT_SETUP_FILE, "r", encoding="utf-8") as fh:
        script = fh.read()
    return (script.replace("@@HOSTS@@", " ".join(hosts))
                  .replace("@@ADDR@@", address)
                  .replace("@@BASE_URL@@", f"{proto}://{host_header}"))


# --------------------------------------------------------------------------- scan state
_lock = threading.Lock()
_state = {"data": None, "at": 0.0, "thread": None, "error": None}


def _run_scan():
    try:
        data = scan_all()
        with _lock:
            _state.update(data=data, at=time.time(), error=None)
    except Exception as exc:  # keep serving the previous scan
        with _lock:
            _state["error"] = f"{type(exc).__name__}: {exc}"


def start_scan(force=False):
    """Start a background scan if the last one is stale; returns the running thread, if any."""
    with _lock:
        thread = _state["thread"]
        if thread and thread.is_alive():
            return thread
        if not force and _state["data"] is not None and time.time() - _state["at"] < SCAN_TTL:
            return None
        thread = threading.Thread(target=_run_scan, daemon=True)
        _state["thread"] = thread
        thread.start()
        return thread


def rescan_now():
    """A scan that is certain to start after the caller's changes."""
    running = start_scan()
    if running:
        running.join(timeout=300)
    thread = start_scan(force=True)
    if thread:
        thread.join(timeout=300)


def snapshot(wait_for=None):
    if wait_for is not None:
        wait_for.join(timeout=300)
    with _lock:
        thread = _state["thread"]
        data = dict(_state["data"]) if _state["data"] else None
        error = _state["error"]
        scanning = bool(thread and thread.is_alive())
    base = data if data is not None else {"registries": [], "disk": None, "scanned_at": None}
    scan = base.pop("apt_scan", None) or {}
    unlisted = base.pop("apt_unlisted_bytes", 0)
    mirrors = []
    client_names = load_client_names()
    for m in parse_apt_mirrors():
        info = dict(m, files=0, disk_bytes=0, pkg_count=0, pkg_bytes=0, other_files=0, other_bytes=0,
                    packages=[], truncated=False)
        info.update(scan.get(m["id"], {}))
        if APT_STATS:
            info["packages"] = [dict(p, activity=APT_STATS.summary(p["file"], client_names)) for p in info["packages"]]
        mirrors.append(info)
    base.update(
        scanning=scanning, error=error, ttl=CACHE_TTL, clients=load_client_names(), version=APP_VERSION,
        version_url=APP_VERSION_URL,
        ca_available=os.path.isfile(os.path.join(PUBLIC_CERT_DIR, "ca.crt")),
        ca_fingerprint=ca_fingerprint(),
        apt={"mirrors": mirrors, "port": apt_http_port(), "limit_bytes": apt_limit_bytes(),
             "unlisted_bytes": unlisted, "scanned": bool(scan) or not mirrors,
             "tracking": {"enabled": bool(APT_STATS and APT_STATS.enabled),
                          "since": APT_STATS.state.get("since") if APT_STATS else None},
             "stats": APT_STATS.snapshot() if APT_STATS else None},
        devices=device_list(),
        capabilities={"delete": ALLOW_DELETE, "rename": ALLOW_DELETE, "token": bool(ADMIN_TOKEN)},
        tracking={"enabled": bool(TRACKER and TRACKER.enabled), "since": TRACKER.since if TRACKER else None},
        limit={"bytes": MAX_BYTES, "evict_to": int(MAX_BYTES * EVICT_TO), "last_cleanup": _last_cleanup},
        stats=TRACKER.stats_snapshot() if TRACKER else None,
    )
    return base


# --------------------------------------------------------------------------- http
class Handler(BaseHTTPRequestHandler):
    server_version = "homelab-cache-ui"

    def log_message(self, fmt, *args):  # keep container logs quiet
        pass

    def _send(self, status, body, ctype, extra=None):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store" if ctype.startswith("application/json") else "no-cache")
        self.send_header("X-Content-Type-Options", "nosniff")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _json(self, payload, status=200):
        self._send(status, json.dumps(payload).encode(), "application/json; charset=utf-8")

    def _file(self, path, ctype=None, extra=None):
        try:
            with open(path, "rb") as fh:
                body = fh.read()
        except OSError:
            return self._json({"error": "not found"}, 404)
        ctype = ctype or mimetypes.guess_type(path)[0] or "application/octet-stream"
        if ctype.startswith("text/") or ctype in ("application/javascript", "image/svg+xml"):
            ctype += "; charset=utf-8"
        self._send(200, body, ctype, extra)

    def do_GET(self):
        route = urlparse(self.path).path
        if route == "/healthz":
            return self._send(200, b"ok", "text/plain")
        if route == "/api/cache":
            thread = start_scan()
            # Block only for the very first scan; afterwards serve the last result at once
            # while a stale cache is rescanned in the background.
            return self._json(snapshot(thread if _state["data"] is None else None))
        if route == "/api/failures":
            query = parse_qs(urlparse(self.path).query)
            get = lambda k: (query.get(k) or [""])[0]
            try:
                since = float(get("since") or 0)
                return self._json(failure_report(get("scope"), get("id"), since))
            except NotFound as exc:
                return self._json({"error": str(exc)}, 404)
            except ValueError as exc:
                return self._json({"error": str(exc)}, 400)
        if route == "/api/layers":
            query = parse_qs(urlparse(self.path).query)
            get = lambda k: (query.get(k) or [""])[0]
            try:
                return self._json(tag_layers(get("registry"), get("repo"), get("tag")))
            except NotFound as exc:
                return self._json({"error": str(exc)}, 404)
            except ValueError as exc:
                return self._json({"error": str(exc)}, 400)
        if route == "/api/apt/activity":
            query = parse_qs(urlparse(self.path).query)
            name = (query.get("file") or [""])[0]
            if not APT_FILE_RE.match(name) or APT_STATS is None:
                return self._json({"error": "a valid file is required"}, 400)
            result = APT_STATS.activity(name, load_client_names())
            result["since"] = APT_STATS.state.get("since")
            return self._json(result)
        if route == "/setup.sh":
            try:
                script = render_client_setup(self.headers.get("Host"), self.headers.get("X-Forwarded-Proto", "http"))
            except NotFound as exc:
                return self._send(404, f"{exc}\n".encode(), "text/plain; charset=utf-8")
            except ValueError as exc:
                return self._send(400, f"{exc}\n".encode(), "text/plain; charset=utf-8")
            return self._send(200, script.encode("utf-8"), "text/plain; charset=utf-8")
        if route == "/ca.crt":
            return self._file(os.path.join(PUBLIC_CERT_DIR, "ca.crt"), "application/x-x509-ca-cert",
                              {"Content-Disposition": 'attachment; filename="registry-cache-ca.crt"'})
        rel = route.lstrip("/") or "index.html"
        path = os.path.realpath(os.path.join(STATIC_DIR, rel))
        if path.startswith(STATIC_DIR + os.sep) and os.path.isfile(path):
            return self._file(path)
        self._json({"error": "not found"}, 404)

    def _authorise_change(self):
        """Gate for anything that modifies the cache. Returns an error response or None."""
        if not ALLOW_DELETE:
            return (403, "Changes from the web UI are switched off on this server (UI_ALLOW_DELETE=false).")
        # A custom header cannot be sent cross-site without a CORS preflight, which this server never grants.
        if self.headers.get("X-Registry-Cache") != "1":
            return (403, "Missing X-Registry-Cache header.")
        origin = self.headers.get("Origin")
        if origin and urlparse(origin).netloc != self.headers.get("Host"):
            return (403, "Cross-origin request refused.")
        if ADMIN_TOKEN:
            auth = self.headers.get("Authorization", "")
            supplied = auth[7:] if auth.startswith("Bearer ") else ""
            if not hmac.compare_digest(supplied.encode(), ADMIN_TOKEN.encode()):
                return (401, "The admin token is missing or wrong.")
        return None

    def do_POST(self):
        route = urlparse(self.path).path
        if route == "/api/refresh":
            return self._json(snapshot(start_scan(force=True)))
        if route not in ("/api/delete", "/api/devices", "/api/failures/clear"):
            return self._json({"error": "not found"}, 404)
        refused = self._authorise_change()
        if refused:
            return self._json({"error": refused[1]}, refused[0])
        try:
            length = int(self.headers.get("Content-Length") or 0)
            if not 0 < length <= 4096:
                raise ValueError("request body missing or too large")
            req = json.loads(self.rfile.read(length))
            if not isinstance(req, dict):
                raise ValueError("request body must be a JSON object")
            if route == "/api/devices":
                result = run_devices(req)
                return self._json({"ok": True, "result": result, "snapshot": snapshot()})
            if route == "/api/failures/clear":
                result = run_clear_failures(req)
                return self._json({"ok": True, "result": result, "snapshot": snapshot()})
            result = run_delete(req)
        except NotFound as exc:
            return self._json({"error": str(exc)}, 404)
        except (ValueError, TypeError) as exc:
            return self._json({"error": str(exc)}, 400)
        except OSError as exc:
            return self._json({"error": f"Could not delete: {exc.strerror or exc}. "
                                        "Check that the cache folder is writable by the container."}, 500)
        rescan_now()
        self._json({"ok": True, "result": result, "snapshot": snapshot()})


def tracker_loop():
    while True:
        try:
            TRACKER.poll()
            TRACKER.save()
            if APT_STATS:
                APT_STATS.poll()
                APT_STATS.save()
        except Exception as exc:  # never let tracking take the UI down
            print(f"tracker: {type(exc).__name__}: {exc}", flush=True)
        time.sleep(3)


def main():
    global TRACKER, APT_STATS, DEVICES
    host_to_id = {r["upstream"]: r["id"] for r in parse_registries() if r["upstream"]}
    try:
        os.makedirs(STATE_DIR, exist_ok=True)
    except OSError:
        pass
    TRACKER = Tracker(STATE_DIR, ACCESS_LOG, host_to_id, blob_mtime=blob_mtime)
    DEVICES = DeviceNames(os.path.join(STATE_DIR, "devices.json"))
    APT_STATS = AptStats(STATE_DIR, APT_LOG, {m["host"]: m["id"] for m in parse_apt_mirrors()})
    try:
        TRACKER.poll()          # catch up on the log first, so the first scan knows why things are missing
    except Exception as exc:
        print(f"tracker: {type(exc).__name__}: {exc}", flush=True)
    threading.Thread(target=tracker_loop, daemon=True).start()
    if MAX_BYTES:
        threading.Thread(target=janitor_loop, daemon=True).start()
    start_scan(force=True)
    server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    limit = f", size limit {fmt_bytes(MAX_BYTES)}" if MAX_BYTES else ""
    print(f"homelab-cache UI listening on :{PORT}, data={DATA_DIR}{limit}, "
          f"delete={'on' if ALLOW_DELETE else 'off'}{' (token required)' if ADMIN_TOKEN else ''}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()

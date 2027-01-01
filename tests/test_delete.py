"""Deleting from the cache: the right blobs go, anything still referenced stays, and bad input is refused."""
import contextlib
import hashlib
import io
import json
import os

from support import AppTestCase, app

MANIFEST_V2 = "application/vnd.docker.distribution.manifest.v2+json"
INDEX = "application/vnd.oci.image.index.v1+json"


class Registry:
    """Builds the on-disk layout of a registry's `docker/registry/v2` folder."""

    def __init__(self, data_dir, regid="hub"):
        self.regid = regid
        self.root = os.path.join(data_dir, regid, "docker", "registry", "v2")
        os.makedirs(self.root, exist_ok=True)
        self.store = app.Store(self.root)

    def blob(self, data):
        hexd = hashlib.sha256(data).hexdigest()
        folder = os.path.join(self.root, "blobs", "sha256", hexd[:2], hexd)
        os.makedirs(folder, exist_ok=True)
        with open(os.path.join(folder, "data"), "wb") as fh:
            fh.write(data)
        return "sha256:" + hexd

    def _link(self, repo, *parts, digest):
        path = os.path.join(self.root, "repositories", repo, *parts, "link")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as fh:
            fh.write(digest)

    def image(self, repo, tag, layers, config=b"{}"):
        """A single-platform image; returns its manifest digest."""
        cfg = self.blob(config)
        layer_digests = [self.blob(data) for data in layers]
        manifest = {"schemaVersion": 2, "mediaType": MANIFEST_V2,
                    "config": {"mediaType": "application/vnd.docker.container.image.v1+json", "digest": cfg, "size": len(config)},
                    "layers": [{"digest": d, "size": len(data)} for d, data in zip(layer_digests, layers)]}
        digest = self.blob(json.dumps(manifest).encode())
        for d in [cfg] + layer_digests:
            self._link(repo, "_layers", "sha256", d[7:], digest=d)
        self._link(repo, "_manifests", "revisions", "sha256", digest[7:], digest=digest)
        if tag:
            self._link(repo, "_manifests", "tags", tag, "current", digest=digest)
        return digest

    def index(self, repo, tag, children):
        """A multi-platform index pointing at already stored manifests."""
        manifest = {"schemaVersion": 2, "mediaType": INDEX, "manifests": [{"digest": c, "size": 1} for c in children]}
        digest = self.blob(json.dumps(manifest).encode())
        self._link(repo, "_manifests", "revisions", "sha256", digest[7:], digest=digest)
        self._link(repo, "_manifests", "tags", tag, "current", digest=digest)
        return digest

    def read(self, digest):
        with open(self.store.blob_path(digest), encoding="utf-8") as fh:
            return json.load(fh)

    def exists(self, digest):
        return os.path.exists(self.store.blob_path(digest))

    def repo_dir(self, repo):
        return os.path.join(self.root, "repositories", repo)


class DeleteCase(AppTestCase):
    def setUp(self):
        super().setUp()
        self.set_env(REGISTRIES="hub|Docker Hub|registry-1.docker.io")
        self.reg = Registry(self.data)


class DeleteImage(DeleteCase):
    def test_one_tag_keeps_what_another_tag_still_uses(self):
        shared = b"shared layer" * 100
        a = self.reg.image("library/app", "1", [shared, b"only in one"], config=b'{"v":1}')
        b = self.reg.image("library/app", "2", [shared, b"only in two"], config=b'{"v":2}')
        manifest_a = self.reg.read(a)
        only_in_one = manifest_a["layers"][1]["digest"]
        shared_digest = manifest_a["layers"][0]["digest"]

        result = app.delete_image(self.reg.store, "library/app", ["1"])

        self.assertEqual(result["tag_names"], ["1"])
        self.assertFalse(self.reg.exists(a))
        self.assertFalse(self.reg.exists(only_in_one))
        self.assertTrue(self.reg.exists(shared_digest), "a layer used by another tag must survive")
        self.assertTrue(self.reg.exists(b))
        self.assertEqual([t for t, _, _ in self.reg.store.tags("library/app")], ["2"])
        self.assertGreater(result["freed_bytes"], 0)

    def test_deleting_the_last_tag_removes_the_repository(self):
        digest = self.reg.image("library/app", "1", [b"layer"])
        app.delete_image(self.reg.store, "library/app", ["1"])
        self.assertFalse(self.reg.exists(digest))
        self.assertEqual(self.reg.store.total_blob_bytes(), (0, 0))
        self.assertFalse(os.path.exists(self.reg.repo_dir("library/app")))
        self.assertEqual(self.reg.store.repositories(), [])

    def test_whole_repository(self):
        self.reg.image("library/app", "1", [b"one"])
        self.reg.image("library/app", "2", [b"two"])
        result = app.delete_image(self.reg.store, "library/app")
        self.assertEqual(sorted(result["tag_names"]), ["1", "2"])
        self.assertEqual(self.reg.store.total_blob_bytes(), (0, 0))

    def test_a_layer_shared_with_another_repository_survives(self):
        shared = b"base layer" * 50
        self.reg.image("library/one", "1", [shared, b"a"])
        keep = self.reg.image("library/two", "1", [shared, b"b"])
        shared_digest = self.reg.read(keep)["layers"][0]["digest"]
        app.delete_image(self.reg.store, "library/one")
        self.assertTrue(self.reg.exists(shared_digest))
        self.assertTrue(self.reg.exists(keep))

    def test_a_multi_platform_index_goes_with_its_platform_images(self):
        amd = self.reg.image("library/app", None, [b"amd64 layer"], config=b'{"arch":"amd64"}')
        arm = self.reg.image("library/app", None, [b"arm64 layer"], config=b'{"arch":"arm64"}')
        idx = self.reg.index("library/app", "latest", [amd, arm])
        self.reg.image("library/other", "1", [b"unrelated"])
        app.delete_image(self.reg.store, "library/app", ["latest"])
        for digest in (idx, amd, arm):
            self.assertFalse(self.reg.exists(digest))
        self.assertEqual(self.reg.store.repositories(), ["library/other"])
        self.assertGreater(self.reg.store.total_blob_bytes()[0], 0)

    def test_unknown_things_are_not_found(self):
        self.reg.image("library/app", "1", [b"x"])
        with self.assertRaises(app.NotFound):
            app.delete_image(self.reg.store, "library/missing", ["1"])
        with self.assertRaises(app.NotFound):
            app.delete_image(self.reg.store, "library/app", ["nope"])
        self.assertEqual(self.reg.store.repositories(), ["library/app"])           # nothing was touched

    def test_repository_names_cannot_escape_the_registry(self):
        victim = os.path.join(self.data, "precious.txt")
        with open(victim, "w"):
            pass
        for name in ("../../../precious", "/etc", "a/../../b", "UPPER", "a//b", "", "a/", ".."):
            with self.subTest(name=name), self.assertRaises(ValueError):
                app.delete_image(self.reg.store, name)
        self.assertTrue(os.path.exists(victim))


class RunDelete(DeleteCase):
    def setUp(self):
        super().setUp()
        self.reg.image("library/app", "1", [b"one" * 10])
        self.reg.image("library/app", "2", [b"two" * 10])

    def test_tag(self):
        result = app.run_delete({"scope": "tag", "registry": "hub", "repo": "library/app", "tag": "1"})
        self.assertEqual((result["images"], result["tags"]), (0, 1))
        self.assertEqual([t for t, _, _ in self.reg.store.tags("library/app")], ["2"])

    def test_repo(self):
        result = app.run_delete({"scope": "repo", "registry": "hub", "repo": "library/app"})
        self.assertEqual((result["images"], result["tags"]), (1, 2))
        self.assertEqual(self.reg.store.total_blob_bytes(), (0, 0))

    def test_registry(self):
        result = app.run_delete({"scope": "registry", "registry": "hub"})
        self.assertEqual((result["images"], result["tags"]), (1, 2))
        self.assertEqual(self.reg.store.repositories(), [])

    def test_all(self):
        os.makedirs(os.path.join(self.data, "stray"))
        Registry(self.data, "stray").image("x/y", "1", [b"z"])
        result = app.run_delete({"scope": "all"})
        self.assertEqual(result["images"], 2)
        self.assertEqual(self.reg.store.total_blob_bytes(), (0, 0))

    def test_bad_requests(self):
        bad = [{}, {"scope": "everything"}, {"scope": "tag"}, {"scope": "tag", "registry": 5},
               {"scope": "tag", "registry": "hub"}, {"scope": "tag", "registry": "hub", "repo": "library/app"},
               {"scope": "tag", "registry": "hub", "repo": "library/app", "tag": "../x"},
               {"scope": "tag", "registry": "hub", "repo": "library/app", "tag": "bad tag"},
               {"scope": "tag", "registry": "hub", "repo": ["library/app"], "tag": "1"},
               {"scope": "repo", "registry": "hub", "repo": "../../etc"},
               {"scope": "apt_file", "mirror": "x"}]
        for req in bad:
            with self.subTest(req=req), self.assertRaises((ValueError, app.NotFound)):
                app.run_delete(req)
        self.assertEqual(sorted(t for t, _, _ in self.reg.store.tags("library/app")), ["1", "2"])

    def test_unknown_registry(self):
        with self.assertRaises(app.NotFound):
            app.run_delete({"scope": "repo", "registry": "nope", "repo": "library/app"})


class Limits(AppTestCase):
    def test_size_limit_setting(self):
        for text, expected in (("", 0), ("50GB", 50 * 10**9), ("junk", 0)):
            with self.subTest(text=text):
                self.set_env(CACHE_MAX_SIZE=text)
                with contextlib.redirect_stdout(io.StringIO()):       # a bad value is reported, then ignored
                    self.assertEqual(app._limit_from_env(), expected)


if __name__ == "__main__":
    import unittest
    unittest.main()

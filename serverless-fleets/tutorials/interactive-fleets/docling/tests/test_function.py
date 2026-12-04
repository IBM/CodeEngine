"""Unit tests for function/__main__.py — run with: python3 -m unittest discover -s tests"""

import importlib.util
import json
import os
import pathlib
import tempfile
import time
import unittest
import urllib.parse
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
PREFIX = "interactive-docling/batches/"

ENV = {
    "CE_API_BASE_URL": "https://api.example.test",
    "CE_PROJECT_ID": "proj-1",
    "FLEET_ID": "fleet-1",
    "TRUSTED_PROFILE_NAME": "profile",
    "COS_BUCKET": "bucket",
    "COS_ENDPOINT": "https://cos.example.test",
    "COS_PREFIX": "interactive-docling",
    "MAX_DOCUMENTS": "3",
    "API_TOKEN": "s3cret",
}
BATCH = "b-" + "a" * 32


def load_function(**overrides):
    env = {**ENV, **overrides}
    with mock.patch.dict(os.environ, env, clear=False):
        spec = importlib.util.spec_from_file_location("fn_main", ROOT / "function" / "__main__.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    module._token_cache.update(token="iam-token", expires=time.time() + 3600)
    return module


class FakeCos:
    """Stands in for _http: an in-memory bucket plus the add_tasks endpoint."""

    def __init__(self, objects=None, add_tasks_status=200):
        self.objects = dict(objects or {})
        self.calls = []
        self.add_tasks_status = add_tasks_status

    def __call__(self, method, url, headers, body=None, timeout=10):
        self.calls.append((method, url, body))
        if "add_tasks" in url:
            return self.add_tasks_status, b'{"error": "boom"}' if self.add_tasks_status >= 300 else b"{}"
        parsed = urllib.parse.urlsplit(url)
        if method == "GET" and "list-type=2" in (parsed.query or ""):
            return self._list(urllib.parse.parse_qs(parsed.query))
        key = urllib.parse.unquote(parsed.path.split("/", 2)[2])
        if method == "PUT":
            self.objects[key] = body
            return 200, b""
        if key in self.objects:
            return 200, self.objects[key]
        return 404, b"<Error><Code>NoSuchKey</Code></Error>"

    def _list(self, query):
        prefix = query["prefix"][0]
        keys = sorted(k for k in self.objects if k.startswith(prefix))
        xml = '<ListBucketResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/">'
        xml += "".join(f"<Contents><Key>{k}</Key><ETag>x</ETag></Contents>" for k in keys)
        return 200, (xml + "</ListBucketResult>").encode()

    def add_tasks_requests(self):
        return [json.loads(c[2]) for c in self.calls if "add_tasks" in c[1]]


def batch_objects(batch=BATCH, sources=({"url": "https://a.test/a.pdf"}, {"url": "https://b.test/b.pdf"}), done=None):
    """COS content of a batch; done = {n: "completed" | "failed"}."""
    manifest = {"batch_id": batch, "documents": list(sources)}
    objs = {f"{PREFIX}{batch}/manifest.json": json.dumps(manifest).encode()}
    for n, state in (done or {}).items():
        add_document(objs, batch, n, state)
    return objs


def add_document(objs, batch, n, state):
    if state == "completed":
        objs[f"{PREFIX}{batch}/{n}/document.md"] = b"# Title\n"
        objs[f"{PREFIX}{batch}/{n}/document.json"] = b'{"schema_name": "DoclingDocument"}'
        objs[f"{PREFIX}{batch}/{n}/status.json"] = b'{"status": "completed", "pages": 1}'
    else:
        objs[f"{PREFIX}{batch}/{n}/status.json"] = b'{"status": "failed", "error": "HTTPError: 404"}'


def req(method="GET", path="/", headers=None, **params):
    headers = {"Authorization": "Bearer s3cret"} if headers is None else headers
    return {"__ce_method": method, "__ce_path": path, "__ce_headers": headers, **params}


class FunctionTestCase(unittest.TestCase):
    def setUp(self):
        self.fn = load_function()
        self.use(FakeCos())

    def use(self, backend):
        self.cos = backend
        patcher = mock.patch.object(self.fn, "_http", backend)
        patcher.start()
        self.addCleanup(patcher.stop)

    def call(self, *args, **kwargs):
        return self.fn.main(req(*args, **kwargs))


class RoutingTests(FunctionTestCase):
    def test_unknown_paths(self):
        for path in ("/", "/result/x", "/batches/a/b", f"/batches/{BATCH}/documents"):
            with self.subTest(path=path):
                self.assertEqual(self.call("GET", path)["statusCode"], 404)
        self.assertEqual(self.call("GET", f"/batches/{BATCH}/files/0")["statusCode"], 404)

    def test_wrong_methods(self):
        self.assertEqual(self.call("GET", "/batches")["statusCode"], 405)
        self.assertEqual(self.call("POST", f"/batches/{BATCH}")["statusCode"], 405)
        self.assertEqual(self.cos.calls, [])

    def test_invalid_batch_id(self):
        for bad in ("..", "b-xyz", "x" * 34, "B-" + "a" * 32):
            with self.subTest(bad=bad):
                self.assertEqual(self.call("GET", f"/batches/{bad}")["statusCode"], 400)

    def test_missing_config(self):
        for name in ("FLEET_ID", "API_TOKEN"):
            with self.subTest(name=name):
                resp = load_function(**{name: ""}).main(req("POST", "/batches", documents_url=["https://a.test/a.pdf"]))
                self.assertEqual(resp["statusCode"], 500)
                self.assertIn(name, resp["body"]["error"])


class CreateBatchTests(FunctionTestCase):
    def test_creates_manifest_and_one_fleet_batch(self):
        urls = ["https://a.test/a.pdf", "https://b.test/b.pdf"]
        resp = self.call("POST", "/batches", documents_url=urls)
        self.assertEqual(resp["statusCode"], 202)
        batch = resp["body"]["batch_id"]
        self.assertRegex(batch, self.fn.BATCH_ID_RE)
        self.assertEqual(resp["body"]["documents"], 2)
        self.assertNotIn("status_url", resp["body"])

        manifest = json.loads(self.cos.objects[f"{PREFIX}{batch}/manifest.json"])
        self.assertEqual(manifest["documents"], [{"url": urls[0]}, {"url": urls[1]}])
        (request,) = self.cos.add_tasks_requests()  # exactly one add_tasks call
        self.assertEqual(request["batch_name"], batch)  # top level, not in tasks_specification
        self.assertNotIn("batch_name", request["tasks_specification"])
        tasks = request["tasks_specification"]["json"]
        self.assertEqual([t["idx"] for t in tasks], ["0", "1"])
        self.assertEqual(json.loads(tasks[1]["args"][0]), {"batch_id": batch, "doc": 1, "url": urls[1]})

    def test_cos_documents_follow_urls(self):
        resp = self.call("POST", "/batches", documents_url=["https://u.test/u.pdf"],
                         documents_cos=["a.pdf", "dir/b c.pdf"])
        self.assertEqual(resp["statusCode"], 202)
        batch = resp["body"]["batch_id"]
        (request,) = self.cos.add_tasks_requests()
        tasks = request["tasks_specification"]["json"]
        args = [json.loads(t["args"][0]) for t in tasks]
        self.assertEqual([a.get("url") or a.get("cos") for a in args], ["https://u.test/u.pdf", "a.pdf", "dir/b c.pdf"])
        self.assertEqual([t["idx"] for t in tasks], ["0", "1", "2"])
        self.assertEqual(args[2], {"batch_id": batch, "doc": 2, "cos": "dir/b c.pdf"})
        manifest = json.loads(self.cos.objects[f"{PREFIX}{batch}/manifest.json"])
        self.assertEqual(manifest["documents"][1], {"cos": "a.pdf"})

    def test_cos_only(self):
        self.assertEqual(self.call("POST", "/batches", documents_cos=["a.pdf"])["statusCode"], 202)

    def test_invalid_cos_keys(self):
        for keys in ("a.pdf", [""], ["../x.pdf"], ["a/../../x.pdf"], ["/abs.pdf"], ["a//b.pdf"],
                     ["a/"], ["./a.pdf"], ["a\\b.pdf"], ["a\nb.pdf"], [42], ["x" * 600]):
            with self.subTest(keys=keys):
                self.assertEqual(self.call("POST", "/batches", documents_cos=keys)["statusCode"], 400)
        self.assertEqual(self.cos.calls, [])

    def test_manifest_is_written_before_tasks(self):
        self.call("POST", "/batches", documents_url=["https://a.test/a.pdf"])
        self.assertEqual([c[0] for c in self.cos.calls], ["PUT", "POST"])

    def test_invalid_urls(self):
        for urls in ("https://a.test/a.pdf", ["http://a.test/a.pdf"], ["ftp://x"],
                     ["https://"], [42], ["https://a.test/" + "x" * 3000]):
            with self.subTest(urls=urls):
                self.assertEqual(self.call("POST", "/batches", documents_url=urls)["statusCode"], 400)
        self.assertEqual(self.cos.calls, [])

    def test_no_documents(self):
        for params in ({}, {"documents_url": []}, {"documents_url": [], "documents_cos": []}):
            with self.subTest(params=params):
                self.assertEqual(self.call("POST", "/batches", **params)["statusCode"], 400)

    def test_non_json_body(self):
        resp = self.call("POST", "/batches", __ce_body="not json")
        self.assertEqual(resp["statusCode"], 400)
        self.assertIn("JSON object", resp["body"]["error"])

    def test_too_many_documents_counts_both_lists(self):
        resp = self.call("POST", "/batches", documents_url=["https://a.test/0.pdf", "https://a.test/1.pdf"],
                         documents_cos=["a.pdf", "b.pdf"])
        self.assertEqual(resp["statusCode"], 413)

    def test_add_tasks_error(self):
        self.use(FakeCos(add_tasks_status=403))
        resp = self.call("POST", "/batches", documents_url=["https://a.test/a.pdf"])
        self.assertEqual(resp["statusCode"], 502)
        self.assertIn("add_tasks", resp["body"]["error"])

    def test_network_error(self):
        def boom(*args, **kwargs):
            raise self.fn.UpstreamError("PUT failed: timed out")
        with mock.patch.object(self.fn, "_http", boom):
            resp = self.call("POST", "/batches", documents_url=["https://a.test/a.pdf"])
        self.assertEqual(resp["statusCode"], 502)


class BatchStatusTests(FunctionTestCase):
    def test_unknown_batch(self):
        self.assertEqual(self.call("GET", f"/batches/{BATCH}")["statusCode"], 404)

    def test_running(self):
        self.use(FakeCos(batch_objects(done={0: "completed"})))
        body = self.call("GET", f"/batches/{BATCH}")["body"]
        self.assertEqual((body["status"], body["completed"], body["failed"], body["pending"]), ("running", 1, 0, 1))
        self.assertEqual(body["documents"][0]["result_url"], f"/batches/{BATCH}/documents/0")
        self.assertEqual(body["documents"][1]["status"], "pending")

    def test_completed(self):
        self.use(FakeCos(batch_objects(done={0: "completed", 1: "completed"})))
        self.assertEqual(self.call("GET", f"/batches/{BATCH}")["body"]["status"], "completed")

    def test_completed_with_errors_includes_error_and_source(self):
        sources = ({"url": "https://a.test/a.pdf"}, {"cos": "b.pdf"})
        self.use(FakeCos(batch_objects(sources=sources, done={0: "completed", 1: "failed"})))
        body = self.call("GET", f"/batches/{BATCH}")["body"]
        self.assertEqual(body["status"], "completed_with_errors")
        self.assertEqual(body["documents"][0]["url"], "https://a.test/a.pdf")
        self.assertEqual(body["documents"][1], {"doc": 1, "cos": "b.pdf",
                                                "status": "failed", "error": "HTTPError: 404"})

    def test_cos_permission_error(self):
        self.use(FakeCos())
        with mock.patch.object(self.fn, "_cos_get", side_effect=self.fn.UpstreamError("COS GET failed (HTTP 403)")):
            self.assertEqual(self.call("GET", f"/batches/{BATCH}")["statusCode"], 502)


class DocumentTests(FunctionTestCase):
    def setUp(self):
        super().setUp()
        sources = ({"url": "https://a"}, {"url": "https://b"}, {"cos": "c.pdf"})
        self.use(FakeCos(batch_objects(done={0: "completed", 1: "failed"}, sources=sources)))

    def test_markdown(self):
        resp = self.call("GET", f"/batches/{BATCH}/documents/0")
        self.assertEqual(resp["statusCode"], 200)
        self.assertEqual(resp["body"], "# Title\n")
        self.assertTrue(resp["headers"]["Content-Type"].startswith("text/markdown"))

    def test_json(self):
        resp = self.call("GET", f"/batches/{BATCH}/documents/0", format="json")
        self.assertEqual(resp["headers"]["Content-Type"], "application/json")
        self.assertEqual(json.loads(resp["body"])["schema_name"], "DoclingDocument")

    def test_invalid_format(self):
        self.assertEqual(self.call("GET", f"/batches/{BATCH}/documents/0", format="pdf")["statusCode"], 400)

    def test_format_from_raw_query(self):
        resp = self.call("GET", f"/batches/{BATCH}/documents/0", __ce_query="format=json")
        self.assertEqual(resp["headers"]["Content-Type"], "application/json")

    def test_failed(self):
        resp = self.call("GET", f"/batches/{BATCH}/documents/1")
        self.assertEqual(resp["statusCode"], 422)
        self.assertEqual(resp["body"]["error"], "HTTPError: 404")

    def test_pending(self):
        resp = self.call("GET", f"/batches/{BATCH}/documents/2")
        self.assertEqual((resp["statusCode"], resp["body"]["status"]), (404, "pending"))

    def test_out_of_range_and_unknown_batch(self):
        self.assertIn("no document", self.call("GET", f"/batches/{BATCH}/documents/3")["body"]["error"])
        other = "b-" + "b" * 32
        self.assertIn("unknown batch", self.call("GET", f"/batches/{other}/documents/0")["body"]["error"])

    def test_invalid_index(self):
        for bad in ("-1", "x", "12345"):
            with self.subTest(bad=bad):
                self.assertEqual(self.call("GET", f"/batches/{BATCH}/documents/{bad}")["statusCode"], 404)

    def test_missing_result_file(self):
        del self.cos.objects[f"{PREFIX}{BATCH}/0/document.md"]
        self.assertEqual(self.call("GET", f"/batches/{BATCH}/documents/0")["statusCode"], 502)


class AuthTests(FunctionTestCase):
    def setUp(self):
        super().setUp()
        self.use(FakeCos(batch_objects()))

    def test_missing_token(self):
        self.assertEqual(self.call("GET", f"/batches/{BATCH}", headers={})["statusCode"], 401)

    def test_wrong_token(self):
        self.assertEqual(self.call("GET", f"/batches/{BATCH}", headers={"Authorization": "Bearer nope"})["statusCode"], 401)

    def test_valid_token_case_insensitive_header(self):
        resp = self.call("GET", f"/batches/{BATCH}", headers={"authorization": "Bearer s3cret"})
        self.assertEqual(resp["statusCode"], 200)


class IamTokenTests(unittest.TestCase):
    def test_token_is_cached(self):
        fn = load_function()
        fn._token_cache.update(token="", expires=0)
        with tempfile.NamedTemporaryFile("w", delete=False) as fh:
            fh.write("cr-token")
        self.addCleanup(os.unlink, fh.name)
        calls = []

        def backend(method, url, headers, body=None, timeout=10):
            calls.append(url)
            return 200, json.dumps({"access_token": "t1", "expiration": time.time() + 3600}).encode()

        with mock.patch.object(fn, "CR_TOKEN_FILENAME", fh.name), mock.patch.object(fn, "_http", backend):
            self.assertEqual(fn._iam_token(), "t1")
            self.assertEqual(fn._iam_token(), "t1")
        self.assertEqual(len(calls), 1)

    def test_missing_cr_token(self):
        fn = load_function()
        fn._token_cache.update(token="", expires=0)
        with mock.patch.object(fn, "CR_TOKEN_FILENAME", "/nonexistent/token"):
            with self.assertRaises(fn.UpstreamError):
                fn._iam_token()


if __name__ == "__main__":
    unittest.main()

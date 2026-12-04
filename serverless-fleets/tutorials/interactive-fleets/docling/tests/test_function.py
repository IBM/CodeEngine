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
PREFIX = "interactive-docling/jobs/"

ENV = {
    "CE_API_BASE_URL": "https://api.example.test",
    "CE_PROJECT_ID": "proj-1",
    "FLEET_ID": "fleet-1",
    "TRUSTED_PROFILE_NAME": "profile",
    "COS_BUCKET": "bucket",
    "COS_ENDPOINT": "https://cos.example.test",
    "COS_PREFIX": "interactive-docling",
    "MAX_DOCUMENTS": "3",
    "API_TOKEN": "",
}
JOB = "j-" + "a" * 32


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

    def __init__(self, objects=None, add_tasks_status=200, page_size=1000):
        self.objects = dict(objects or {})
        self.calls = []
        self.add_tasks_status = add_tasks_status
        self.page_size = page_size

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
        start = int(query.get("continuation-token", ["0"])[0])
        page = keys[start:start + self.page_size]
        more = start + self.page_size < len(keys)
        xml = '<ListBucketResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/">'
        xml += "".join(f"<Contents><Key>{k}</Key><Size>1</Size></Contents>" for k in page)
        if more:
            xml += f"<NextContinuationToken>{start + self.page_size}</NextContinuationToken>"
        return 200, (xml + "</ListBucketResult>").encode()

    def tasks(self):
        return [json.loads(c[2])["tasks_specification"]["json"] for c in self.calls if "add_tasks" in c[1]]


def job_objects(job=JOB, sources=("https://a.test/a.pdf", "https://b.test/b.pdf"), done=None):
    """COS content of a job; done = {n: "completed" | "failed"}."""
    objs = {f"{PREFIX}{job}/manifest.json": json.dumps({"job_id": job, "documents": list(sources)}).encode()}
    for n, state in (done or {}).items():
        add_document(objs, job, n, state)
    return objs


def add_document(objs, job, n, state):
    if state == "completed":
        objs[f"{PREFIX}{job}/{n}/document.md"] = b"# Title\n"
        objs[f"{PREFIX}{job}/{n}/document.json"] = b'{"schema_name": "DoclingDocument"}'
        objs[f"{PREFIX}{job}/{n}/status.json"] = b'{"status": "completed", "pages": 1}'
    else:
        objs[f"{PREFIX}{job}/{n}/status.json"] = b'{"status": "failed", "error": "HTTPError: 404"}'


def req(method="GET", path="/", headers=None, **params):
    return {"__ce_method": method, "__ce_path": path, "__ce_headers": headers or {}, **params}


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
        for path in ("/", "/result/x", "/jobs/a/b", f"/jobs/{JOB}/documents"):
            with self.subTest(path=path):
                self.assertEqual(self.call("GET", path)["statusCode"], 404)
        self.assertEqual(self.call("GET", f"/jobs/{JOB}/files/0")["statusCode"], 404)

    def test_wrong_methods(self):
        self.assertEqual(self.call("GET", "/jobs")["statusCode"], 405)
        self.assertEqual(self.call("POST", f"/jobs/{JOB}")["statusCode"], 405)
        self.assertEqual(self.cos.calls, [])

    def test_invalid_job_id(self):
        for bad in ("..", "j-xyz", "x" * 34, "J-" + "a" * 32):
            with self.subTest(bad=bad):
                self.assertEqual(self.call("GET", f"/jobs/{bad}")["statusCode"], 400)

    def test_missing_config(self):
        fn = load_function(FLEET_ID="")
        resp = fn.main(req("POST", "/jobs", documents=["https://a.test/a.pdf"]))
        self.assertEqual(resp["statusCode"], 500)
        self.assertIn("FLEET_ID", resp["body"]["error"])


class CreateJobTests(FunctionTestCase):
    def test_creates_manifest_and_one_task_per_document(self):
        docs = ["https://a.test/a.pdf", "https://b.test/b.pdf"]
        resp = self.call("POST", "/jobs", documents=docs)
        self.assertEqual(resp["statusCode"], 202)
        job = resp["body"]["job_id"]
        self.assertRegex(job, self.fn.JOB_ID_RE)
        self.assertEqual(resp["body"]["documents"], 2)
        self.assertEqual(resp["body"]["status_url"], f"/jobs/{job}")

        manifest = json.loads(self.cos.objects[f"{PREFIX}{job}/manifest.json"])
        self.assertEqual(manifest["documents"], docs)
        (tasks,) = self.cos.tasks()  # exactly one add_tasks call
        self.assertEqual([t["idx"] for t in tasks], [f"{job}-0", f"{job}-1"])
        self.assertEqual(json.loads(tasks[1]["args"][0]), {"job_id": job, "doc": 1, "source": docs[1]})

    def test_manifest_is_written_before_tasks(self):
        self.call("POST", "/jobs", documents=["https://a.test/a.pdf"])
        methods = [c[0] for c in self.cos.calls]
        self.assertEqual(methods, ["PUT", "POST"])

    def test_invalid_documents(self):
        for docs in (None, [], "https://a.test/a.pdf", ["http://a.test/a.pdf"], ["ftp://x"],
                     ["https://"], [42], ["https://a.test/" + "x" * 3000]):
            with self.subTest(docs=docs):
                params = {} if docs is None else {"documents": docs}
                self.assertEqual(self.call("POST", "/jobs", **params)["statusCode"], 400)
        self.assertEqual(self.cos.calls, [])

    def test_non_json_body(self):
        resp = self.call("POST", "/jobs", __ce_body="not json")
        self.assertEqual(resp["statusCode"], 400)
        self.assertIn("JSON object", resp["body"]["error"])

    def test_too_many_documents(self):
        resp = self.call("POST", "/jobs", documents=[f"https://a.test/{i}.pdf" for i in range(4)])
        self.assertEqual(resp["statusCode"], 413)

    def test_add_tasks_error(self):
        self.use(FakeCos(add_tasks_status=403))
        resp = self.call("POST", "/jobs", documents=["https://a.test/a.pdf"])
        self.assertEqual(resp["statusCode"], 502)
        self.assertIn("add_tasks", resp["body"]["error"])

    def test_network_error(self):
        def boom(*args, **kwargs):
            raise self.fn.UpstreamError("PUT failed: timed out")
        with mock.patch.object(self.fn, "_http", boom):
            resp = self.call("POST", "/jobs", documents=["https://a.test/a.pdf"])
        self.assertEqual(resp["statusCode"], 502)


class JobStatusTests(FunctionTestCase):
    def test_unknown_job(self):
        self.assertEqual(self.call("GET", f"/jobs/{JOB}")["statusCode"], 404)

    def test_running(self):
        self.use(FakeCos(job_objects(done={0: "completed"})))
        body = self.call("GET", f"/jobs/{JOB}")["body"]
        self.assertEqual((body["status"], body["completed"], body["failed"], body["pending"]), ("running", 1, 0, 1))
        self.assertEqual(body["documents"][0]["result_url"], f"/jobs/{JOB}/documents/0")
        self.assertEqual(body["documents"][1]["status"], "pending")

    def test_completed(self):
        self.use(FakeCos(job_objects(done={0: "completed", 1: "completed"})))
        self.assertEqual(self.call("GET", f"/jobs/{JOB}")["body"]["status"], "completed")

    def test_completed_with_errors_includes_error(self):
        self.use(FakeCos(job_objects(done={0: "completed", 1: "failed"})))
        body = self.call("GET", f"/jobs/{JOB}")["body"]
        self.assertEqual(body["status"], "completed_with_errors")
        self.assertEqual(body["documents"][1], {"doc": 1, "source": "https://b.test/b.pdf",
                                                "status": "failed", "error": "HTTPError: 404"})

    def test_listing_is_paginated(self):
        self.use(FakeCos(job_objects(done={0: "completed", 1: "completed"}), page_size=2))
        self.assertEqual(self.call("GET", f"/jobs/{JOB}")["body"]["status"], "completed")

    def test_cos_permission_error(self):
        self.use(FakeCos())
        with mock.patch.object(self.fn, "_cos_get", side_effect=self.fn.UpstreamError("COS GET failed (HTTP 403)")):
            self.assertEqual(self.call("GET", f"/jobs/{JOB}")["statusCode"], 502)


class DocumentTests(FunctionTestCase):
    def setUp(self):
        super().setUp()
        self.use(FakeCos(job_objects(done={0: "completed", 1: "failed"}, sources=("https://a", "https://b", "https://c"))))

    def test_markdown(self):
        resp = self.call("GET", f"/jobs/{JOB}/documents/0")
        self.assertEqual(resp["statusCode"], 200)
        self.assertEqual(resp["body"], "# Title\n")
        self.assertTrue(resp["headers"]["Content-Type"].startswith("text/markdown"))

    def test_json(self):
        resp = self.call("GET", f"/jobs/{JOB}/documents/0", format="json")
        self.assertEqual(resp["headers"]["Content-Type"], "application/json")
        self.assertEqual(json.loads(resp["body"])["schema_name"], "DoclingDocument")

    def test_invalid_format(self):
        self.assertEqual(self.call("GET", f"/jobs/{JOB}/documents/0", format="pdf")["statusCode"], 400)

    def test_format_from_raw_query(self):
        resp = self.call("GET", f"/jobs/{JOB}/documents/0", __ce_query="format=json")
        self.assertEqual(resp["headers"]["Content-Type"], "application/json")

    def test_failed(self):
        resp = self.call("GET", f"/jobs/{JOB}/documents/1")
        self.assertEqual(resp["statusCode"], 422)
        self.assertEqual(resp["body"]["error"], "HTTPError: 404")

    def test_pending(self):
        resp = self.call("GET", f"/jobs/{JOB}/documents/2")
        self.assertEqual((resp["statusCode"], resp["body"]["status"]), (404, "pending"))

    def test_out_of_range_and_unknown_job(self):
        self.assertIn("no document", self.call("GET", f"/jobs/{JOB}/documents/3")["body"]["error"])
        other = "j-" + "b" * 32
        self.assertIn("unknown job", self.call("GET", f"/jobs/{other}/documents/0")["body"]["error"])

    def test_invalid_index(self):
        for bad in ("-1", "x", "12345"):
            with self.subTest(bad=bad):
                self.assertEqual(self.call("GET", f"/jobs/{JOB}/documents/{bad}")["statusCode"], 404)

    def test_missing_result_file(self):
        del self.cos.objects[f"{PREFIX}{JOB}/0/document.md"]
        self.assertEqual(self.call("GET", f"/jobs/{JOB}/documents/0")["statusCode"], 502)


class AuthTests(FunctionTestCase):
    def setUp(self):
        self.fn = load_function(API_TOKEN="s3cret")
        self.use(FakeCos(job_objects()))

    def test_missing_token(self):
        self.assertEqual(self.call("GET", f"/jobs/{JOB}")["statusCode"], 401)

    def test_wrong_token(self):
        self.assertEqual(self.call("GET", f"/jobs/{JOB}", headers={"Authorization": "Bearer nope"})["statusCode"], 401)

    def test_valid_token_case_insensitive_header(self):
        resp = self.call("GET", f"/jobs/{JOB}", headers={"authorization": "Bearer s3cret"})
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

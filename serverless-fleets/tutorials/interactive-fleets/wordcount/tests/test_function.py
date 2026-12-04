"""Unit tests for function/__main__.py — run with: python3 -m unittest discover -s tests"""

import importlib.util
import json
import os
import pathlib
import tempfile
import time
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]

ENV = {
    "CE_API_BASE_URL": "https://api.example.test",
    "CE_PROJECT_ID": "proj-1",
    "FLEET_ID": "fleet-1",
    "TRUSTED_PROFILE_NAME": "profile",
    "COS_BUCKET": "bucket",
    "COS_ENDPOINT": "https://cos.example.test",
    "COS_PREFIX": "interactive-fleet-result",
    "POLL_INTERVAL": "0.01",
    "POLL_TIMEOUT": "0.2",
    "MAX_WAIT": "0.5",
    "API_TOKEN": "",
}


def load_function(**overrides):
    env = {**ENV, **overrides}
    with mock.patch.dict(os.environ, env, clear=False):
        spec = importlib.util.spec_from_file_location("fn_main", ROOT / "function" / "__main__.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    module._token_cache.update(token="iam-token", expires=time.time() + 3600)
    return module


class FakeBackend:
    """Stands in for _http: records add_tasks calls and serves COS objects."""

    def __init__(self, cos_status=404, cos_body=b"<Code>NoSuchKey</Code>", result_after=None):
        self.calls = []
        self.cos_status = cos_status
        self.cos_body = cos_body
        self.result_after = result_after  # dict served by COS once a task was submitted

    def __call__(self, method, url, headers, body=None, timeout=10):
        self.calls.append((method, url, body))
        if "add_tasks" in url:
            return 200, b"{}"
        if self.result_after is not None and any("add_tasks" in c[1] for c in self.calls):
            return 200, json.dumps(self.result_after).encode()
        return self.cos_status, self.cos_body

    def submitted(self):
        return [json.loads(json.loads(c[2])["tasks_specification"]["json"][0]["args"][0])
                for c in self.calls if "add_tasks" in c[1]]


def req(method="POST", path="/", headers=None, **body):
    return {"__ce_method": method, "__ce_path": path, "__ce_headers": headers or {}, **body}


class RoutingTests(unittest.TestCase):
    def setUp(self):
        self.fn = load_function()
        self.backend = FakeBackend()
        patcher = mock.patch.object(self.fn, "_http", self.backend)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_get_root_does_not_submit(self):
        self.assertEqual(self.fn.main(req("GET", "/"))["statusCode"], 405)
        self.assertEqual(self.backend.submitted(), [])

    def test_unknown_path_does_not_submit(self):
        self.assertEqual(self.fn.main(req("GET", "/favicon.ico"))["statusCode"], 404)
        self.assertEqual(self.fn.main(req("POST", "/anything", a=1))["statusCode"], 404)
        self.assertEqual(self.backend.submitted(), [])

    def test_post_result_is_rejected(self):
        self.assertEqual(self.fn.main(req("POST", "/result/abc"))["statusCode"], 405)

    def test_missing_config(self):
        fn = load_function(COS_BUCKET="")
        resp = fn.main(req())
        self.assertEqual(resp["statusCode"], 500)
        self.assertIn("COS_BUCKET", resp["body"]["error"])


class SubmitTests(unittest.TestCase):
    def setUp(self):
        self.fn = load_function()

    def run_with(self, backend, params):
        with mock.patch.object(self.fn, "_http", backend):
            return self.fn.main(params)

    def test_async_submit_returns_202_and_forwards_data(self):
        backend = FakeBackend()
        resp = self.run_with(backend, req(name="Bob", poll_timeout=0))
        self.assertEqual(resp["statusCode"], 202)
        self.assertEqual(resp["body"]["status"], "pending")
        task_id = resp["body"]["task_id"]
        self.assertEqual(resp["body"]["retrieve_path"], f"/result/{task_id}")
        self.assertEqual(backend.submitted(), [{"name": "Bob", "task_id": task_id}])
        self.assertEqual(len(backend.calls), 1)  # no COS polling

    def test_caller_cannot_override_task_id_or_fleet(self):
        backend = FakeBackend()
        resp = self.run_with(backend, req(task_id="mine", fleet_id="other", poll_timeout=0))
        self.assertNotEqual(resp["body"]["task_id"], "mine")
        self.assertIn("/fleets/fleet-1/", backend.calls[0][1])

    def test_sync_submit_returns_result(self):
        backend = FakeBackend(result_after={"status": "completed", "result": {"x": 1}})
        resp = self.run_with(backend, req(name="Alice"))
        self.assertEqual(resp["statusCode"], 200)
        self.assertEqual(resp["body"]["status"], "completed")
        self.assertEqual(resp["body"]["result"], {"x": 1})

    def test_failed_task_is_reported(self):
        backend = FakeBackend(result_after={"status": "failed", "error": "boom"})
        resp = self.run_with(backend, req(name="Alice"))
        self.assertEqual(resp["statusCode"], 200)
        self.assertEqual(resp["body"]["status"], "failed")

    def test_timeout_returns_202(self):
        resp = self.run_with(FakeBackend(), req(name="Alice", poll_timeout=0.05))
        self.assertEqual(resp["statusCode"], 202)

    def test_poll_timeout_is_clamped(self):
        self.assertEqual(self.fn._parse_poll_timeout({"poll_timeout": 9999}), self.fn.MAX_WAIT)

    def test_invalid_poll_timeout(self):
        for bad in ("abc", "inf", "nan", -1, True):
            with self.subTest(bad=bad):
                resp = self.run_with(FakeBackend(), req(poll_timeout=bad))
                self.assertEqual(resp["statusCode"], 400)

    def test_payload_too_large(self):
        resp = self.run_with(FakeBackend(), req(blob="x" * (70 * 1024)))
        self.assertEqual(resp["statusCode"], 413)

    def test_non_object_body(self):
        resp = self.run_with(FakeBackend(), req(__ce_body="not json"))
        self.assertEqual(resp["statusCode"], 400)

    def test_cos_permission_error_fails_fast(self):
        backend = FakeBackend(cos_status=403, cos_body=b"<Code>AccessDenied</Code>")
        started = time.monotonic()
        resp = self.run_with(backend, req(name="Alice", poll_timeout=0.4))
        self.assertEqual(resp["statusCode"], 502)
        self.assertLess(time.monotonic() - started, 0.3)

    def test_missing_bucket_fails_fast(self):
        backend = FakeBackend(cos_status=404, cos_body=b"<Code>NoSuchBucket</Code>")
        self.assertEqual(self.run_with(backend, req(name="A"))["statusCode"], 502)

    def test_add_tasks_error(self):
        def backend(method, url, headers, body=None, timeout=10):
            return 403, b"<html>forbidden</html>"
        resp = self.run_with(backend, req(name="A"))
        self.assertEqual(resp["statusCode"], 502)
        self.assertIn("403", resp["body"]["error"])

    def test_network_error(self):
        def backend(method, url, headers, body=None, timeout=10):
            raise self.fn.UpstreamError("connection refused")
        self.assertEqual(self.run_with(backend, req(name="A"))["statusCode"], 502)


class RetrieveTests(unittest.TestCase):
    def setUp(self):
        self.fn = load_function()

    def run_with(self, backend, params):
        with mock.patch.object(self.fn, "_http", backend):
            return self.fn.main(params)

    def test_pending(self):
        resp = self.run_with(FakeBackend(), req("GET", "/result/abc-123"))
        self.assertEqual(resp["statusCode"], 404)
        self.assertEqual(resp["body"]["status"], "pending_or_unknown")

    def test_found(self):
        backend = FakeBackend(cos_status=200, cos_body=b'{"task_id":"abc","status":"completed","result":{}}')
        resp = self.run_with(backend, req("GET", "/result/abc"))
        self.assertEqual(resp["statusCode"], 200)
        self.assertEqual(resp["body"], {"task_id": "abc", "status": "completed", "result": {}})

    def test_partial_json_is_pending(self):
        backend = FakeBackend(cos_status=200, cos_body=b'{"task_id": "ab')
        self.assertEqual(self.run_with(backend, req("GET", "/result/abc"))["statusCode"], 404)

    def test_invalid_id(self):
        for bad in ("../etc", "a/b", "x" * 65):
            with self.subTest(bad=bad):
                self.assertEqual(self.run_with(FakeBackend(), req("GET", f"/result/{bad}"))["statusCode"], 400)


class AuthTests(unittest.TestCase):
    def setUp(self):
        self.fn = load_function(API_TOKEN="s3cret")
        patcher = mock.patch.object(self.fn, "_http", FakeBackend())
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_missing_token(self):
        self.assertEqual(self.fn.main(req(name="A", poll_timeout=0))["statusCode"], 401)

    def test_wrong_token(self):
        resp = self.fn.main(req(headers={"Authorization": "Bearer nope"}, name="A", poll_timeout=0))
        self.assertEqual(resp["statusCode"], 401)

    def test_valid_token_case_insensitive_header(self):
        resp = self.fn.main(req(headers={"authorization": "Bearer s3cret"}, name="A", poll_timeout=0))
        self.assertEqual(resp["statusCode"], 202)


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

"""Unit tests for function/__main__.py — run with: python3 -m unittest discover -s tests"""

import importlib.util
import json
import os
import pathlib
import re
import time
import unittest
import urllib.parse
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
TASK = "0b7c8f9e-1d2a-4b3c-8d4e-5f6a7b8c9d0e"
ENV = {"CE_API_BASE_URL": "https://api.test", "CE_PROJECT_ID": "proj", "FLEET_ID": "fleet",
       "TRUSTED_PROFILE_NAME": "profile", "COS_BUCKET": "bucket", "COS_ENDPOINT": "https://cos.test",
       "COS_PREFIX": "prefix", "API_TOKEN": "s3cret"}
RESULT = {"status": "completed", "result": {"word_count": 2}}


def load_function(**env):
    with mock.patch.dict(os.environ, {**ENV, **env}):
        spec = importlib.util.spec_from_file_location("fn", ROOT / "function" / "__main__.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    module._token.update(value="iam-token", expires=time.time() + 3600)
    return module


class FakeCloud:
    """Stands in for _http: results below prefix/ and the add_tasks endpoint.
    worker(task_id, results) plays the fleet task when it is added."""

    def __init__(self, add_tasks_status=200, worker=None):
        self.results, self.calls = {}, []
        self.add_tasks_status, self.worker = add_tasks_status, worker

    def __call__(self, method, url, headers, body=None, timeout=10):
        self.calls.append((method, url, body))
        if "add_tasks" in url:
            if self.worker and self.add_tasks_status == 200:
                self.worker(json.loads(body)["tasks_specification"]["json"][0]["idx"], self.results)
            return self.add_tasks_status, b"{}"
        key = urllib.parse.unquote(urllib.parse.urlsplit(url).path).removeprefix("/bucket/prefix/")
        if key in self.results:
            return 200, self.results[key]
        return 404, b"<Code>NoSuchKey</Code>"

    def tasks(self):
        return [json.loads(c[2])["tasks_specification"]["json"][0] for c in self.calls if "add_tasks" in c[1]]


def finish(task_id, results, doc=RESULT):
    results[f"{task_id}.json"] = json.dumps({"task_id": task_id, **doc}).encode()


class FunctionTests(unittest.TestCase):
    def setUp(self):
        self.fn = load_function()
        self.use(FakeCloud())
        self.now = 0.0  # a fake clock: sleep() advances it, nothing waits
        for name, fake in (("monotonic", lambda: self.now), ("sleep", self.advance)):
            patcher = mock.patch.object(self.fn.time, name, fake)
            patcher.start()
            self.addCleanup(patcher.stop)

    def advance(self, seconds):
        self.now += seconds

    def use(self, cloud):
        self.cloud = cloud
        patcher = mock.patch.object(self.fn, "_http", cloud)
        patcher.start()
        self.addCleanup(patcher.stop)

    def call(self, method, path, token="s3cret", **params):
        return self.fn.main({"__ce_method": method, "__ce_path": path,
                             "__ce_headers": {"Authorization": f"Bearer {token}"}, **params})

    def post(self, **data):
        return self.call("POST", "/tasks", **(data or {"name": "Alice", "city": "Berlin"}))


class PostTests(FunctionTests):
    def test_result_within_the_time_limit(self):
        self.use(FakeCloud(worker=finish))
        resp = self.post()
        (task,) = self.cloud.tasks()
        self.assertEqual(resp["statusCode"], 200)
        self.assertEqual(resp["body"]["result"], {"word_count": 2})
        self.assertEqual(resp["headers"]["Content-Location"], f"/tasks/{task['idx']}")
        self.assertEqual(json.loads(task["args"][0]), {"name": "Alice", "city": "Berlin", "task_id": task["idx"]})

    def test_get_returns_the_same(self):
        self.use(FakeCloud(worker=finish))
        resp = self.post()
        self.assertEqual(self.call("GET", resp["headers"]["Content-Location"]), resp)

    def test_failed_task(self):
        self.use(FakeCloud(worker=lambda t, r: finish(t, r, {"status": "failed", "error": "boom"})))
        resp = self.post()
        self.assertEqual(resp["statusCode"], 400)
        self.assertIn("boom", resp["body"]["error"])

    def test_partly_written_result_counts_as_running(self):
        self.use(FakeCloud(worker=lambda t, r: r.__setitem__(f"{t}.json", b'{"task_')))
        self.assertEqual(self.post()["statusCode"], 202)

    def test_202_before_the_function_time_limit(self):
        resp = self.post()
        task_id = resp["body"]["task_id"]
        self.assertEqual((resp["statusCode"], resp["body"]), (202, {"task_id": task_id}))
        self.assertEqual(resp["headers"]["Content-Location"], f"/tasks/{task_id}")
        limit = self.fn.MAX_EXECUTION_TIME - self.fn.WAIT_MARGIN
        self.assertTrue(limit - 2 * self.fn.POLL_INTERVAL < self.now <= limit)

    def test_invalid_input(self):
        for params in ({}, {"__ce_body": "not json"}, {"text": "x" * (64 * 1024)}):
            with self.subTest(params=str(params)[:40]):
                self.assertEqual(self.call("POST", "/tasks", **params)["statusCode"], 400)
        self.assertEqual(self.cloud.calls, [])

    def test_add_tasks_error(self):
        self.use(FakeCloud(add_tasks_status=403))
        resp = self.post()
        self.assertEqual(resp["statusCode"], 502)
        self.assertIn("add_tasks", resp["body"]["error"])


class GetTests(FunctionTests):
    def test_running(self):
        resp = self.call("GET", f"/tasks/{TASK}")
        self.assertEqual((resp["statusCode"], resp["body"]), (202, {"task_id": TASK}))

    def test_completed(self):
        finish(TASK, self.cloud.results)
        resp = self.call("GET", f"/tasks/{TASK}")
        self.assertEqual((resp["statusCode"], resp["body"]["task_id"]), (200, TASK))

    def test_invalid_task_id(self):
        for bad in ("..", "abc", TASK.upper()):
            with self.subTest(bad=bad):
                self.assertEqual(self.call("GET", f"/tasks/{bad}")["statusCode"], 400)

    def test_cos_error(self):
        with mock.patch.object(self.fn, "_http", return_value=(403, b"AccessDenied")):
            self.assertEqual(self.call("GET", f"/tasks/{TASK}")["statusCode"], 502)


class RequestTests(FunctionTests):
    def test_routing(self):
        for method, path, code in (("GET", "/", 404), ("GET", "/other", 404), ("GET", f"/tasks/{TASK}/x", 404),
                                   ("GET", "/tasks", 405), ("POST", f"/tasks/{TASK}", 405)):
            with self.subTest(method=method, path=path):
                self.assertEqual(self.call(method, path)["statusCode"], code)

    def test_token(self):
        self.assertEqual(self.call("GET", "/tasks", token="nope")["statusCode"], 401)
        resp = self.fn.main({"__ce_method": "GET", "__ce_path": "/tasks", "__ce_headers": {}})
        self.assertEqual(resp["statusCode"], 401)

    def test_missing_config(self):
        resp = load_function(FLEET_ID="").main({"__ce_method": "GET", "__ce_path": "/"})
        self.assertEqual(resp["statusCode"], 502)
        self.assertIn("FLEET_ID", resp["body"]["error"])

    def test_no_code_engine_status_codes(self):
        """Code Engine's own codes stay recognisable; 502 is shared on purpose."""
        source = (ROOT / "function" / "__main__.py").read_text()
        codes = {int(c) for c in re.findall(r"_response\((\d{3})", source)}
        self.assertEqual(codes, {200, 202, 400, 401, 404, 405, 502})

    def test_iam_token_is_cached(self):
        self.fn._token.update(value="", expires=0)
        calls = []
        def iam(method, url, headers, body=None, timeout=10):
            calls.append(url)
            return 200, json.dumps({"access_token": "t1", "expiration": time.time() + 3600}).encode()
        with mock.patch("builtins.open", mock.mock_open(read_data="cr-token")), \
             mock.patch.object(self.fn, "_http", iam):
            self.assertEqual(self.fn._auth(), {"Authorization": "Bearer t1"})
            self.fn._auth()
        self.assertEqual(len(calls), 1)


if __name__ == "__main__":
    unittest.main()

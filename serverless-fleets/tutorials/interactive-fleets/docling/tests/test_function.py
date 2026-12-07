"""Unit tests for function/__main__.py — run with: python3 -m unittest discover -s tests"""

import base64
import importlib.util
import json
import os
import pathlib
import re
import subprocess
import tempfile
import time
import unittest
import urllib.parse
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
TASK = "0b7c8f9e-1d2a-4b3c-8d4e-5f6a7b8c9d0e"
OTHER_TASK = "ffff8f9e-1d2a-4b3c-8d4e-5f6a7b8c9d0e"
PDF = b"%PDF-1.7 fake"
BOUNDARY = "test-boundary"
ENV = {"CE_API_BASE_URL": "https://api.test", "CE_PROJECT_ID": "proj", "FLEET_ID": "fleet",
       "TRUSTED_PROFILE_NAME": "profile", "COS_BUCKET": "bucket", "COS_ENDPOINT": "https://cos.test",
       "COS_PREFIX": "prefix", "API_TOKEN": "s3cret"}


def load_function(**env):
    with mock.patch.dict(os.environ, {**ENV, **env}):
        spec = importlib.util.spec_from_file_location("fn", ROOT / "function" / "__main__.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    module._token.update(value="iam-token", expires=time.time() + 3600)
    return module


class FakeCloud:
    """Stands in for _http: a bucket below prefix/tasks/ and the add_tasks endpoint.
    worker(task_id, objects) plays the fleet task when it is added."""

    def __init__(self, add_tasks_status=200, worker=None):
        self.objects, self.calls = {}, []
        self.add_tasks_status, self.worker = add_tasks_status, worker

    def __call__(self, method, url, headers, body=None, timeout=10):
        self.calls.append((method, url, body))
        if "add_tasks" in url:
            if self.worker and self.add_tasks_status == 200:
                self.worker(json.loads(body)["tasks_specification"]["json"][0]["idx"], self.objects)
            return self.add_tasks_status, b"{}"
        key = urllib.parse.unquote(urllib.parse.urlsplit(url).path).removeprefix("/bucket/prefix/tasks/")
        if method == "PUT":
            self.objects[key] = body
            return 200, b""
        if key in self.objects:
            return 200, b"" if method == "HEAD" else self.objects[key]
        return 404, b"<Code>NoSuchKey</Code>"

    def tasks(self):
        return [json.loads(c[2])["tasks_specification"]["json"][0] for c in self.calls if "add_tasks" in c[1]]


def finish(task_id, objects, ok=True):
    """What the fleet task writes."""
    if ok:
        objects[f"{task_id}/input.md"] = b"# Title\n"
        objects[f"{task_id}/input.json"] = b'{"schema_name": "DoclingDocument"}'
        objects[f"{task_id}/status"] = b"completed\n"
    else:
        objects[f"{task_id}/docling.log"] = b"ERROR: bad pdf\n"
        objects[f"{task_id}/status"] = b"failed\n"


def multipart(data=PDF, field="file"):
    return (f"--{BOUNDARY}\r\nContent-Disposition: form-data; name=\"{field}\"; filename=\"a.pdf\"\r\n"
            f"Content-Type: application/pdf\r\n\r\n").encode() + data + f"\r\n--{BOUNDARY}--\r\n".encode()


class FunctionTests(unittest.TestCase):
    def setUp(self):
        self.fn = load_function()
        self.cloud = self.use(FakeCloud())
        patcher = mock.patch.object(self.fn.time, "sleep")
        patcher.start()
        self.addCleanup(patcher.stop)

    def use(self, cloud):
        self.cloud = cloud
        patcher = mock.patch.object(self.fn, "_http", cloud)
        patcher.start()
        self.addCleanup(patcher.stop)
        return cloud

    def call(self, method, path, token="s3cret", headers=None, **params):
        headers = {"Authorization": f"Bearer {token}", **(headers or {})}
        return self.fn.main({"__ce_method": method, "__ce_path": path, "__ce_headers": headers, **params})

    def post(self, body=None, content_type=f"multipart/form-data; boundary={BOUNDARY}", encode=True, **params):
        body = multipart() if body is None else body
        return self.call("POST", "/tasks", headers={"Content-Type": content_type},
                         __ce_body=base64.b64encode(body).decode() if encode else body.decode("latin-1"),
                         **params)


class PostTests(FunctionTests):
    def test_result_within_the_time_limit(self):
        self.use(FakeCloud(worker=finish))
        resp = self.post()
        (task,) = self.cloud.tasks()
        self.assertEqual((resp["statusCode"], resp["body"]), (200, "# Title\n"))
        self.assertEqual(resp["headers"]["Content-Location"], f"/tasks/{task['idx']}")
        self.assertEqual(task["cmds"], ["sh", "-c"])
        self.assertEqual(task["args"][1:], ["sh", f"/tasks/{task['idx']}"])
        self.assertEqual(self.cloud.objects[f"{task['idx']}/input.pdf"], PDF)
        self.assertEqual([c[0] for c in self.cloud.calls[:2]], ["PUT", "POST"])  # input before task

    def test_get_returns_the_same(self):
        self.use(FakeCloud(worker=finish))
        resp = self.post()
        self.assertEqual(self.call("GET", resp["headers"]["Content-Location"]), resp)

    def test_json_format(self):
        self.use(FakeCloud(worker=finish))
        resp = self.post(__ce_query="format=json")
        self.assertEqual(resp["headers"]["Content-Type"], "application/json")
        self.assertEqual(json.loads(resp["body"])["schema_name"], "DoclingDocument")

    def test_unencoded_body(self):
        self.use(FakeCloud(worker=finish))
        self.assertEqual(self.post(encode=False)["statusCode"], 200)

    def test_failed_conversion(self):
        self.use(FakeCloud(worker=lambda task_id, objects: finish(task_id, objects, ok=False)))
        resp = self.post()
        self.assertEqual(resp["statusCode"], 400)
        self.assertIn("bad pdf", resp["body"]["error"])

    def test_202_before_the_function_time_limit(self):
        now = [0.0]
        with mock.patch.object(self.fn.time, "monotonic", lambda: now[0]), \
             mock.patch.object(self.fn.time, "sleep", lambda s: now.__setitem__(0, now[0] + s)):
            resp = self.post()
        task_id = resp["body"]["task_id"]
        self.assertEqual((resp["statusCode"], resp["body"]), (202, {"task_id": task_id}))
        self.assertEqual(resp["headers"]["Content-Location"], f"/tasks/{task_id}")
        limit = self.fn.MAX_EXECUTION_TIME - self.fn.WAIT_MARGIN
        self.assertTrue(limit - 2 * self.fn.POLL_INTERVAL < now[0] <= limit)

    def test_invalid_uploads(self):
        cases = {"no multipart": dict(content_type="application/pdf"),
                 "no body": dict(body=b""), "no PDF": dict(body=multipart(b"<html>")),
                 "wrong field": dict(body=multipart(field="document")), "garbage": dict(body=b"garbage"),
                 "format": dict(format="pdf")}
        for name, kwargs in cases.items():
            with self.subTest(name):
                self.assertEqual(self.post(**kwargs)["statusCode"], 400)
        self.assertEqual(self.cloud.calls, [])

    def test_add_tasks_error(self):
        self.use(FakeCloud(add_tasks_status=403))
        resp = self.post()
        self.assertEqual(resp["statusCode"], 502)
        self.assertIn("add_tasks", resp["body"]["error"])


class GetTests(FunctionTests):
    def setUp(self):
        super().setUp()
        self.cloud.objects[f"{TASK}/input.pdf"] = PDF

    def get(self, task_id=TASK, **params):
        return self.call("GET", f"/tasks/{task_id}", **params)

    def test_running(self):
        resp = self.get()
        self.assertEqual((resp["statusCode"], resp["body"]), (202, {"task_id": TASK}))
        self.assertEqual(resp["headers"]["Content-Location"], f"/tasks/{TASK}")

    def test_completed(self):
        finish(TASK, self.cloud.objects)
        self.assertEqual(self.get()["body"], "# Title\n")
        self.assertEqual(self.get(format="json")["headers"]["Content-Type"], "application/json")

    def test_failed(self):
        finish(TASK, self.cloud.objects, ok=False)
        resp = self.get()
        self.assertEqual((resp["statusCode"], resp["body"]["task_id"]), (400, TASK))

    def test_unknown_task(self):
        resp = self.get(OTHER_TASK)
        self.assertEqual(resp["statusCode"], 404)
        self.assertNotIn("Content-Location", resp["headers"])

    def test_invalid_task_id(self):
        for bad in ("..", "abc", TASK.upper()):
            with self.subTest(bad=bad):
                self.assertEqual(self.get(bad)["statusCode"], 400)

    def test_missing_result_file(self):
        finish(TASK, self.cloud.objects)
        del self.cloud.objects[f"{TASK}/input.md"]
        self.assertEqual(self.get()["statusCode"], 502)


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
        codes = {int(c) for c in re.findall(r"_(?:error|response)\((\d{3})", source)}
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


class TaskScriptTests(unittest.TestCase):
    """Runs the fleet task's shell script with a fake docling CLI."""

    def run_script(self, fake_docling):
        fn = load_function()
        with tempfile.TemporaryDirectory() as tmp:
            bin_dir, task_dir = pathlib.Path(tmp, "bin"), pathlib.Path(tmp, "tasks", TASK)
            bin_dir.mkdir()
            task_dir.mkdir(parents=True)
            (task_dir / "input.pdf").write_bytes(PDF)
            (bin_dir / "docling").write_text(f"#!/bin/sh\necho \"$@\" >&2\n{fake_docling}\n")
            (bin_dir / "docling").chmod(0o755)
            spec = fn.task_spec(TASK)
            args = [*spec["cmds"], *spec["args"][:-1], str(task_dir)]
            rc = subprocess.run(args, env={"PATH": f"{bin_dir}:/usr/bin:/bin", "NUM_THREADS": "12"}).returncode
            return rc, {p.name: p.read_text() for p in task_dir.iterdir() if p.name != "input.pdf"}

    def test_completed(self):
        rc, files = self.run_script('echo "# T" > input.md; echo "{}" > input.json')
        self.assertEqual((rc, files["status"]), (0, "completed\n"))
        self.assertIn("--num-threads 12", files["docling.log"])
        self.assertIn("--to md --to json", files["docling.log"])

    def test_failed(self):
        rc, files = self.run_script("echo 'ERROR: bad pdf' >&2; exit 1")
        self.assertEqual((rc, files["status"]), (0, "failed\n"))
        self.assertNotIn("input.md", files)
        self.assertIn("bad pdf", files["docling.log"])


if __name__ == "__main__":
    unittest.main()

"""Unit tests for task-container/entrypoint.py — run with: python3 -m unittest discover -s tests

Docling is not needed: download() and convert() are replaced by fakes, and convert()
itself is tested against a small local HTTP server that mimics docling-serve.
"""

import base64
import http.server
import importlib.util
import json
import threading
import os
import pathlib
import socket
import tempfile
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
JOB = "j-" + "c" * 32


def load_worker(results_dir):
    with mock.patch.dict(os.environ, {"RESULTS_DIR": results_dir, "COS_PREFIX": "prefix"}):
        spec = importlib.util.spec_from_file_location("worker", ROOT / "task-container" / "entrypoint.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    return module


def fake_download(url, dest):
    dest.write_bytes(b"%PDF-1.7 fake")
    return 13


class WorkerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.worker = load_worker(self.tmp.name)
        self.out = pathlib.Path(self.tmp.name) / "prefix" / "jobs" / JOB / "0"

    def run_task(self, source="https://a.test/a.pdf", convert=None, download=fake_download, **task):
        convert = convert or (lambda path: ("# Hello\n", {"schema_name": "DoclingDocument"}, 3))
        args = {"job_id": JOB, "doc": 0, "source": source, **task}
        with mock.patch.object(self.worker, "download", download), mock.patch.object(self.worker, "convert", convert):
            return self.worker.main(["x", json.dumps(args)])

    def status(self):
        return json.loads((self.out / "status.json").read_text())

    def test_success_writes_results_then_status(self):
        self.assertEqual(self.run_task(), 0)
        self.assertEqual((self.out / "document.md").read_text(), "# Hello\n")
        self.assertEqual(json.loads((self.out / "document.json").read_text())["schema_name"], "DoclingDocument")
        status = self.status()
        self.assertEqual((status["status"], status["pages"], status["bytes"]), ("completed", 3, 13))
        self.assertEqual(sorted(p.name for p in self.out.iterdir()), ["document.json", "document.md", "status.json"])

    def test_conversion_error_writes_failed_status_only(self):
        def broken(path):
            raise RuntimeError("bad pdf")
        self.run_task(convert=broken)
        self.assertEqual(self.status()["error"], "RuntimeError: bad pdf")
        self.assertFalse((self.out / "document.md").exists())

    def test_retry_removes_stale_results(self):
        self.run_task()
        def broken(path):
            raise RuntimeError("second attempt")
        self.run_task(convert=broken)
        self.assertEqual(self.status()["status"], "failed")
        self.assertEqual([p.name for p in self.out.iterdir()], ["status.json"])

    def test_invalid_source_is_reported(self):
        self.run_task(source=None)
        self.assertEqual(self.status()["status"], "failed")

    def test_invalid_task(self):
        for argv in (["x"], ["x", "not json"], ["x", "[]"], ["x", json.dumps({"job_id": "../x", "doc": 0})],
                     ["x", json.dumps({"job_id": JOB, "doc": True})], ["x", json.dumps({"job_id": JOB, "doc": -1})]):
            with self.subTest(argv=argv):
                self.assertEqual(self.worker.main(argv), 2)
        self.assertFalse((pathlib.Path(self.tmp.name) / "prefix").exists())

    def test_rename_fallback(self):
        with mock.patch.object(self.worker.os, "replace", side_effect=OSError("EXDEV")):
            self.run_task()
        self.assertEqual(self.status()["status"], "completed")
        self.assertFalse(any(p.name.endswith(".tmp") for p in self.out.iterdir()))


class UrlCheckTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.worker = load_worker(self.tmp.name)

    def resolve_to(self, ip):
        return mock.patch.object(self.worker.socket, "getaddrinfo",
                                 return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, 443))])

    def test_public_address_allowed(self):
        with self.resolve_to("93.184.216.34"):
            self.worker.check_url("https://example.com/a.pdf")

    def test_private_addresses_rejected(self):
        for ip in ("10.0.0.5", "127.0.0.1", "169.254.169.254", "192.168.1.1", "100.64.0.1"):
            with self.subTest(ip=ip), self.resolve_to(ip):
                with self.assertRaises(ValueError):
                    self.worker.check_url("https://internal.test/a.pdf")

    def test_non_https_rejected(self):
        for url in ("http://example.com/a.pdf", "file:///etc/passwd", "https:///x"):
            with self.subTest(url=url):
                with self.assertRaises(ValueError):
                    self.worker.check_url(url)


class FakeDoclingServe(http.server.BaseHTTPRequestHandler):
    """Answers POST /v1/convert/source with the configured (code, body)."""
    reply = (200, {})
    requests = []

    def do_POST(self):
        FakeDoclingServe.requests.append((self.path, json.loads(self.rfile.read(int(self.headers["Content-Length"])))))
        code, body = FakeDoclingServe.reply
        data = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args):
        pass


class ConvertTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.server = http.server.HTTPServer(("127.0.0.1", 0), FakeDoclingServe)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        FakeDoclingServe.requests = []
        with mock.patch.dict(os.environ, {"DOCLING_URL": f"http://127.0.0.1:{self.server.server_port}"}):
            self.worker = load_worker(self.tmp.name)
        self.pdf = pathlib.Path(self.tmp.name) / "input.pdf"
        self.pdf.write_bytes(b"%PDF-1.7 fake")

    def test_success(self):
        FakeDoclingServe.reply = (200, {"status": "success", "document": {
            "md_content": "# T\n", "json_content": {"schema_name": "DoclingDocument", "pages": {"1": {}, "2": {}}}}})
        markdown, document, pages = self.worker.convert(self.pdf)
        self.assertEqual((markdown, document["schema_name"], pages), ("# T\n", "DoclingDocument", 2))
        path, body = FakeDoclingServe.requests[0]
        self.assertEqual(path, "/v1/convert/source")
        self.assertEqual(body["options"]["to_formats"], ["md", "json"])
        self.assertEqual(body["target"], {"kind": "inbody"})
        source = body["sources"][0]
        self.assertEqual((source["kind"], source["filename"]), ("file", "input.pdf"))
        self.assertEqual(base64.b64decode(source["base64_string"]), b"%PDF-1.7 fake")

    def test_conversion_failure(self):
        FakeDoclingServe.reply = (200, {"status": "failure", "errors": [{"message": "bad pdf"}]})
        with self.assertRaisesRegex(RuntimeError, "bad pdf"):
            self.worker.convert(self.pdf)

    def test_http_error(self):
        FakeDoclingServe.reply = (500, {"detail": "boom"})
        with self.assertRaisesRegex(RuntimeError, "HTTP 500"):
            self.worker.convert(self.pdf)

    def test_unreachable_service_is_retried_by_the_fleet(self):
        with socket.socket() as probe:  # a port nobody listens on
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        with mock.patch.dict(os.environ, {"DOCLING_URL": f"http://127.0.0.1:{port}"}):
            self.worker = load_worker(self.tmp.name)
        with self.assertRaises(self.worker.ServiceUnavailable):
            self.worker.convert(self.pdf)
        with mock.patch.object(self.worker, "download", fake_download):
            rc = self.worker.main(["x", json.dumps({"job_id": JOB, "doc": 0, "source": "https://a.test/a.pdf"})])
        self.assertEqual(rc, 1)
        self.assertFalse((pathlib.Path(self.tmp.name) / "prefix" / "jobs" / JOB / "0" / "status.json").exists())


if __name__ == "__main__":
    unittest.main()

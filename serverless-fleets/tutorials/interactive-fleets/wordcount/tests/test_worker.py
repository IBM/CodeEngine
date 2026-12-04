"""Unit tests for task-container/entrypoint.py — run with: python3 -m unittest discover -s tests"""

import importlib.util
import json
import os
import pathlib
import tempfile
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]


def load_worker(results_dir):
    with mock.patch.dict(os.environ, {"RESULTS_DIR": results_dir, "COS_PREFIX": "prefix"}):
        spec = importlib.util.spec_from_file_location("worker", ROOT / "task-container" / "entrypoint.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    return module


class WorkerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.worker = load_worker(self.tmp.name)

    def result(self, task_id):
        return json.loads((pathlib.Path(self.tmp.name) / "prefix" / f"{task_id}.json").read_text())

    def test_success(self):
        rc = self.worker.main(["x", json.dumps({"task_id": "t1", "name": "Alice", "city": "Berlin"})])
        self.assertEqual(rc, 0)
        doc = self.result("t1")
        self.assertEqual(doc["status"], "completed")
        self.assertEqual(doc["result"]["reversed_keys"], ["city", "name"])
        self.assertEqual(doc["result"]["word_count"], 2)
        self.assertNotIn("task_id", doc["result"])
        self.assertEqual(list((pathlib.Path(self.tmp.name) / "prefix").iterdir())[0].name, "t1.json")

    def test_processing_error_writes_failed_result(self):
        with mock.patch.object(self.worker, "process", side_effect=RuntimeError("boom")):
            rc = self.worker.main(["x", json.dumps({"task_id": "t2"})])
        self.assertEqual(rc, 0)
        doc = self.result("t2")
        self.assertEqual(doc["status"], "failed")
        self.assertIn("boom", doc["error"])

    def test_invalid_input(self):
        for argv in (["x"], ["x", "not json"], ["x", "[1,2]"], ["x", "{}"],
                     ["x", json.dumps({"task_id": "../../evil"})]):
            with self.subTest(argv=argv):
                self.assertEqual(self.worker.main(argv), 2)
        self.assertFalse((pathlib.Path(self.tmp.name) / "prefix").exists())

    def test_rename_fallback(self):
        with mock.patch.object(self.worker.os, "replace", side_effect=OSError("unsupported")):
            self.worker.main(["x", json.dumps({"task_id": "t3", "a": 1})])
        self.assertEqual(self.result("t3")["status"], "completed")
        self.assertEqual(len(list((pathlib.Path(self.tmp.name) / "prefix").iterdir())), 1)


if __name__ == "__main__":
    unittest.main()

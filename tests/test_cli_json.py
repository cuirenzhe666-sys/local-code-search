import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from codefind.__main__ import main
from codefind.core import CodeFind


class CliJsonTests(unittest.TestCase):
    def setUp(self):
        self.temp_directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_directory.cleanup)
        self.root = Path(self.temp_directory.name)
        self.database = self.root / "index.sqlite3"
        self.source = self.root / "source"
        self.source.mkdir()
        patcher = mock.patch(
            "codefind.__main__.CodeFind",
            side_effect=lambda database=None: CodeFind(database or self.database),
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def run_cli(self, argv):
        stdout = io.StringIO()
        stderr = io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            exit_code = main(argv)
        return exit_code, stdout.getvalue(), stderr.getvalue()

    def write_sample(self):
        path = self.source / "example.py"
        path.write_text(
            "def greet():\n"
            "    print('hello world')\n",
            encoding="utf-8",
        )
        return path

    def test_index_json(self):
        self.write_sample()
        exit_code, stdout, stderr = self.run_cli(["index", str(self.source), "--json"])
        self.assertEqual(exit_code, 0)
        self.assertEqual(stderr, "")
        payload = json.loads(stdout)
        self.assertEqual(
            payload,
            {"indexed": 1, "changed": 1, "removed": 0, "unchanged": 0, "warnings": []},
        )

    def test_index_json_reindex_unchanged(self):
        self.write_sample()
        self.run_cli(["index", str(self.source), "--json"])
        exit_code, stdout, _ = self.run_cli(["index", str(self.source), "--json"])
        self.assertEqual(exit_code, 0)
        payload = json.loads(stdout)
        self.assertEqual(payload["unchanged"], 1)
        self.assertEqual(payload["changed"], 0)

    def test_search_json(self):
        path = self.write_sample()
        self.run_cli(["index", str(self.source), "--json"])
        exit_code, stdout, stderr = self.run_cli(["search", "hello", "--json"])
        self.assertEqual(exit_code, 0)
        self.assertEqual(stderr, "")
        payload = json.loads(stdout)
        self.assertEqual(payload["query"], "hello")
        self.assertEqual(payload["count"], 1)
        self.assertEqual(
            payload["results"],
            [{"path": str(path.resolve()), "line_number": 2, "line": "    print('hello world')"}],
        )

    def test_search_json_no_results(self):
        self.write_sample()
        self.run_cli(["index", str(self.source), "--json"])
        exit_code, stdout, _ = self.run_cli(["search", "missingterm", "--json"])
        self.assertEqual(exit_code, 0)
        payload = json.loads(stdout)
        self.assertEqual(payload, {"query": "missingterm", "count": 0, "results": []})

    def test_search_json_multi_word_query(self):
        self.write_sample()
        self.run_cli(["index", str(self.source), "--json"])
        exit_code, stdout, _ = self.run_cli(["search", "hello", "world", "--json"])
        self.assertEqual(exit_code, 0)
        payload = json.loads(stdout)
        self.assertEqual(payload["query"], "hello world")
        self.assertEqual(payload["count"], 1)

    def test_search_json_non_ascii_is_valid_json(self):
        path = self.source / "unicode.txt"
        path.write_text("café 中文\n", encoding="utf-8")
        self.run_cli(["index", str(self.source), "--json"])
        exit_code, stdout, _ = self.run_cli(["search", "café", "--json"])
        self.assertEqual(exit_code, 0)
        payload = json.loads(stdout)
        self.assertEqual(payload["count"], 1)
        self.assertEqual(payload["results"][0]["line"], "café 中文")
        self.assertEqual(payload["results"][0]["path"], str(path.resolve()))

    def test_status_json(self):
        self.write_sample()
        self.run_cli(["index", str(self.source), "--json"])
        exit_code, stdout, stderr = self.run_cli(["status", "--json"])
        self.assertEqual(exit_code, 0)
        self.assertEqual(stderr, "")
        payload = json.loads(stdout)
        self.assertEqual(
            payload,
            {
                "roots": [str(self.source.resolve())],
                "files": 1,
                "lines": 2,
                "database": str(self.database),
            },
        )

    def test_status_json_empty_index(self):
        exit_code, stdout, _ = self.run_cli(["status", "--json"])
        self.assertEqual(exit_code, 0)
        payload = json.loads(stdout)
        self.assertEqual(payload["roots"], [])
        self.assertEqual(payload["files"], 0)
        self.assertEqual(payload["lines"], 0)
        self.assertEqual(payload["database"], str(self.database))

    def test_clear_json(self):
        self.write_sample()
        self.run_cli(["index", str(self.source), "--json"])
        exit_code, stdout, stderr = self.run_cli(["clear", "--json"])
        self.assertEqual(exit_code, 0)
        self.assertEqual(stderr, "")
        self.assertEqual(json.loads(stdout), {"cleared": 1})
        _, status_stdout, _ = self.run_cli(["status", "--json"])
        self.assertEqual(json.loads(status_stdout)["files"], 0)

    def test_error_json_goes_to_stderr(self):
        missing = self.root / "does-not-exist"
        exit_code, stdout, stderr = self.run_cli(["index", str(missing), "--json"])
        self.assertEqual(exit_code, 1)
        self.assertEqual(stdout, "")
        payload = json.loads(stderr)
        self.assertIn("error", payload)
        self.assertIn(str(missing.resolve()), payload["error"])

    def test_invalid_search_json_error(self):
        exit_code, stdout, stderr = self.run_cli(["search", "   ", "--json"])
        self.assertEqual(exit_code, 1)
        self.assertEqual(stdout, "")
        payload = json.loads(stderr)
        self.assertEqual(payload, {"error": "Search query cannot be empty"})

    def test_human_output_unchanged_without_json(self):
        path = self.write_sample()
        exit_code, stdout, stderr = self.run_cli(["index", str(self.source)])
        self.assertEqual(exit_code, 0)
        self.assertEqual(stderr, "")
        self.assertEqual(stdout, "Indexed 1 files (1 changed, 0 unchanged, 0 removed)\n")

        exit_code, stdout, _ = self.run_cli(["search", "hello"])
        self.assertEqual(exit_code, 0)
        self.assertEqual(
            stdout,
            f"{path.resolve()}:2:    print('hello world')\n1 result(s)\n",
        )

        exit_code, stdout, _ = self.run_cli(["status"])
        self.assertEqual(exit_code, 0)
        self.assertEqual(
            stdout,
            f"Database: {self.database}\n"
            f"Files: 1\n"
            f"Lines: 2\n"
            f"Roots:\n"
            f"  {self.source.resolve()}\n",
        )

        exit_code, stdout, _ = self.run_cli(["clear"])
        self.assertEqual(exit_code, 0)
        self.assertEqual(stdout, "Cleared 1 files\n")

    def test_human_error_unchanged_without_json(self):
        missing = self.root / "does-not-exist"
        exit_code, stdout, stderr = self.run_cli(["index", str(missing)])
        self.assertEqual(exit_code, 1)
        self.assertEqual(stdout, "")
        self.assertTrue(stderr.startswith("Error: "))
        with self.assertRaises(json.JSONDecodeError):
            json.loads(stderr)


if __name__ == "__main__":
    unittest.main()

import tempfile
import unittest
from pathlib import Path

from codefind.core import CodeFind


class CodeFindTests(unittest.TestCase):
    def setUp(self):
        self.temp_directory = tempfile.TemporaryDirectory()
        self.root = Path(self.temp_directory.name)
        self.database = self.root / "index.sqlite3"
        self.source = self.root / "source"
        self.source.mkdir()
        self.index = CodeFind(self.database)

    def tearDown(self):
        self.index.close()
        self.temp_directory.cleanup()

    def test_index_search_and_exact_phrase(self):
        (self.source / "example.py").write_text(
            "def greet():\n"
            "    print('hello world')\n"
            "    print('hello other world')\n",
            encoding="utf-8",
        )

        result = self.index.index(str(self.source))
        self.assertEqual(result["indexed"], 1)
        self.assertEqual(result["changed"], 1)

        phrase = self.index.search('"hello world"')
        self.assertEqual(len(phrase), 1)
        self.assertEqual(phrase[0][1], 2)

        terms = self.index.search("hello world")
        self.assertEqual(len(terms), 2)

    def test_incremental_reindex_uses_sha256(self):
        path = self.source / "main.txt"
        path.write_text("first line\n", encoding="utf-8")
        self.index.index(str(self.source))

        first_status = self.index.status()
        second = self.index.index(str(self.source))
        self.assertEqual(second["unchanged"], 1)
        self.assertEqual(second["changed"], 0)

        path.write_text("second line\n", encoding="utf-8")
        third = self.index.index(str(self.source))
        self.assertEqual(third["changed"], 1)
        self.assertEqual(self.index.search("second"), [(str(path.resolve()), 1, "second line")])
        self.assertEqual(self.index.status()["files"], first_status["files"])

    def test_removes_deleted_files_and_ignored_paths(self):
        path = self.source / "keep.txt"
        path.write_text("needle\n", encoding="utf-8")
        ignored = self.source / "node_modules"
        ignored.mkdir()
        (ignored / "ignored.txt").write_text("needle\n", encoding="utf-8")
        binary = self.source / "file.bin"
        binary.write_bytes(b"\x00needle\x00")

        self.index.index(str(self.source))
        self.assertEqual(self.index.status()["files"], 1)
        self.assertEqual(len(self.index.search("needle")), 1)

        path.unlink()
        removed = self.index.index(str(self.source))
        self.assertEqual(removed["removed"], 1)
        self.assertEqual(self.index.search("needle"), [])

    def test_clear_and_invalid_search(self):
        (self.source / "one.txt").write_text("content\n", encoding="utf-8")
        self.index.index(str(self.source))
        self.assertEqual(self.index.clear(), 1)
        status = self.index.status()
        self.assertEqual(status["files"], 0)
        self.assertEqual(status["roots"], [])
        with self.assertRaises(ValueError):
            self.index.search("   ")

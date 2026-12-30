import contextlib
import io
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import codefind.core as core
from codefind.__main__ import main
from codefind.core import CodeFind
from codefind.ignore import IgnoreMatcher


PROJECT_ROOT = Path(core.__file__).resolve().parent.parent


def run_cli(argv):
    stdout = io.StringIO()
    stderr = io.StringIO()
    exit_code = 0
    with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
        try:
            exit_code = main(argv)
        except SystemExit as error:
            exit_code = error.code
    return exit_code, stdout.getvalue(), stderr.getvalue()


class FixTestCase(unittest.TestCase):
    def setUp(self):
        self.temp_directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_directory.cleanup)
        self.root = Path(self.temp_directory.name)
        self.database = self.root / "index.sqlite3"
        self.source = self.root / "source"
        self.source.mkdir()


class IgnoreLinearTimeMatching(unittest.TestCase):
    # The NFA matcher is bounded by O(pattern * text), so these formerly
    # catastrophic patterns complete instantly; no timeout guard is needed.
    def test_single_star_bomb_is_fast_and_correct(self):
        matcher = IgnoreMatcher(["*a*a*a*a*a*a*a*a*b"])
        self.assertFalse(matcher.is_ignored("a" * 60 + "c"))
        self.assertTrue(matcher.is_ignored("a" * 8 + "b"))

    def test_five_star_bomb(self):
        matcher = IgnoreMatcher(["*a*a*a*a*a*b"])
        self.assertFalse(matcher.is_ignored("a" * 200 + "c"))
        self.assertTrue(matcher.is_ignored("a" * 5 + "b"))

    def test_six_star_bomb(self):
        matcher = IgnoreMatcher(["*a*a*a*a*a*a*b"])
        self.assertFalse(matcher.is_ignored("a" * 100 + "c"))

    def test_long_path_three_double_star(self):
        matcher = IgnoreMatcher(["/**a**a**b"])
        long_path = "/".join(["aaaaaaaaaa"] * 300) + "/c"
        self.assertFalse(matcher.is_ignored(long_path))
        self.assertTrue(matcher.is_ignored("x/a/y/a/b"))

    def test_ordinary_patterns_still_match(self):
        matcher = IgnoreMatcher(
            ["*.log", "generated/**/*.py", "**/tmp/", "file?.txt", "part[0-9].py"]
        )
        self.assertTrue(matcher.is_ignored("a/b/app.log"))
        self.assertTrue(matcher.is_ignored("generated/one/a.py"))
        self.assertTrue(matcher.is_ignored("a/tmp", is_dir=True))
        self.assertTrue(matcher.is_ignored("file1.txt"))
        self.assertTrue(matcher.is_ignored("part3.py"))
        self.assertFalse(matcher.is_ignored("parta.py"))
        self.assertFalse(matcher.is_ignored("app.log.bak"))

    def test_multi_double_star_literal_guard_kept(self):
        matcher = IgnoreMatcher(["**a**a**a**a**b"])
        self.assertTrue(matcher.is_ignored("**a**a**a**a**b"))
        self.assertFalse(matcher.is_ignored("aaab"))

    def test_globstar_slash_requires_terminating_slash(self):
        from codefind.ignore import _compile_glob

        matcher = _compile_glob("**/")
        self.assertTrue(matcher.match(""))
        self.assertTrue(matcher.match("/"))
        self.assertTrue(matcher.match("a/b/"))
        self.assertFalse(matcher.match("a"))
        self.assertFalse(matcher.match("a/b"))
        zero_segments = _compile_glob("**/x")
        self.assertTrue(zero_segments.match("x"))
        self.assertTrue(zero_segments.match("a/x"))
        self.assertTrue(zero_segments.match("/x"))
        self.assertFalse(zero_segments.match("ax"))


class SizeCapStaleRemoval(FixTestCase):
    def test_grow_past_cap_removes_stale_content(self):
        target = self.source / "grow.txt"
        target.write_text("old\n", encoding="utf-8")
        with mock.patch.object(core, "MAX_FILE_SIZE", 5):
            with CodeFind(self.database) as index:
                index.index(str(self.source))
                self.assertEqual(len(index.search("old")), 1)
                target.write_text("new content longer\n", encoding="utf-8")
                result = index.index(str(self.source))
                self.assertEqual(result["removed"], 1)
                self.assertTrue(
                    any("larger than" in w for w in result["warnings"])
                )
                self.assertEqual(index.search("old"), [])
                self.assertEqual(index.status()["files"], 0)


class SearchLimitBounds(FixTestCase):
    def test_limit_above_int64_raises_value_error(self):
        (self.source / "a.txt").write_text("needle\n", encoding="utf-8")
        with CodeFind(self.database) as index:
            index.index(str(self.source))
            with self.assertRaises(ValueError):
                index.search("needle", limit=2**63)

    def test_limit_overflow_cli_json_error(self):
        (self.source / "a.txt").write_text("needle\n", encoding="utf-8")
        run_cli(["index", str(self.source), "--database", str(self.database), "--json"])
        exit_code, stdout, stderr = run_cli(
            ["search", "needle", "--limit", str(10**19),
             "--database", str(self.database), "--json"]
        )
        self.assertEqual(exit_code, 1)
        self.assertEqual(stdout, "")
        self.assertIn("error", json.loads(stderr))

    def test_limit_int64_max_is_accepted(self):
        (self.source / "a.txt").write_text("needle\n", encoding="utf-8")
        with CodeFind(self.database) as index:
            index.index(str(self.source))
            self.assertEqual(len(index.search("needle", limit=2**63 - 1)), 1)


class StatusTransientFailures(FixTestCase):
    def _indexed(self):
        (self.source / "a.txt").write_text("hello\n", encoding="utf-8")
        index = CodeFind(self.database)
        index.index(str(self.source))
        return index

    def test_status_keeps_root_on_permission_error(self):
        index = self._indexed()
        self.addCleanup(index.close)
        with mock.patch.object(core.os, "stat", side_effect=PermissionError("denied")):
            status = index.status()
        self.assertEqual(status["files"], 1)
        self.assertEqual(status["roots"], [str(self.source.resolve())])

    def test_status_keeps_root_on_generic_oserror(self):
        index = self._indexed()
        self.addCleanup(index.close)
        with mock.patch.object(core.os, "stat", side_effect=OSError("offline")):
            status = index.status()
        self.assertEqual(status["files"], 1)
        self.assertEqual(len(status["roots"]), 1)

    def test_status_prunes_confirmed_missing_root(self):
        index = self._indexed()
        self.addCleanup(index.close)
        with mock.patch.object(core.os, "stat", side_effect=FileNotFoundError()):
            status = index.status()
        self.assertEqual(status["files"], 0)
        self.assertEqual(status["roots"], [])

    def test_status_prunes_root_replaced_by_file(self):
        index = self._indexed()
        self.addCleanup(index.close)
        shutil.rmtree(self.source)
        self.source.write_text("now a file", encoding="utf-8")
        status = index.status()
        self.assertEqual(status["files"], 0)
        self.assertEqual(status["roots"], [])


class ChunkedDeletes(FixTestCase):
    def test_clear_large_index_is_complete_and_vacuums(self):
        for n in range(3):
            (self.source / f"f{n}.txt").write_text(
                "lorem ipsum dolor\n" * 3000, encoding="utf-8"
            )
        with CodeFind(self.database) as index:
            index.index(str(self.source))
            self.assertEqual(index.status()["lines"], 9000)
            size_before = self.database.stat().st_size
            self.assertEqual(index.clear(), 3)
            status = index.status()
            self.assertEqual(status["files"], 0)
            self.assertEqual(status["lines"], 0)
            self.assertEqual(status["roots"], [])
            self.assertLess(self.database.stat().st_size, size_before // 2)

    def test_remove_root_with_many_lines(self):
        (self.source / "big.txt").write_text("token\n" * 6000, encoding="utf-8")
        with CodeFind(self.database) as index:
            index.index(str(self.source))
            result = index.remove(str(self.source))
            self.assertEqual(result["removed"], 1)
            self.assertEqual(index.status()["lines"], 0)
            self.assertEqual(index.status()["roots"], [])

    def test_reindex_changed_large_file_replaces_all_lines(self):
        big = self.source / "big.txt"
        keep = self.source / "keep.txt"
        big.write_text("oldtoken\n" * 6000, encoding="utf-8")
        keep.write_text("keeptoken\n", encoding="utf-8")
        with CodeFind(self.database) as index:
            index.index(str(self.source))
            big.write_text("newtoken\n" * 6000, encoding="utf-8")
            result = index.index(str(self.source))
            self.assertEqual(result["changed"], 1)
            self.assertEqual(index.search("oldtoken"), [])
            self.assertEqual(len(index.search("newtoken")), 6000)
            self.assertEqual(len(index.search("keeptoken")), 1)

    def _hold_read_lock(self):
        blocker = sqlite3.connect(str(self.database))
        blocker.execute("BEGIN")
        blocker.execute("SELECT COUNT(*) FROM files").fetchone()
        self.addCleanup(blocker.close)
        return blocker

    def _run_cli_subprocess(self, args, timeout=30):
        env = dict(
            os.environ,
            PYTHONPATH=str(PROJECT_ROOT),
            PYTHONDONTWRITEBYTECODE="1",
        )
        try:
            return subprocess.run(
                [sys.executable, "-m", "codefind"] + args,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                cwd=str(self.root),
                env=env,
                timeout=timeout,
            )
        except subprocess.TimeoutExpired:
            self.fail(f"CLI hung for more than {timeout}s: {args}")

    def test_clear_under_held_read_lock_errors_cleanly(self):
        (self.source / "big.txt").write_text("lorem ipsum\n" * 3000, encoding="utf-8")
        with CodeFind(self.database) as index:
            index.index(str(self.source))
        blocker = self._hold_read_lock()
        started = time.monotonic()
        completed = self._run_cli_subprocess(
            ["clear", "--database", str(self.database), "--json"]
        )
        elapsed = time.monotonic() - started
        blocker.rollback()
        self.assertEqual(completed.returncode, 1)
        self.assertEqual(completed.stdout, "")
        self.assertIn("error", json.loads(completed.stderr))
        self.assertLess(elapsed, 25)
        with CodeFind(self.database) as index:
            index.clear()
            self.assertEqual(index.status()["lines"], 0)

    def test_index_under_held_read_lock_errors_cleanly(self):
        target = self.source / "big.txt"
        target.write_text("oldtoken\n" * 3000, encoding="utf-8")
        with CodeFind(self.database) as index:
            index.index(str(self.source))
        target.write_text("newtoken\n" * 3000, encoding="utf-8")
        blocker = self._hold_read_lock()
        started = time.monotonic()
        completed = self._run_cli_subprocess(
            ["index", str(self.source), "--database", str(self.database), "--json"]
        )
        elapsed = time.monotonic() - started
        blocker.rollback()
        self.assertEqual(completed.returncode, 1)
        self.assertEqual(completed.stdout, "")
        self.assertIn("error", json.loads(completed.stderr))
        self.assertLess(elapsed, 25)
        with CodeFind(self.database) as index:
            result = index.index(str(self.source))
            self.assertEqual(result["changed"], 1)
            self.assertEqual(len(index.search("newtoken")), 3000)


class WindowsRootCaseAndNames(FixTestCase):
    @unittest.skipUnless(os.name == "nt", "Windows case semantics")
    def test_remove_case_variant_of_deleted_root(self):
        source = self.root / "Src"
        source.mkdir()
        (source / "a.txt").write_text("hello\n", encoding="utf-8")
        with CodeFind(self.database) as index:
            index.index(str(source))
            shutil.rmtree(source)
            result = index.remove(str(source).lower())
            self.assertEqual(result["removed"], 1)
            self.assertEqual(index.status()["roots"], [])

    @unittest.skipUnless(os.name == "nt", "surrogate names are creatable on Windows")
    def test_surrogate_filename_skipped_with_warning(self):
        (self.source / "ok.txt").write_text("goodtoken\n", encoding="utf-8")
        bad = self.source / "bad\ud800name.txt"
        bad.write_text("badtoken\n", encoding="utf-8")
        self.addCleanup(lambda: bad.unlink(missing_ok=True))
        with CodeFind(self.database) as index:
            result = index.index(str(self.source))
            self.assertEqual(result["changed"], 1)
            self.assertEqual(len(result["warnings"]), 1)
            self.assertIn("unsupported characters", result["warnings"][0])
            self.assertEqual(len(index.search("goodtoken")), 1)
            self.assertEqual(index.search("badtoken"), [])


class JsonFlagPosition(FixTestCase):
    def test_json_after_double_dash_is_not_a_flag(self):
        exit_code, stdout, stderr = run_cli(["search", "--bogus", "--", "--json"])
        self.assertEqual(exit_code, 2)
        self.assertEqual(stdout, "")
        self.assertFalse(stderr.lstrip().startswith("{"))

    def test_json_before_double_dash_is_a_flag(self):
        exit_code, stdout, stderr = run_cli(["search", "--json", "--bogus"])
        self.assertEqual(exit_code, 1)
        self.assertEqual(stdout, "")
        self.assertIn("error", json.loads(stderr))


class EmptyFolderRejected(FixTestCase):
    def test_index_empty_folder_is_an_error(self):
        exit_code, stdout, stderr = run_cli(
            ["index", "", "--database", str(self.database), "--json"]
        )
        self.assertEqual(exit_code, 1)
        self.assertEqual(stdout, "")
        self.assertIn("error", json.loads(stderr))

    def test_remove_empty_folder_is_an_error(self):
        exit_code, stdout, stderr = run_cli(
            ["remove", "", "--database", str(self.database), "--json"]
        )
        self.assertEqual(exit_code, 1)
        self.assertEqual(stdout, "")
        self.assertIn("error", json.loads(stderr))


class PhraseQuerySemantics(FixTestCase):
    def test_two_phrases_match_non_adjacent_words(self):
        (self.source / "a.txt").write_text("foo x bar\n", encoding="utf-8")
        with CodeFind(self.database) as index:
            index.index(str(self.source))
            hits = index.search('"foo" "bar"')
            self.assertEqual(len(hits), 1)

    def test_phrase_plus_word_keeps_adjacency(self):
        (self.source / "a.txt").write_text(
            "foo x bar\nfoo bar x\n", encoding="utf-8"
        )
        with CodeFind(self.database) as index:
            index.index(str(self.source))
            hits = index.search('"foo bar" x')
            self.assertEqual([hit[1] for hit in hits], [2])

    def test_single_phrase_and_doubled_quotes_still_work(self):
        (self.source / "a.txt").write_text(
            'hello world\nsay "hi" now\n', encoding="utf-8"
        )
        with CodeFind(self.database) as index:
            index.index(str(self.source))
            self.assertEqual(len(index.search('"hello world"')), 1)
            self.assertEqual(len(index.search('"say ""hi"" now"')), 1)
            self.assertEqual(len(index.search("hello world")), 1)


if __name__ == "__main__":
    unittest.main()
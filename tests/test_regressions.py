import contextlib
import io
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import codefind.core as core
from codefind.__main__ import main
from codefind.core import CodeFind
from codefind.ignore import IgnoreMatcher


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


class RegressionTestCase(unittest.TestCase):
    def setUp(self):
        self.temp_directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_directory.cleanup)
        self.root = Path(self.temp_directory.name)
        self.database = self.root / "index.sqlite3"
        self.source = self.root / "source"
        self.source.mkdir()

    def make_junction(self, link: Path, target: Path):
        completed = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link), str(target)],
            capture_output=True,
        )
        if completed.returncode != 0:
            self.skipTest("mklink /J is not available")
        self.addCleanup(
            subprocess.run,
            ["cmd", "/c", "rmdir", str(link)],
            capture_output=True,
        )


class FilesystemEdgeCases(RegressionTestCase):
    @unittest.skipUnless(os.name == "nt", "junctions are Windows-only")
    def test_junctions_are_skipped_like_symlinks(self):
        outside = self.root / "outside"
        outside.mkdir()
        (outside / "secret.txt").write_text("junctionneedle\n", encoding="utf-8")
        self.make_junction(self.source / "junc", outside)
        (self.source / "keep.txt").write_text("hello\n", encoding="utf-8")

        with CodeFind(self.database) as index:
            result = index.index(str(self.source))
            self.assertEqual(result["indexed"], 1)
            self.assertEqual(index.search("junctionneedle"), [])
            stored = [
                row[0] for row in index.connection.execute("SELECT path FROM files")
            ]
            for path in stored:
                self.assertTrue(Path(path).relative_to(self.source.resolve()))

    @unittest.skipUnless(os.name == "nt", "junctions are Windows-only")
    def test_junction_to_ancestor_does_not_loop(self):
        (self.source / "keep.txt").write_text("hello\n", encoding="utf-8")
        self.make_junction(self.source / "loop", self.source)

        with CodeFind(self.database) as index:
            result = index.index(str(self.source))
            self.assertEqual(result["indexed"], 1)
            second = index.index(str(self.source))
            self.assertEqual(second["unchanged"], 1)
            self.assertEqual(second["changed"], 0)

    def test_read_failure_does_not_create_phantom_file_row(self):
        target = self.source / "victim.txt"
        target.write_text("real content\n", encoding="utf-8")
        real_read_bytes = Path.read_bytes

        def flaky_read_bytes(self_path):
            if self_path.name == "victim.txt":
                raise OSError("simulated transient read failure")
            return real_read_bytes(self_path)

        with CodeFind(self.database) as index:
            with mock.patch.object(Path, "read_bytes", flaky_read_bytes):
                first = index.index(str(self.source))
            self.assertEqual(first["changed"], 0)
            self.assertEqual(len(first["warnings"]), 1)
            self.assertEqual(index.status()["files"], 0)

            second = index.index(str(self.source))
            self.assertEqual(second["changed"], 1)
            self.assertEqual(len(index.search("real")), 1)

    def test_read_failure_keeps_existing_row_and_recovers(self):
        target = self.source / "victim.txt"
        target.write_text("old content\n", encoding="utf-8")
        real_read_bytes = Path.read_bytes

        def flaky_read_bytes(self_path):
            if self_path.name == "victim.txt":
                raise OSError("simulated transient read failure")
            return real_read_bytes(self_path)

        with CodeFind(self.database) as index:
            index.index(str(self.source))
            target.write_text("new content that is longer\n", encoding="utf-8")
            with mock.patch.object(Path, "read_bytes", flaky_read_bytes):
                result = index.index(str(self.source))
            self.assertEqual(result["removed"], 0)
            self.assertEqual(len(result["warnings"]), 1)
            self.assertEqual(len(index.search("old")), 1)

            recovered = index.index(str(self.source))
            self.assertEqual(recovered["changed"], 1)
            self.assertEqual(len(index.search("longer")), 1)

    def test_walk_errors_warn_and_suppress_removals(self):
        sub = self.source / "sub"
        sub.mkdir()
        (sub / "a.txt").write_text("needle\n", encoding="utf-8")
        (self.source / "keep.txt").write_text("needle\n", encoding="utf-8")
        real_walk = os.walk

        def failing_walk(root, **kwargs):
            error = OSError("simulated directory read failure")
            error.filename = str(sub)
            kwargs["onerror"](error)
            yield str(root), ["sub"], ["keep.txt"]

        with CodeFind(self.database) as index:
            index.index(str(self.source))
            with mock.patch.object(core.os, "walk", failing_walk):
                result = index.index(str(self.source))
            self.assertEqual(result["removed"], 0)
            self.assertTrue(
                any("Could not read directory" in w for w in result["warnings"])
            )
            self.assertEqual(index.status()["files"], 2)
            self.assertEqual(len(index.search("needle")), 2)
        self.assertIs(core.os.walk, real_walk)

    def test_size_cap_skips_with_warning(self):
        (self.source / "big.txt").write_text("0123456789\n", encoding="utf-8")
        with mock.patch.object(core, "MAX_FILE_SIZE", 5):
            with CodeFind(self.database) as index:
                result = index.index(str(self.source))
        self.assertEqual(result["indexed"], 0)
        self.assertEqual(len(result["warnings"]), 1)
        self.assertIn("larger than", result["warnings"][0])

    def test_non_utf8_ignore_file_does_not_abort_indexing(self):
        (self.source / ".codefindignore").write_bytes(
            b"*.log\n# \xd6\xd0\xce\xc4\n"
        )
        (self.source / "keep.py").write_text("hello\n", encoding="utf-8")
        (self.source / "debug.log").write_text("hello\n", encoding="utf-8")
        with CodeFind(self.database) as index:
            result = index.index(str(self.source))
            self.assertEqual(result["changed"], 1)
            self.assertEqual(result["warnings"], [])
            hits = index.search("hello")
            self.assertEqual(len(hits), 1)
            self.assertEqual(Path(hits[0][0]).name, "keep.py")


class LineContentCases(RegressionTestCase):
    def test_form_feed_does_not_shift_line_numbers(self):
        (self.source / "ff.txt").write_bytes(b"alpha\fbeta\ngamma\n")
        with CodeFind(self.database) as index:
            index.index(str(self.source))
            hits = index.search("beta")
        self.assertEqual(hits[0][1], 1)
        self.assertEqual(hits[0][2], "alpha\fbeta")

    def test_unicode_separators_do_not_shift_line_numbers(self):
        (self.source / "ls.txt").write_text(
            "one\u2028two\nthree\n", encoding="utf-8"
        )
        (self.source / "nel.txt").write_text(
            "one\x85two\nthree\n", encoding="utf-8"
        )
        with CodeFind(self.database) as index:
            index.index(str(self.source))
            hits = index.search("two")
            three_hits = index.search("three")
        self.assertEqual([hit[1] for hit in hits], [1, 1])
        self.assertEqual([hit[1] for hit in three_hits], [2, 2])

    def test_crlf_and_cr_line_numbers(self):
        (self.source / "mixed.txt").write_bytes(b"a\r\nb\rc\n")
        with CodeFind(self.database) as index:
            index.index(str(self.source))
            self.assertEqual(index.search("c")[0][1], 3)
            self.assertEqual(index.status()["lines"], 3)

    def test_bom_is_stripped_from_first_line(self):
        (self.source / "bom.txt").write_bytes(b"\xef\xbb\xbfhello world\n")
        with CodeFind(self.database) as index:
            index.index(str(self.source))
            hits = index.search("hello")
        self.assertEqual(hits[0][2], "hello world")

    def test_empty_file_has_no_lines(self):
        (self.source / "empty.txt").write_bytes(b"")
        with CodeFind(self.database) as index:
            result = index.index(str(self.source))
            self.assertEqual(result["indexed"], 1)
            self.assertEqual(index.status()["lines"], 0)

    def test_trailing_newline_does_not_add_phantom_line(self):
        (self.source / "two.txt").write_text("one\ntwo\n", encoding="utf-8")
        with CodeFind(self.database) as index:
            index.index(str(self.source))
            self.assertEqual(index.status()["lines"], 2)


class IndexingMechanics(RegressionTestCase):
    def test_mtime_fast_path_skips_reading_unchanged_files(self):
        (self.source / "a.txt").write_text("hello\n", encoding="utf-8")
        with CodeFind(self.database) as index:
            index.index(str(self.source))
            with mock.patch.object(
                Path, "read_bytes", side_effect=AssertionError("file was re-read")
            ):
                result = index.index(str(self.source))
        self.assertEqual(result["unchanged"], 1)
        self.assertEqual(result["changed"], 0)

    def test_changed_file_is_read_exactly_once(self):
        (self.source / "a.txt").write_text("hello\n", encoding="utf-8")
        real_read_bytes = Path.read_bytes
        calls = []

        def counting_read_bytes(self_path):
            calls.append(self_path)
            return real_read_bytes(self_path)

        with CodeFind(self.database) as index:
            with mock.patch.object(Path, "read_bytes", counting_read_bytes):
                index.index(str(self.source))
        self.assertEqual(len(calls), 1)

    def test_same_content_with_new_mtime_stays_unchanged(self):
        target = self.source / "a.txt"
        target.write_text("hello\n", encoding="utf-8")
        with CodeFind(self.database) as index:
            index.index(str(self.source))
            stat = target.stat()
            os.utime(target, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000))
            result = index.index(str(self.source))
        self.assertEqual(result["unchanged"], 1)
        self.assertEqual(result["changed"], 0)

    def test_clear_vacuums_the_database(self):
        (self.source / "big.txt").write_text(
            "lorem ipsum dolor sit amet\n" * 20000, encoding="utf-8"
        )
        with CodeFind(self.database) as index:
            index.index(str(self.source))
            size_before = self.database.stat().st_size
            index.clear()
            size_after = self.database.stat().st_size
        self.assertLess(size_after, size_before // 2)

    def test_search_limit(self):
        (self.source / "a.txt").write_text(
            "needle one\nneedle two\nneedle three\n", encoding="utf-8"
        )
        with CodeFind(self.database) as index:
            index.index(str(self.source))
            self.assertEqual(len(index.search("needle", limit=2)), 2)
            self.assertEqual(len(index.search("needle")), 3)
            with self.assertRaises(ValueError):
                index.search("needle", limit=0)

    def test_default_database_is_in_cwd(self):
        old_cwd = os.getcwd()
        os.chdir(self.root)
        self.addCleanup(os.chdir, old_cwd)
        with CodeFind() as index:
            self.assertEqual(
                index.database, self.root.resolve() / ".codefind.sqlite3"
            )
        exit_code, stdout, _ = run_cli(["status", "--json"])
        self.assertEqual(exit_code, 0)
        payload = json.loads(stdout)
        self.assertEqual(
            payload["database"], str(self.root.resolve() / ".codefind.sqlite3")
        )


class RootManagement(RegressionTestCase):
    def test_overlapping_roots_do_not_flip_flop(self):
        parent = self.root / "parent"
        child = parent / "child"
        child.mkdir(parents=True)
        (parent / "a.log").write_text("token\n", encoding="utf-8")
        (child / "b.log").write_text("token\n", encoding="utf-8")
        (child / "c.txt").write_text("token\n", encoding="utf-8")

        with CodeFind(self.database) as index:
            index.index(str(parent))
            (child / ".codefindignore").write_text("*.log\n", encoding="utf-8")
            index.index(str(child))
            self.assertEqual(len(index.search("token")), 2)

            index.index(str(parent))
            hits = {
                Path(path).name for path, _, _ in index.search("token")
            }
            self.assertEqual(hits, {"a.log", "c.txt"})

    def test_remove_subcommand(self):
        (self.source / "a.txt").write_text("hello\n", encoding="utf-8")
        exit_code, _, _ = run_cli(
            ["index", str(self.source), "--database", str(self.database), "--json"]
        )
        self.assertEqual(exit_code, 0)
        exit_code, stdout, stderr = run_cli(
            ["remove", str(self.source), "--database", str(self.database), "--json"]
        )
        self.assertEqual(exit_code, 0)
        self.assertEqual(stderr, "")
        payload = json.loads(stdout)
        self.assertEqual(payload, {"removed": 1, "root": str(self.source.resolve())})
        _, stdout, _ = run_cli(
            ["status", "--database", str(self.database), "--json"]
        )
        status = json.loads(stdout)
        self.assertEqual(status["files"], 0)
        self.assertEqual(status["roots"], [])

    def test_remove_unknown_root_is_an_error(self):
        exit_code, stdout, stderr = run_cli(
            ["remove", str(self.source), "--database", str(self.database), "--json"]
        )
        self.assertEqual(exit_code, 1)
        self.assertEqual(stdout, "")
        self.assertIn("error", json.loads(stderr))

    def test_remove_keeps_files_owned_by_other_roots(self):
        parent = self.root / "parent"
        child = parent / "child"
        child.mkdir(parents=True)
        (parent / "a.txt").write_text("token\n", encoding="utf-8")
        (child / "b.txt").write_text("token\n", encoding="utf-8")
        with CodeFind(self.database) as index:
            index.index(str(parent))
            index.index(str(child))
            result = index.remove(str(parent))
            self.assertEqual(result["removed"], 1)
            self.assertEqual(index.status()["roots"], [str(child.resolve())])
            self.assertEqual(len(index.search("token")), 1)

    def test_status_prunes_deleted_roots(self):
        (self.source / "a.txt").write_text("hello\n", encoding="utf-8")
        with CodeFind(self.database) as index:
            index.index(str(self.source))
            shutil.rmtree(self.source)
            status = index.status()
        self.assertEqual(status["roots"], [])
        self.assertEqual(status["files"], 0)
        self.assertEqual(status["lines"], 0)


class CliErrorContract(RegressionTestCase):
    def test_argparse_error_with_json_is_json_and_exit_1(self):
        exit_code, stdout, stderr = run_cli(["status", "--bogus", "--json"])
        self.assertEqual(exit_code, 1)
        self.assertEqual(stdout, "")
        payload = json.loads(stderr)
        self.assertIn("error", payload)

    def test_argparse_error_without_json_keeps_exit_2(self):
        exit_code, stdout, stderr = run_cli(["status", "--bogus"])
        self.assertEqual(exit_code, 2)
        self.assertEqual(stdout, "")
        self.assertFalse(stderr.lstrip().startswith("{"))

    def test_corrupt_database_json_error_and_no_leaked_connection(self):
        bad = self.root / "bad.sqlite3"
        bad.write_bytes(b"this is not a sqlite database at all")
        exit_code, stdout, stderr = run_cli(
            ["status", "--database", str(bad), "--json"]
        )
        self.assertEqual(exit_code, 1)
        self.assertEqual(stdout, "")
        self.assertIn("error", json.loads(stderr))
        bad.unlink()

    def test_corrupt_database_human_error(self):
        bad = self.root / "bad.sqlite3"
        bad.write_bytes(b"this is not a sqlite database at all")
        exit_code, stdout, stderr = run_cli(
            ["status", "--database", str(bad)]
        )
        self.assertEqual(exit_code, 1)
        self.assertEqual(stdout, "")
        self.assertTrue(stderr.startswith("Error: "))
        bad.unlink()

    def test_database_flag_is_honored(self):
        (self.source / "a.txt").write_text("hello\n", encoding="utf-8")
        exit_code, stdout, _ = run_cli(
            ["index", str(self.source), "--database", str(self.database), "--json"]
        )
        self.assertEqual(exit_code, 0)
        self.assertEqual(json.loads(stdout)["changed"], 1)
        exit_code, stdout, _ = run_cli(
            ["search", "hello", "--database", str(self.database), "--json"]
        )
        self.assertEqual(exit_code, 0)
        self.assertEqual(json.loads(stdout)["count"], 1)
        self.assertTrue(self.database.exists())

    def test_search_limit_flag(self):
        (self.source / "a.txt").write_text(
            "needle one\nneedle two\nneedle three\n", encoding="utf-8"
        )
        run_cli(
            ["index", str(self.source), "--database", str(self.database), "--json"]
        )
        exit_code, stdout, _ = run_cli(
            ["search", "needle", "--limit", "2",
             "--database", str(self.database), "--json"]
        )
        self.assertEqual(exit_code, 0)
        self.assertEqual(json.loads(stdout)["count"], 2)
        exit_code, _, stderr = run_cli(
            ["search", "needle", "--limit", "0",
             "--database", str(self.database), "--json"]
        )
        self.assertEqual(exit_code, 1)
        self.assertIn("error", json.loads(stderr))

    def test_index_warnings_in_json_and_stderr(self):
        (self.source / "big.txt").write_text("0123456789\n", encoding="utf-8")
        with mock.patch.object(core, "MAX_FILE_SIZE", 5):
            exit_code, stdout, stderr = run_cli(
                ["index", str(self.source), "--database", str(self.database), "--json"]
            )
            self.assertEqual(exit_code, 0)
            payload = json.loads(stdout)
            self.assertEqual(len(payload["warnings"]), 1)
            self.assertEqual(stderr, "")
            exit_code, stdout, stderr = run_cli(
                ["index", str(self.source), "--database", str(self.database)]
            )
            self.assertEqual(exit_code, 0)
            self.assertIn("Warning:", stderr)

    def test_remove_human_output(self):
        (self.source / "a.txt").write_text("hello\n", encoding="utf-8")
        run_cli(
            ["index", str(self.source), "--database", str(self.database), "--json"]
        )
        exit_code, stdout, stderr = run_cli(
            ["remove", str(self.source), "--database", str(self.database)]
        )
        self.assertEqual(exit_code, 0)
        self.assertEqual(stderr, "")
        self.assertEqual(
            stdout, f"Removed 1 files for root {self.source.resolve()}\n"
        )


class IgnoreGuardCases(unittest.TestCase):
    def test_pathological_multi_double_star_is_literal(self):
        matcher = IgnoreMatcher(["**a**a**a**a**a**b"])
        self.assertTrue(matcher.is_ignored("**a**a**a**a**a**b"))
        self.assertFalse(matcher.is_ignored("aaab"))
        self.assertFalse(matcher.is_ignored("a" * 100 + "c"))

    def test_three_double_stars_still_match(self):
        matcher = IgnoreMatcher(["**/x/**/y/**/z.txt"])
        self.assertTrue(matcher.is_ignored("x/y/z.txt"))
        self.assertTrue(matcher.is_ignored("a/x/b/y/c/z.txt"))
        self.assertFalse(matcher.is_ignored("x/y/q.txt"))

    def test_star_runs_collapse_to_double_star(self):
        matcher = IgnoreMatcher(["***.log"])
        self.assertTrue(matcher.is_ignored("app.log"))
        self.assertTrue(matcher.is_ignored("a/b/app.log"))
        self.assertFalse(matcher.is_ignored("app.log.bak"))


if __name__ == "__main__":
    unittest.main()

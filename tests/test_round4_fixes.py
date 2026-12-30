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
import warnings
from pathlib import Path
from unittest import mock

import codefind.core as core
from codefind.__main__ import main
from codefind.core import CodeFind, _strip_extended_prefix
from codefind.ignore import IgnoreMatcher, _compile_glob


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


class Round4TestCase(unittest.TestCase):
    def setUp(self):
        self.temp_directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_directory.cleanup)
        self.root = Path(self.temp_directory.name)
        self.database = self.root / "index.sqlite3"
        self.source = self.root / "source"
        self.source.mkdir()

    def make_proxy(self, connection, execute_hook=None, exit_hook=None):
        class ConnProxy:
            def __getattr__(self, name):
                return getattr(connection, name)

            def execute(self, sql, *args, **kwargs):
                if execute_hook is not None:
                    execute_hook(sql)
                return connection.execute(sql, *args, **kwargs)

            def __enter__(self):
                connection.__enter__()
                return self

            def __exit__(self, *exc):
                result = connection.__exit__(*exc)
                if exit_hook is not None:
                    exit_hook()
                return result

        return ConnProxy()


class DurabilityReconciliation(Round4TestCase):
    def _index_two_files(self):
        (self.source / "a.txt").write_text("alphatoken\n" * 3000, encoding="utf-8")
        (self.source / "b.txt").write_text("betatoken\n" * 3000, encoding="utf-8")
        index = CodeFind(self.database)
        index.index(str(self.source))
        return index

    def test_interrupted_clear_reconciles_on_next_index(self):
        index = self._index_two_files()
        self.addCleanup(index.close)
        real_conn = index.connection

        def crash_on_files_delete(sql):
            if sql.strip() == "DELETE FROM files":
                raise RuntimeError("simulated crash after lines cleared")

        index.connection = self.make_proxy(real_conn, execute_hook=crash_on_files_delete)
        with self.assertRaises(RuntimeError):
            index.clear()
        index.connection = real_conn
        self.assertEqual(index.status()["lines"], 0)
        self.assertEqual(index.status()["files"], 2)

        result = index.index(str(self.source))
        self.assertEqual(result["changed"], 2)
        self.assertEqual(len(index.search("alphatoken")), 3000)
        self.assertEqual(len(index.search("betatoken")), 3000)

    def test_locked_mid_clear_reconciles_on_next_index(self):
        index = self._index_two_files()
        self.addCleanup(index.close)
        real_conn = index.connection
        state = {"batches": 0}

        def lock_on_second_batch(sql):
            if sql.strip().startswith("DELETE FROM lines WHERE rowid IN"):
                state["batches"] += 1
                if state["batches"] == 2:
                    raise sqlite3.OperationalError("database is locked")

        index.connection = self.make_proxy(real_conn, execute_hook=lock_on_second_batch)
        with self.assertRaises(sqlite3.OperationalError):
            index.clear()
        index.connection = real_conn
        self.assertEqual(index.status()["files"], 2)
        self.assertEqual(index.status()["lines"], 4000)

        result = index.index(str(self.source))
        self.assertEqual(result["changed"], 2)
        self.assertEqual(len(index.search("alphatoken")), 3000)
        self.assertEqual(len(index.search("betatoken")), 3000)

    def test_crash_in_removal_path_reconciles(self):
        target = self.source / "data.txt"
        target.write_text("secrettoken\n", encoding="utf-8")
        ignore_file = self.source / ".codefindignore"
        ignore_file.write_text("", encoding="utf-8")
        index = CodeFind(self.database)
        self.addCleanup(index.close)
        index.index(str(self.source))
        ignore_file.write_text("data.txt\n", encoding="utf-8")

        original = CodeFind._delete_lines

        def crashing(self_inner, path_text):
            original(self_inner, path_text)
            if path_text == str(target):
                raise RuntimeError("simulated crash after line-delete commit")

        with mock.patch.object(CodeFind, "_delete_lines", crashing):
            with self.assertRaises(RuntimeError):
                index.index(str(self.source))

        ignore_file.write_text("", encoding="utf-8")
        result = index.index(str(self.source))
        self.assertEqual(result["changed"], 2)
        self.assertEqual(len(index.search("secrettoken")), 1)

    def test_interrupted_remove_reconciles(self):
        (self.source / "big.txt").write_text("remtoken\n" * 5000, encoding="utf-8")
        index = CodeFind(self.database)
        self.addCleanup(index.close)
        index.index(str(self.source))

        original = CodeFind._delete_lines

        def crashing(self_inner, path_text):
            original(self_inner, path_text)
            raise RuntimeError("simulated crash mid-remove")

        with mock.patch.object(CodeFind, "_delete_lines", crashing):
            with self.assertRaises(RuntimeError):
                index.remove(str(self.source))

        result = index.index(str(self.source))
        self.assertEqual(result["changed"], 1)
        self.assertEqual(len(index.search("remtoken")), 5000)

    def test_legacy_database_missing_lines_is_healed(self):
        import hashlib

        target = self.source / "a.txt"
        target.write_text("legacytoken\n", encoding="utf-8")
        data = target.read_bytes()
        connection = sqlite3.connect(str(self.database))
        connection.executescript(
            """
            CREATE TABLE roots(path TEXT PRIMARY KEY);
            CREATE TABLE files(path TEXT PRIMARY KEY, sha256 TEXT NOT NULL, size INTEGER NOT NULL);
            CREATE VIRTUAL TABLE lines USING fts5(path UNINDEXED, line_number UNINDEXED, text);
            """
        )
        connection.execute("INSERT INTO roots VALUES (?)", (str(self.source.resolve()),))
        connection.execute(
            "INSERT INTO files VALUES (?, ?, ?)",
            (str(target), hashlib.sha256(data).hexdigest(), len(data)),
        )
        connection.commit()
        connection.close()

        with CodeFind(self.database) as index:
            result = index.index(str(self.source))
            self.assertEqual(result["changed"], 1)
            self.assertEqual(len(index.search("legacytoken")), 1)

    def test_dirty_marker_cleared_after_success_and_fast_path_restored(self):
        (self.source / "a.txt").write_text("hello\n", encoding="utf-8")
        with CodeFind(self.database) as index:
            index.index(str(self.source))
            dirty = index.connection.execute(
                "SELECT value FROM meta WHERE key = 'dirty'"
            ).fetchone()[0]
            self.assertEqual(dirty, "0")
            result = index.index(str(self.source))
            self.assertEqual(result["unchanged"], 1)
            self.assertEqual(result["changed"], 0)

    def test_real_process_kill_mid_clear_reconciles(self):
        for n in range(30):
            (self.source / f"f{n}.txt").write_text("killtoken\n" * 6000, encoding="utf-8")
        total = 30 * 6000
        with CodeFind(self.database) as index:
            index.index(str(self.source))
        env = dict(
            os.environ,
            PYTHONPATH=str(PROJECT_ROOT),
            PYTHONDONTWRITEBYTECODE="1",
        )
        caught_partial = False
        for _ in range(4):
            process = subprocess.Popen(
                [sys.executable, "-m", "codefind", "clear",
                 "--database", str(self.database)],
                env=env, cwd=str(self.root),
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            time.sleep(0.3)
            if process.poll() is None:
                process.kill()
                process.wait(timeout=10)
            connection = sqlite3.connect(str(self.database))
            files = connection.execute("SELECT COUNT(*) FROM files").fetchone()[0]
            lines = connection.execute("SELECT COUNT(*) FROM lines").fetchone()[0]
            connection.close()
            if files > 0 and lines < total:
                caught_partial = True
                break
            with CodeFind(self.database) as index:
                index.index(str(self.source))
        if not caught_partial:
            self.skipTest("could not interrupt clear mid-run on this machine")
        with CodeFind(self.database) as index:
            result = index.index(str(self.source))
            self.assertEqual(result["changed"], 30)
            self.assertEqual(len(index.search("killtoken")), total)


class SingleWriterLock(Round4TestCase):
    def test_second_writer_gets_clean_error_and_lock_is_released(self):
        (self.source / "a.txt").write_text("hello\n", encoding="utf-8")
        with CodeFind(self.database) as first:
            first.index(str(self.source))
            with first._writer_lock():
                with CodeFind(self.database) as second:
                    with self.assertRaises(sqlite3.OperationalError) as caught:
                        second.index(str(self.source))
                    self.assertIn("Another codefind process", str(caught.exception))
                    with self.assertRaises(sqlite3.OperationalError):
                        second.clear()
                    with self.assertRaises(sqlite3.OperationalError):
                        second.remove(str(self.source))
            with CodeFind(self.database) as third:
                result = third.index(str(self.source))
                self.assertEqual(result["indexed"], 1)
                self.assertEqual(result["unchanged"], 1)

    def test_status_pruning_skipped_while_writer_lock_held(self):
        (self.source / "a.txt").write_text("hello\n", encoding="utf-8")
        with CodeFind(self.database) as index:
            index.index(str(self.source))
            shutil.rmtree(self.source)
            with index._writer_lock():
                status = index.status()
            self.assertEqual(status["roots"], [str(self.source.resolve())])
            self.assertEqual(status["files"], 1)
            status = index.status()
            self.assertEqual(status["roots"], [])
            self.assertEqual(status["files"], 0)

    def test_rowid_guard_protects_other_files_rows(self):
        x_file = self.source / "x.txt"
        x_file.write_text("xtoken\n" * 4000, encoding="utf-8")
        with CodeFind(self.database) as index:
            index.index(str(self.source))
            real_conn = index.connection
            x_path = str(x_file)
            state = {"batches": 0}

            def reuse_rowids_after_first_batch():
                state["batches"] += 1
                if state["batches"] != 1:
                    return
                with real_conn:
                    real_conn.execute("DELETE FROM lines WHERE path = ?", (x_path,))
                with real_conn:
                    real_conn.executemany(
                        "INSERT INTO lines(path, line_number, text) VALUES (?, ?, ?)",
                        (("z.txt", n, "ztoken") for n in range(1, 4001)),
                    )

            index.connection = self.make_proxy(
                real_conn, exit_hook=reuse_rowids_after_first_batch
            )
            index._delete_lines(x_path)
            index.connection = real_conn
            z_count = real_conn.execute(
                "SELECT COUNT(*) FROM lines WHERE path = 'z.txt'"
            ).fetchone()[0]
            x_count = real_conn.execute(
                "SELECT COUNT(*) FROM lines WHERE path = ?", (x_path,)
            ).fetchone()[0]
            self.assertEqual(z_count, 4000)
            self.assertEqual(x_count, 0)


class IgnoreLiteralFixes(unittest.TestCase):
    def test_invalid_class_with_metachars_is_fully_literal(self):
        for pattern in ["[z-a*]", "[z-a?]", "[!z-a?]", "[z-a*"]:
            matcher = IgnoreMatcher([pattern])
            self.assertTrue(matcher.is_ignored(pattern), pattern)
            self.assertFalse(matcher.is_ignored("[z-aXYZ]"), pattern)
            self.assertFalse(matcher.is_ignored("[z-aQ]"), pattern)
            self.assertFalse(matcher.is_ignored("[!z-aQ]"), pattern)

    def test_valid_classes_with_metachars_still_work(self):
        self.assertTrue(_compile_glob("[*]").match("*"))
        self.assertFalse(_compile_glob("[*]").match("a"))
        self.assertTrue(_compile_glob("[?]").match("?"))
        self.assertFalse(_compile_glob("[?]").match("a"))
        self.assertTrue(_compile_glob("[a*]").match("*"))
        self.assertFalse(_compile_glob("[a*]").match("b"))

    def test_literal_guard_matches_original_not_collapsed_text(self):
        matcher = IgnoreMatcher(["***a***a***a***a***b"])
        self.assertTrue(matcher.is_ignored("***a***a***a***a***b"))
        self.assertFalse(matcher.is_ignored("**a**a**a**a**b"))
        self.assertFalse(matcher.is_ignored("aaab"))

    def test_collapse_still_applies_below_guard(self):
        matcher = IgnoreMatcher(["***.log"])
        self.assertTrue(matcher.is_ignored("app.log"))
        self.assertFalse(matcher.is_ignored("app.log.bak"))

    def test_raw_star_runs_count_toward_guard(self):
        matcher = IgnoreMatcher(["****a****b"])
        self.assertTrue(matcher.is_ignored("****a****b"))
        self.assertFalse(matcher.is_ignored("ab"))


class CliContractFixes(Round4TestCase):
    def test_json_equals_value_triggers_json_usage_errors(self):
        exit_code, stdout, stderr = run_cli(
            ["search", "hello", "--json=true", "--database", str(self.database)]
        )
        self.assertEqual(exit_code, 1)
        self.assertEqual(stdout, "")
        self.assertIn("error", json.loads(stderr))

    def test_abbreviated_flags_are_rejected(self):
        exit_code, stdout, stderr = run_cli(["status", "--js"])
        self.assertEqual(exit_code, 2)
        self.assertEqual(stdout, "")
        self.assertFalse(stderr.lstrip().startswith("{"))
        exit_code, _, stderr = run_cli(["status", "--data", "x.sqlite3"])
        self.assertEqual(exit_code, 2)
        self.assertFalse(stderr.lstrip().startswith("{"))

    def test_version_flag(self):
        exit_code, stdout, stderr = run_cli(["--version"])
        self.assertEqual(exit_code, 0)
        self.assertEqual(stdout.strip(), "codefind 0.1.0")

    def test_nul_query_rejected_with_clear_message(self):
        (self.source / "a.txt").write_text("hello\n", encoding="utf-8")
        with CodeFind(self.database) as index:
            index.index(str(self.source))
            with self.assertRaises(ValueError) as caught:
                index.search("a\x00b")
            self.assertIn("NUL", str(caught.exception))
        exit_code, stdout, stderr = run_cli(
            ["search", "a\x00b", "--database", str(self.database), "--json"]
        )
        self.assertEqual(exit_code, 1)
        self.assertEqual(stdout, "")
        self.assertIn("NUL", json.loads(stderr)["error"])

    def test_status_database_field_is_absolute(self):
        old_cwd = os.getcwd()
        os.chdir(self.root)
        self.addCleanup(os.chdir, old_cwd)
        exit_code, stdout, _ = run_cli(["status", "--database", "rel.sqlite3", "--json"])
        self.assertEqual(exit_code, 0)
        database = json.loads(stdout)["database"]
        self.assertTrue(os.path.isabs(database))
        self.assertEqual(database, str(self.root / "rel.sqlite3"))


class RootPathFixes(Round4TestCase):
    def test_strip_extended_prefix(self):
        self.assertEqual(_strip_extended_prefix("\\\\?\\C:\\x"), "C:\\x")
        self.assertEqual(
            _strip_extended_prefix("\\\\?\\UNC\\server\\share\\x"),
            "\\\\server\\share\\x",
        )
        self.assertEqual(_strip_extended_prefix("C:\\x"), "C:\\x")
        self.assertEqual(_strip_extended_prefix("\\\\server\\share"), "\\\\server\\share")

    @unittest.skipUnless(os.name == "nt", "extended-length prefixes are Windows-only")
    def test_extended_prefix_and_plain_path_are_one_root(self):
        (self.source / "a.txt").write_text("pfxtoken\n", encoding="utf-8")
        with CodeFind(self.database) as index:
            index.index(str(self.source))
            index.index("\\\\?\\" + str(self.source))
            status = index.status()
            self.assertEqual(len(status["roots"]), 1)
            self.assertEqual(status["files"], 1)
            self.assertEqual(len(index.search("pfxtoken")), 1)
            result = index.remove("\\\\?\\" + str(self.source))
            self.assertEqual(result["removed"], 1)
            self.assertEqual(index.status()["roots"], [])

    def test_vanished_child_root_pruned_on_parent_index(self):
        parent = self.root / "parent"
        child = parent / "child"
        child.mkdir(parents=True)
        (parent / "a.txt").write_text("parenttoken\n", encoding="utf-8")
        (child / "b.txt").write_text("childtoken\n", encoding="utf-8")
        with CodeFind(self.database) as index:
            index.index(str(parent))
            index.index(str(child))
            shutil.rmtree(child)
            result = index.index(str(parent))
            self.assertEqual(result["removed"], 1)
            self.assertEqual(len(index.search("childtoken")), 0)
            self.assertEqual(len(index.search("parenttoken")), 1)
            self.assertEqual(index.status()["roots"], [str(parent.resolve())])


class DatabaseFileSkipping(Round4TestCase):
    def test_database_and_lock_files_inside_indexed_root_are_skipped(self):
        database = self.source / "inside.sqlite3"
        (self.source / "a.txt").write_text("insidetoken\n", encoding="utf-8")
        with CodeFind(database) as index:
            result = index.index(str(self.source))
            self.assertEqual(result["warnings"], [])
            self.assertEqual(result["indexed"], 1)
            stored = {
                Path(row[0]).name
                for row in index.connection.execute("SELECT path FROM files")
            }
            self.assertEqual(stored, {"a.txt"})
            again = index.index(str(self.source))
            self.assertEqual(again["unchanged"], 1)
            self.assertEqual(again["warnings"], [])


class VacuumFailureWarning(Round4TestCase):
    def test_vacuum_failure_warns_but_clear_succeeds(self):
        (self.source / "a.txt").write_text("vactoken\n" * 10, encoding="utf-8")
        with CodeFind(self.database) as index:
            index.index(str(self.source))
            real_conn = index.connection

            def fail_vacuum(sql):
                if sql.strip() == "VACUUM":
                    raise sqlite3.OperationalError("database is locked")

            index.connection = self.make_proxy(real_conn, execute_hook=fail_vacuum)
            with warnings.catch_warnings(record=True) as caught:
                warnings.simplefilter("always")
                removed = index.clear()
            index.connection = real_conn
            self.assertEqual(removed, 1)
            self.assertEqual(len(caught), 1)
            self.assertIn("VACUUM", str(caught[0].message))
            status = index.status()
            self.assertEqual(status["files"], 0)
            self.assertEqual(status["lines"], 0)
            self.assertEqual(status["roots"], [])


if __name__ == "__main__":
    unittest.main()

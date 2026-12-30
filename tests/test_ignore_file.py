import tempfile
import unittest
from pathlib import Path

from codefind.core import CodeFind
from codefind.ignore import IGNORE_FILE_NAME, IgnoreMatcher


class IgnoreMatcherTests(unittest.TestCase):
    def test_comments_blank_lines_and_empty_patterns(self):
        matcher = IgnoreMatcher(
            [
                "",
                "   ",
                "# full line comment",
                "  # indented comment",
                "/",
                "///",
                "  *.log  ",
            ]
        )
        self.assertEqual(len(matcher), 1)
        self.assertTrue(matcher.is_ignored("app.log"))
        self.assertTrue(matcher.is_ignored("nested/app.log"))
        self.assertFalse(matcher.is_ignored("app.log.bak"))

    def test_glob_wildcards_and_character_classes(self):
        matcher = IgnoreMatcher(
            [
                "file?.txt",
                "part[0-9].py",
                "note[!0-9].md",
                "weird[unclosed.txt",
                "literal[]a].txt",
            ]
        )
        self.assertTrue(matcher.is_ignored("file1.txt"))
        self.assertTrue(matcher.is_ignored("dir/filea.txt"))
        self.assertFalse(matcher.is_ignored("file10.txt"))
        self.assertFalse(matcher.is_ignored("file.txt"))

        self.assertTrue(matcher.is_ignored("part3.py"))
        self.assertFalse(matcher.is_ignored("parta.py"))

        self.assertTrue(matcher.is_ignored("notea.md"))
        self.assertFalse(matcher.is_ignored("note5.md"))
        self.assertFalse(matcher.is_ignored("note/.md"))

        self.assertTrue(matcher.is_ignored("weird[unclosed.txt"))
        self.assertTrue(matcher.is_ignored("literal].txt"))
        self.assertTrue(matcher.is_ignored("literala.txt"))

    def test_anchoring_and_directory_only_rules(self):
        matcher = IgnoreMatcher(
            [
                "/root.txt",
                "/logs/",
                "cache/",
                "generated/*.py",
            ]
        )
        self.assertTrue(matcher.is_ignored("root.txt", is_dir=False))
        self.assertFalse(matcher.is_ignored("sub/root.txt", is_dir=False))

        self.assertTrue(matcher.is_ignored("logs", is_dir=True))
        self.assertFalse(matcher.is_ignored("logs", is_dir=False))
        self.assertFalse(matcher.is_ignored("sub/logs", is_dir=True))

        self.assertTrue(matcher.is_ignored("cache", is_dir=True))
        self.assertTrue(matcher.is_ignored("a/b/cache", is_dir=True))
        self.assertFalse(matcher.is_ignored("cache", is_dir=False))

        self.assertTrue(matcher.is_ignored("generated/output.py", is_dir=False))
        self.assertFalse(matcher.is_ignored("generated/sub/output.py", is_dir=False))
        self.assertFalse(matcher.is_ignored("src/generated/output.py", is_dir=False))

    def test_double_star_and_backslash_normalization(self):
        matcher = IgnoreMatcher(
            [
                "generated/**/*.py",
                "**/tmp/",
                "out\\**",
                "sub\\skip.txt",
            ]
        )
        self.assertTrue(matcher.is_ignored("generated/a.py"))
        self.assertTrue(matcher.is_ignored("generated/one/a.py"))
        self.assertTrue(matcher.is_ignored("generated/one/two/a.py"))
        self.assertFalse(matcher.is_ignored("other/generated/a.py"))

        self.assertTrue(matcher.is_ignored("tmp", is_dir=True))
        self.assertTrue(matcher.is_ignored("a/tmp", is_dir=True))
        self.assertTrue(matcher.is_ignored("a/b/tmp", is_dir=True))
        self.assertFalse(matcher.is_ignored("tmp", is_dir=False))

        self.assertTrue(matcher.is_ignored("out/file.txt"))
        self.assertTrue(matcher.is_ignored("out/nested/file.txt"))
        self.assertTrue(matcher.is_ignored("sub/skip.txt"))

    def test_case_sensitive_matching(self):
        matcher = IgnoreMatcher(["*.log", "Cache/"])
        self.assertTrue(matcher.is_ignored("app.log"))
        self.assertFalse(matcher.is_ignored("app.LOG"))
        self.assertTrue(matcher.is_ignored("Cache", is_dir=True))
        self.assertFalse(matcher.is_ignored("cache", is_dir=True))

    def test_invalid_character_classes_treated_as_literal(self):
        matcher = IgnoreMatcher(
            [
                "[z-a]",
                "[[z-a]]",
                "[!z-a]",
                "prefix[z-a]*.txt",
                "[z-a][0-9].txt",
            ]
        )
        self.assertTrue(matcher.is_ignored("[z-a]"))
        self.assertFalse(matcher.is_ignored("b"))

        self.assertTrue(matcher.is_ignored("[[z-a]]"))
        self.assertFalse(matcher.is_ignored("[b]"))

        self.assertTrue(matcher.is_ignored("[!z-a]"))
        self.assertFalse(matcher.is_ignored("x"))

        self.assertTrue(matcher.is_ignored("prefix[z-a]123.txt"))
        self.assertFalse(matcher.is_ignored("prefixa123.txt"))

        self.assertTrue(matcher.is_ignored("[z-a]5.txt"))
        self.assertFalse(matcher.is_ignored("[z-a]x.txt"))

    def test_indexing_survives_invalid_character_class_in_ignore_file(self):
        source = tempfile.TemporaryDirectory()
        self.addCleanup(source.cleanup)
        source_path = Path(source.name)
        db_path = source_path / "index.sqlite3"
        project = source_path / "project"
        project.mkdir()
        (project / IGNORE_FILE_NAME).write_text("[z-a]\n[[z-a]]\n", encoding="utf-8")
        (project / "keep.py").write_text("hello\n", encoding="utf-8")
        (project / "[z-a]").write_text("literal match\n", encoding="utf-8")

        with CodeFind(db_path) as index:
            result = index.index(str(project))
            self.assertEqual(result["indexed"], 2)
            rows = index.connection.execute("SELECT path FROM files").fetchall()
            rel_paths = {Path(row[0]).relative_to(project.resolve()).as_posix() for row in rows}
            self.assertEqual(rel_paths, {IGNORE_FILE_NAME, "keep.py"})


class CodeFindIgnoreIntegrationTests(unittest.TestCase):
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

    def _indexed_rel_paths(self) -> set[str]:
        rows = self.index.connection.execute("SELECT path FROM files").fetchall()
        root_resolved = self.source.resolve()
        return {Path(row[0]).relative_to(root_resolved).as_posix() for row in rows}

    def test_absent_ignore_file_preserves_existing_behavior(self):
        (self.source / "keep.py").write_text("needle\n", encoding="utf-8")
        (self.source / "debug.log").write_text("needle\n", encoding="utf-8")
        ignored_dir = self.source / "node_modules"
        ignored_dir.mkdir()
        (ignored_dir / "pkg.js").write_text("needle\n", encoding="utf-8")

        result = self.index.index(str(self.source))
        self.assertEqual(result["indexed"], 2)
        self.assertEqual(self._indexed_rel_paths(), {"keep.py", "debug.log"})

    def test_skips_matching_files_directories_and_preserves_builtins(self):
        ignore_content = (
            "# Skip logs and generated output\r\n"
            "\r\n"
            "*.log\r\n"
            "/root_only.txt\r\n"
            "cache/\r\n"
            "generated/**/*.py\r\n"
            "out\\**\r\n"
        )
        (self.source / IGNORE_FILE_NAME).write_bytes(b"\xef\xbb\xbf" + ignore_content.encode("utf-8"))

        (self.source / "keep.py").write_text("needle\n", encoding="utf-8")
        (self.source / "debug.log").write_text("needle\n", encoding="utf-8")
        (self.source / "root_only.txt").write_text("needle\n", encoding="utf-8")

        nested = self.source / "nested"
        nested.mkdir()
        (nested / "root_only.txt").write_text("needle\n", encoding="utf-8")
        (nested / "trace.log").write_text("needle\n", encoding="utf-8")
        (nested / "cache").write_text("needle\n", encoding="utf-8")

        root_cache = self.source / "cache"
        root_cache.mkdir()
        (root_cache / "item.txt").write_text("needle\n", encoding="utf-8")

        gen = self.source / "generated" / "sub"
        gen.mkdir(parents=True)
        (gen / "auto.py").write_text("needle\n", encoding="utf-8")
        (gen / "notes.md").write_text("needle\n", encoding="utf-8")

        out = self.source / "out" / "nested"
        out.mkdir(parents=True)
        (out / "artifact.txt").write_text("needle\n", encoding="utf-8")

        git_dir = self.source / ".git"
        git_dir.mkdir()
        (git_dir / "config").write_text("needle\n", encoding="utf-8")

        build_dir = self.source / "build"
        build_dir.mkdir()
        (build_dir / "bundle.js").write_text("needle\n", encoding="utf-8")

        self.index.index(str(self.source))
        self.assertEqual(
            self._indexed_rel_paths(),
            {
                IGNORE_FILE_NAME,
                "keep.py",
                "nested/root_only.txt",
                "nested/cache",
                "generated/sub/notes.md",
            },
        )
        # Ensure built-ins and ignored files are absent from FTS search results
        results = self.index.search("needle")
        result_paths = {Path(path).relative_to(self.source.resolve()).as_posix() for path, _, _ in results}
        self.assertEqual(
            result_paths,
            {
                "keep.py",
                "nested/root_only.txt",
                "nested/cache",
                "generated/sub/notes.md",
            },
        )

    def test_reindex_updates_when_ignore_file_changes(self):
        keep = self.source / "keep.py"
        temp = self.source / "temp.log"
        sub = self.source / "scratch"
        sub.mkdir()
        sub_file = sub / "note.txt"
        keep.write_text("token\n", encoding="utf-8")
        temp.write_text("token\n", encoding="utf-8")
        sub_file.write_text("token\n", encoding="utf-8")

        self.index.index(str(self.source))
        self.assertEqual(self._indexed_rel_paths(), {"keep.py", "temp.log", "scratch/note.txt"})

        ignore_file = self.source / IGNORE_FILE_NAME
        ignore_file.write_text("*.log\nscratch/\n", encoding="utf-8")
        result = self.index.index(str(self.source))
        self.assertEqual(result["removed"], 2)
        self.assertEqual(self._indexed_rel_paths(), {IGNORE_FILE_NAME, "keep.py"})
        self.assertEqual(len(self.index.search("token")), 1)

        ignore_file.write_text("", encoding="utf-8")
        self.index.index(str(self.source))
        self.assertEqual(
            self._indexed_rel_paths(),
            {IGNORE_FILE_NAME, "keep.py", "temp.log", "scratch/note.txt"},
        )
        self.assertEqual(len(self.index.search("token")), 3)

    def test_ignore_file_can_ignore_itself(self):
        (self.source / IGNORE_FILE_NAME).write_text(f"{IGNORE_FILE_NAME}\n", encoding="utf-8")
        (self.source / "app.py").write_text("hello\n", encoding="utf-8")

        self.index.index(str(self.source))
        self.assertEqual(self._indexed_rel_paths(), {"app.py"})


if __name__ == "__main__":
    unittest.main()

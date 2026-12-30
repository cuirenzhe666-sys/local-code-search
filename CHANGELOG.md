# Changelog

## 0.1.0 (2026-12-30)

Initial release.

### Features

- Local-first code search backed by SQLite FTS5, stored in `.codefind.sqlite3`
  (override with `--database`).
- Incremental indexing with SHA-256 content hashes and an mtime+size fast path.
- `.codefindignore` glob patterns (basename, anchored, path, directory-only,
  `**` globstar, character classes) with a linear-time NFA matcher.
- Subcommands: `index`, `search`, `status`, `clear`, `remove`, plus `--version`.
- Phrase and multi-term AND search with `--limit`; consistent `--json` output
  and error contract for every subcommand.
- Overlapping roots managed by the deepest root; automatic pruning of
  confirmed-gone roots; Windows case-insensitive root matching and
  extended-length (`\\?\`) prefix normalization.
- Skips VCS directories, `node_modules`/`dist`/`build`, symlinks, junctions,
  binary and non-UTF-8 files, and files over 10 MiB, with warnings.

### Hardening

- Crash recovery: a committed dirty marker makes the next `index` fully
  reconcile after any interrupted or failed write — no silent partial results.
- Bounded-time behavior under concurrent readers: large FTS5 deletes are
  chunked into 2000-row transactions, producing a clean `database is locked`
  error instead of a hang.
- Single-writer enforcement via a lock file; stale-rowid deletes are guarded
  by path; `clear` treats a failed VACUUM as a warning.
- Ignore-pattern fixes: invalid/unclosed character classes are fully literal;
  the many-`**` literal guard matches the original pattern text.
- CLI fixes: `--json=<value>` recognized for usage errors, no silent option
  abbreviations, NUL queries rejected with a clear message, absolute database
  path in `status`, `--version` flag.
- Packaging: MIT license, wheel/sdist builds with setuptools>=70.1, CI matrix
  (Python 3.9-3.13 on Linux/Windows/macOS) with an FTS5 availability check.
- Windows standalone executable: one-file `codefind.exe` built with PyInstaller
  (`scripts/build_exe.py` + `codefind.spec`), no Python required at runtime;
  release assets `codefind-0.1.0-windows-x64.exe` and `.zip` (exe + README +
  LICENSE); CI builds and uploads the exe on version tags.

# codefind

`codefind` is a local-first code search and indexing MVP. It stores its SQLite FTS5 index in `.codefind.sqlite3` in the current working directory (override with `--database`) and uses SHA-256 file hashes plus an mtime+size fast path to avoid re-reading unchanged text.

The mtime+size fast path is a trade-off: an edit that changes a file's content while preserving both its size and its modification time (a deliberate touch-back, some restore/sync tools, or coarse filesystem timestamps such as FAT's 2-second granularity) is not detected until the mtime or size changes. If you perform such operations, update the file's mtime before re-indexing, or verify results manually.

## Setup

On Windows, the simplest option is the standalone executable from the [Releases page](https://github.com/cuirenzhe666-sys/local-code-search/releases) — no Python needed (see below). The Python package requires Python 3.9 or newer and a SQLite build with **FTS5** enabled (the standard python.org installers on Windows and macOS include it; some Linux distribution system Pythons do not — if `codefind` reports `no such module: fts5`, use a python.org/conda Python or a distribution package with FTS5). You can check with:

```powershell
py -c "import sqlite3; sqlite3.connect(':memory:').execute('CREATE VIRTUAL TABLE t USING fts5(x)'); print('FTS5 OK')"
```

### Windows standalone executable (no Python required)

Download `codefind-<version>-windows-x64.exe` (or the matching `.zip`, which also contains this README and the LICENSE) from the Releases page and run it directly — Python and SQLite FTS5 are bundled:

```powershell
.\codefind-0.1.0-windows-x64.exe index C:\path\to\project
.\codefind-0.1.0-windows-x64.exe search "hello world" --json
```

The executable is unsigned, so Windows SmartScreen may warn on first run. To build it yourself from source (Windows x64):

```powershell
py -m pip install pyinstaller
py scripts/build_exe.py
```

The result is `dist\codefind.exe`. PyInstaller is a build-time tool only; it is not a runtime dependency.

### From a Python package

Install from a release artifact (wheel or sdist in `dist/`):

```powershell
py -m pip install codefind-0.1.0-py3-none-any.whl
```

Or from source:

```powershell
cd local-code-search
py -m venv .venv
.venv\Scripts\Activate.ps1
py -m pip install -e .
```

On other shells, activate the virtual environment with the command for that shell. You can also run the CLI without installation:

```powershell
py -m codefind index C:\path\to\project
```

## Usage

```text
codefind index <folder>
codefind search <query> [--limit N]
codefind status
codefind clear
codefind remove <folder>
codefind --version
```

Every subcommand accepts `--database <path>` to use a specific index database instead of `.codefind.sqlite3` in the current directory, and `--json` for machine-readable output.

Examples:

```text
codefind index C:\path\to\project
codefind search "database"
codefind search "exact phrase"
codefind search "database" --limit 20
codefind status
codefind remove C:\path\to\project
codefind clear
```

Search terms are combined with AND. Quote a query to match an exact phrase; multiple quoted phrases and phrase+word combinations are supported, each phrase keeps its word adjacency, and all terms are still combined with AND:

```text
codefind search '"hello world"'
codefind search '"hello world" "foo bar"'
codefind search '"hello world" extra'
```

`--limit N` caps the number of results; N must be between 1 and 9223372036854775807 (2^63-1).

Search uses SQLite FTS5's `unicode61` tokenizer: matching is **case-insensitive** and **diacritic-insensitive** (`cafe` matches `café`, `HELLO` matches `hello`), and it matches **whole tokens** — letters and numbers form tokens, so `tok` does not match `tok1`, and there is no substring or prefix matching. Punctuation inside a quoted phrase acts as a token separator. Queries containing NUL characters are rejected with an error.

Search output includes `path:line_number:matching line` and a result count. Line numbers count `\n` (and `\r\n` / `\r`) only, matching what editors show; a UTF-8 BOM is stripped from the first line.

`remove` un-indexes one root: it deletes the root's files and lines unless they also belong to another indexed root. On Windows, root paths are matched case-insensitively, so a case-variant path (even of a deleted root) removes the right root; extended-length `\\?\` (and `\\?\UNC\`) prefixes are normalized, so the prefixed and plain forms of a folder are one root. `status` automatically prunes roots whose folder is confirmed gone (when no other writer is active); a root that is merely inaccessible (for example an offline network drive or a permission error) is kept with its data. Re-indexing a parent root also prunes confirmed-gone child roots, so a deleted child's files are removed on the next parent `index`. `clear` empties the whole index and shrinks the database file (VACUUM); if VACUUM cannot run (for example a concurrent reader holds the database), the index is still fully cleared and a warning is emitted instead of an error. An empty folder argument to `index` or `remove` is rejected as an error.

When several indexed roots overlap, each file is managed by the most specific (deepest) root containing it: re-indexing a parent never re-adds files that a child root's `.codefindignore` excluded, and vice versa.

## What indexing skips

The index ignores `.git`, `.svn`, `.hg`, `node_modules`, `dist`, `build`, symlinks, Windows directory junctions, binary files containing NUL bytes, files that cannot be decoded as UTF-8, files whose names cannot be encoded as UTF-8 (skipped with a warning), and files larger than 10 MiB (skipped with a warning; a previously indexed file that grows past the cap is removed from the index so stale content is not searchable). Other reparse points (for example cloud-storage placeholders) are indexed like regular files.

Unreadable files and directories no longer abort or silently shrink the index: they produce warnings (on stderr, and in the `warnings` field with `--json`), and files under an errored directory are kept instead of being treated as deleted.

## Concurrency and durability

**Single writer:** write operations (`index`, `remove`, `clear`, and `status` pruning) hold an exclusive writer lock file next to the database (`<database>.lock`). A second concurrent writer fails immediately with a clean `Another codefind process is writing to this database` error; readers (`search`, `status` counts) are not blocked. Run one write command at a time per database.

Large FTS5 deletes (re-indexing changed files, `remove`, `clear`) are chunked into bounded transactions of 2000 rows each. This avoids an upstream SQLite FTS5 problem where one large delete can ignore the busy timeout and hang indefinitely while another connection holds a read transaction. With chunking, a concurrent long-lived reader instead produces a clean `database is locked` error after the busy timeout. Very large single-statement writes (for example inserting a multi-million-line file) can still be slow under a concurrent reader.

**Crash recovery guarantee:** every write operation sets a committed dirty marker before it changes any data and clears it only after it finishes completely. If a run is interrupted (crash, Ctrl+C, kill) or fails (for example `database is locked`), the marker stays set, and the **next `index` run bypasses the mtime+size and hash fast paths and rebuilds every file's lines**, so search returns all content again — no silent partial results. A successful `index` clears the marker and restores the fast paths. Databases created by older versions are treated as dirty on first open, so the first `index` with this version fully reconciles them.

## JSON output

Every command accepts `--json` to emit a single machine-readable JSON object on stdout instead of human-readable text. Without `--json`, output is unchanged (warnings go to stderr as `Warning: ...` lines).

```text
codefind index C:\path\to\project --json
codefind search "database" --json
codefind status --json
codefind clear --json
codefind remove C:\path\to\project --json
```

Output shapes:

- `index`: `{"indexed": 2, "changed": 2, "removed": 0, "unchanged": 0, "warnings": []}`
- `search`: `{"query": "database", "count": 1, "results": [{"path": "C:\\path\\to\\file.py", "line_number": 12, "line": "matching line"}]}` — `results` is `[]` when nothing matches; `--limit N` caps the number of results.
- `status`: `{"roots": ["C:\\path\\to\\project"], "files": 2, "lines": 40, "database": "C:\\path\\to\\.codefind.sqlite3"}`
- `clear`: `{"cleared": 2}`
- `remove`: `{"removed": 2, "root": "C:\\path\\to\\project"}`

With `--json`, all errors — including usage errors such as unknown flags — are reported as `{"error": "message"}` on stderr with exit code `1`; stdout stays empty. `--json=<value>` is also recognized as a JSON request for usage errors (the flag itself takes no value and is rejected). Option abbreviations are not accepted: use the full `--json` / `--database` names. Without `--json`, runtime errors print `Error: ...` and exit `1`, while usage errors keep argparse's standard behavior (usage text, exit `2`). Non-ASCII characters are escaped (`\uXXXX`), so the output is safe to parse on any console encoding.

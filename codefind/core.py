import contextlib
import hashlib
import os
import sqlite3
import stat
import warnings
from pathlib import Path
from typing import Iterable, Optional

if os.name == "nt":
    import msvcrt
else:
    import fcntl

from .ignore import load_ignore_file


IGNORED_DIRECTORIES = {".git", ".svn", ".hg", "node_modules", "dist", "build"}
DATABASE_NAME = ".codefind.sqlite3"
MAX_FILE_SIZE = 10 * 1024 * 1024
_DELETE_BATCH_SIZE = 2000
_MAX_SQLITE_INT = 2**63 - 1

_IO_REPARSE_TAG_MOUNT_POINT = 0xA0000003
_IO_REPARSE_TAG_SYMLINK = 0xA000000C


def _is_link_or_junction(path: Path) -> bool:
    if path.is_symlink():
        return True
    if os.name == "nt":
        try:
            tag = getattr(path.lstat(), "st_reparse_tag", 0)
        except OSError:
            return False
        return tag in (_IO_REPARSE_TAG_MOUNT_POINT, _IO_REPARSE_TAG_SYMLINK)
    return False


def _strip_extended_prefix(path_text: str) -> str:
    if path_text.startswith("\\\\?\\UNC\\"):
        return "\\\\" + path_text[8:]
    if path_text.startswith("\\\\?\\"):
        return path_text[4:]
    return path_text


class CodeFind:
    def __init__(self, database: Optional[Path] = None):
        self.database = (
            Path(database).expanduser().absolute()
            if database
            else Path.cwd() / DATABASE_NAME
        )
        self.database.parent.mkdir(parents=True, exist_ok=True)
        self.connection = sqlite3.connect(str(self.database))
        try:
            self.connection.execute("PRAGMA foreign_keys = ON")
            self._create_schema()
        except BaseException:
            self.connection.close()
            raise

    def close(self):
        self.connection.close()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        self.close()

    def _create_schema(self):
        self.connection.executescript(
            """
            CREATE TABLE IF NOT EXISTS roots (
                path TEXT PRIMARY KEY
            );

            CREATE TABLE IF NOT EXISTS files (
                path TEXT PRIMARY KEY,
                sha256 TEXT NOT NULL,
                size INTEGER NOT NULL,
                mtime_ns INTEGER NOT NULL DEFAULT 0
            );

            CREATE VIRTUAL TABLE IF NOT EXISTS lines USING fts5(
                path UNINDEXED,
                line_number UNINDEXED,
                text
            );

            CREATE TABLE IF NOT EXISTS meta (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
            """
        )
        columns = {row[1] for row in self.connection.execute("PRAGMA table_info(files)")}
        if "mtime_ns" not in columns:
            self.connection.execute(
                "ALTER TABLE files ADD COLUMN mtime_ns INTEGER NOT NULL DEFAULT 0"
            )
        # A fresh or legacy database starts dirty so the first index fully
        # reconciles it; legacy rows may predate the completeness guarantee.
        if self.connection.execute(
            "SELECT 1 FROM meta WHERE key = 'dirty'"
        ).fetchone() is None:
            self.connection.execute(
                "INSERT INTO meta(key, value) VALUES ('dirty', '1')"
            )
        self.connection.commit()

    @contextlib.contextmanager
    def _writer_lock(self):
        lock_path = str(self.database) + ".lock"
        fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o666)
        try:
            try:
                if os.name == "nt":
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                else:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                raise sqlite3.OperationalError(
                    "Another codefind process is writing to this database; "
                    "try again when it finishes"
                ) from None
            try:
                yield
            finally:
                if os.name == "nt":
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                else:
                    fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)

    def _set_dirty(self, dirty: bool) -> None:
        with self.connection:
            self.connection.execute(
                "INSERT OR REPLACE INTO meta(key, value) VALUES ('dirty', ?)",
                ("1" if dirty else "0",),
            )

    def _is_dirty(self) -> bool:
        row = self.connection.execute(
            "SELECT value FROM meta WHERE key = 'dirty'"
        ).fetchone()
        return row is not None and row[0] == "1"

    def _prune_missing_roots(self, root: Path) -> None:
        root_text = str(root)
        for row in list(self.connection.execute("SELECT path FROM roots")):
            other = row[0]
            if other == root_text or not self._is_within(Path(other), root):
                continue
            try:
                other_stat = os.stat(other)
            except FileNotFoundError:
                self._delete_root(other)
                continue
            except OSError:
                continue
            if not stat.S_ISDIR(other_stat.st_mode):
                self._delete_root(other)

    @staticmethod
    def _is_within(path: Path, root: Path) -> bool:
        try:
            path.relative_to(root)
            return True
        except ValueError:
            return False

    def _iter_files(
        self,
        root: Path,
        warnings: list[str],
        errored: list[Path],
    ) -> Iterable[tuple[Path, int, int]]:
        ignore_matcher = load_ignore_file(root, warnings)

        def onerror(error: OSError):
            directory = getattr(error, "filename", None) or str(root)
            warnings.append(f"Could not read directory: {directory} ({error})")
            errored.append(Path(directory))

        for directory, directory_names, file_names in os.walk(
            root, followlinks=False, onerror=onerror
        ):
            current_dir = Path(directory)
            directory_names[:] = sorted(
                name for name in directory_names
                if name not in IGNORED_DIRECTORIES
                and not _is_link_or_junction(current_dir / name)
                and not ignore_matcher.is_ignored(
                    (current_dir / name).relative_to(root),
                    is_dir=True,
                )
            )
            for name in sorted(file_names):
                path = current_dir / name
                if _is_link_or_junction(path):
                    continue
                if ignore_matcher.is_ignored(path.relative_to(root), is_dir=False):
                    continue
                try:
                    stat = path.stat()
                except OSError as error:
                    warnings.append(f"Could not stat file: {path} ({error})")
                    errored.append(path)
                    continue
                yield path, stat.st_size, stat.st_mtime_ns

    def index(self, folder: str) -> dict[str, object]:
        if not folder:
            raise ValueError("Folder cannot be empty")
        root = Path(folder).expanduser().resolve()
        root = Path(_strip_extended_prefix(str(root)))
        if not root.exists():
            raise FileNotFoundError(f"Folder does not exist: {root}")
        if not root.is_dir():
            raise NotADirectoryError(f"Not a directory: {root}")

        root_text = str(root)
        with self._writer_lock():
            # A dirty marker left by an interrupted or failed write means the
            # files rows cannot be trusted: bypass both fast paths and rebuild
            # every file's lines so the next successful run reconciles fully.
            reconcile = self._is_dirty()
            self._set_dirty(True)
            self._prune_missing_roots(root)

            deeper_roots = [
                Path(row[0])
                for row in self.connection.execute("SELECT path FROM roots")
                if row[0] != root_text and len(row[0]) > len(root_text)
            ]

            existing = {
                row[0]: (row[1], row[2], row[3])
                for row in self.connection.execute(
                    "SELECT path, sha256, size, mtime_ns FROM files"
                )
                if self._is_within(Path(row[0]), root)
                and not any(self._is_within(Path(row[0]), other) for other in deeper_roots)
            }

            warnings: list[str] = []
            errored: list[Path] = []
            seen: set[str] = set()
            changed = 0
            unchanged = 0

            database_paths = {
                os.path.normcase(str(self.database) + suffix)
                for suffix in ("", "-journal", "-wal", "-shm", ".lock")
            }

            with self.connection:
                self.connection.execute(
                    "INSERT OR IGNORE INTO roots(path) VALUES (?)", (root_text,)
                )
                for path, size, mtime_ns in self._iter_files(root, warnings, errored):
                    if any(self._is_within(path, other) for other in deeper_roots):
                        continue
                    path_text = str(path)
                    if os.path.normcase(path_text) in database_paths:
                        continue
                    try:
                        path_text.encode("utf-8")
                    except UnicodeEncodeError:
                        warnings.append(
                            f"Skipped file with unsupported characters in name: {path}"
                        )
                        continue
                    seen.add(path_text)
                    prior = existing.get(path_text)
                    if (
                        not reconcile
                        and prior is not None
                        and prior[1] == size
                        and prior[2] == mtime_ns
                    ):
                        unchanged += 1
                        continue
                    if size > MAX_FILE_SIZE:
                        warnings.append(
                            f"Skipped file larger than {MAX_FILE_SIZE} bytes: {path}"
                        )
                        seen.discard(path_text)
                        continue
                    try:
                        data = path.read_bytes()
                    except OSError as error:
                        warnings.append(f"Could not read file: {path} ({error})")
                        errored.append(path)
                        continue
                    if b"\x00" in data:
                        seen.discard(path_text)
                        continue
                    try:
                        text = data.decode("utf-8-sig")
                    except UnicodeDecodeError:
                        seen.discard(path_text)
                        continue
                    digest = hashlib.sha256(data).hexdigest()
                    if not reconcile and prior is not None and prior[0] == digest:
                        unchanged += 1
                        self.connection.execute(
                            "UPDATE files SET size = ?, mtime_ns = ? WHERE path = ?",
                            (size, mtime_ns, path_text),
                        )
                        continue
                    changed += 1
                    self._delete_lines(path_text)
                    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
                    if lines and lines[-1] == "":
                        lines.pop()
                    self.connection.executemany(
                        "INSERT INTO lines(path, line_number, text) VALUES (?, ?, ?)",
                        (
                            (path_text, number, line)
                            for number, line in enumerate(lines, start=1)
                        ),
                    )
                    self.connection.execute(
                        "INSERT OR REPLACE INTO files(path, sha256, size, mtime_ns) "
                        "VALUES (?, ?, ?, ?)",
                        (path_text, digest, size, mtime_ns),
                    )

                removed = 0
                for path_text in set(existing) - seen:
                    path = Path(path_text)
                    if any(self._is_within(path, entry) for entry in errored):
                        continue
                    self._delete_lines(path_text)
                    self.connection.execute(
                        "DELETE FROM files WHERE path = ?", (path_text,)
                    )
                    removed += 1

            self._set_dirty(False)

        return {
            "indexed": changed + unchanged,
            "changed": changed,
            "removed": removed,
            "unchanged": unchanged,
            "warnings": warnings,
        }

    def _delete_lines(self, path_text: str) -> None:
        # One large FTS5 delete can ignore the busy timeout and hang forever
        # under a concurrent reader (SQLite <= 3.45), so delete in batches and
        # commit each batch to keep every transaction's FTS5 work bounded.
        rowids = [
            row[0]
            for row in self.connection.execute(
                "SELECT rowid FROM lines WHERE path = ?", (path_text,)
            )
        ]
        for start in range(0, len(rowids), _DELETE_BATCH_SIZE):
            batch = rowids[start : start + _DELETE_BATCH_SIZE]
            placeholders = ",".join(["?"] * len(batch))
            with self.connection:
                # The path guard keeps a stale rowid from deleting another
                # file's rows if rowids were reused between batches.
                self.connection.execute(
                    f"DELETE FROM lines WHERE path = ? AND rowid IN ({placeholders})",
                    [path_text, *batch],
                )

    @staticmethod
    def _escape_fts_term(term: str) -> str:
        return '"' + term.replace('"', '""') + '"'

    def build_fts_query(self, query: str) -> str:
        query = query.strip()
        if not query:
            raise ValueError("Search query cannot be empty")
        if "\x00" in query:
            raise ValueError("Search query cannot contain NUL characters")

        terms: list[str] = []
        index = 0
        length = len(query)
        while index < length:
            char = query[index]
            if char.isspace():
                index += 1
                continue
            if char == '"':
                index += 1
                phrase_chars: list[str] = []
                while index < length:
                    if query[index] == '"':
                        if index + 1 < length and query[index + 1] == '"':
                            phrase_chars.append('"')
                            index += 2
                            continue
                        index += 1
                        break
                    phrase_chars.append(query[index])
                    index += 1
                phrase = "".join(phrase_chars)
                terms.append('"' + phrase.replace('"', '""') + '"')
            else:
                start = index
                while (
                    index < length
                    and not query[index].isspace()
                    and query[index] != '"'
                ):
                    index += 1
                terms.append(self._escape_fts_term(query[start:index]))
        if not terms:
            raise ValueError("Search query cannot be empty")
        return " AND ".join(terms)

    def search(
        self, query: str, limit: Optional[int] = None
    ) -> list[tuple[str, int, str]]:
        if limit is not None:
            if limit <= 0:
                raise ValueError("Limit must be a positive integer")
            if limit > _MAX_SQLITE_INT:
                raise ValueError(f"Limit must not exceed {_MAX_SQLITE_INT}")
        fts_query = self.build_fts_query(query)
        sql = """
            SELECT path, line_number, text
            FROM lines
            WHERE lines MATCH ?
            ORDER BY path, line_number
        """
        parameters: tuple = (fts_query,)
        if limit is not None:
            sql += " LIMIT ?"
            parameters = (fts_query, limit)
        try:
            rows = self.connection.execute(sql, parameters).fetchall()
        except sqlite3.OperationalError as error:
            raise ValueError(f"Invalid search query: {error}") from error
        return [(str(row[0]), int(row[1]), str(row[2])) for row in rows]

    def _delete_root(self, root_text: str) -> int:
        root = Path(root_text)
        remaining = [
            Path(row[0])
            for row in self.connection.execute(
                "SELECT path FROM roots WHERE path != ?", (root_text,)
            )
        ]
        paths = [
            row[0]
            for row in self.connection.execute("SELECT path FROM files")
            if self._is_within(Path(row[0]), root)
            and not any(self._is_within(Path(row[0]), other) for other in remaining)
        ]
        with self.connection:
            for path_text in paths:
                self._delete_lines(path_text)
                self.connection.execute(
                    "DELETE FROM files WHERE path = ?", (path_text,)
                )
            self.connection.execute(
                "DELETE FROM roots WHERE path = ?", (root_text,)
            )
        return len(paths)

    def remove(self, folder: str) -> dict[str, object]:
        if not folder:
            raise ValueError("Folder cannot be empty")
        root = Path(folder).expanduser().resolve()
        root = Path(_strip_extended_prefix(str(root)))
        root_text = str(root)
        known = {
            row[0] for row in self.connection.execute("SELECT path FROM roots")
        }
        if root_text not in known and os.name == "nt":
            normalized = os.path.normcase(root_text)
            for candidate in known:
                if os.path.normcase(candidate) == normalized:
                    root_text = candidate
                    break
        if root_text not in known:
            raise ValueError(f"Root is not indexed: {root}")
        with self._writer_lock():
            self._set_dirty(True)
            removed = self._delete_root(root_text)
            self._set_dirty(False)
        return {"removed": removed, "root": root_text}

    def status(self) -> dict[str, object]:
        to_prune: list[str] = []
        for row in list(self.connection.execute("SELECT path FROM roots")):
            root_path = row[0]
            try:
                root_stat = os.stat(root_path)
            except FileNotFoundError:
                to_prune.append(root_path)
                continue
            except OSError:
                continue
            if not stat.S_ISDIR(root_stat.st_mode):
                to_prune.append(root_path)
        if to_prune:
            try:
                with self._writer_lock():
                    self._set_dirty(True)
                    for root_path in to_prune:
                        self._delete_root(root_path)
                    self._set_dirty(False)
            except sqlite3.OperationalError:
                # Another writer is active or the database is busy; keep the
                # roots this run and prune on a later status/index.
                pass
        roots = [row[0] for row in self.connection.execute(
            "SELECT path FROM roots ORDER BY path"
        )]
        file_count = self.connection.execute(
            "SELECT COUNT(*) FROM files"
        ).fetchone()[0]
        line_count = self.connection.execute(
            "SELECT COUNT(*) FROM lines"
        ).fetchone()[0]
        return {
            "roots": roots,
            "files": int(file_count),
            "lines": int(line_count),
            "database": str(self.database),
        }

    def clear(self) -> int:
        with self._writer_lock():
            self._set_dirty(True)
            file_count = self.connection.execute(
                "SELECT COUNT(*) FROM files"
            ).fetchone()[0]
            while (
                self.connection.execute("SELECT 1 FROM lines LIMIT 1").fetchone()
                is not None
            ):
                with self.connection:
                    self.connection.execute(
                        "DELETE FROM lines WHERE rowid IN "
                        "(SELECT rowid FROM lines LIMIT ?)",
                        (_DELETE_BATCH_SIZE,),
                    )
            with self.connection:
                self.connection.execute("DELETE FROM files")
                self.connection.execute("DELETE FROM roots")
            try:
                self.connection.execute("VACUUM")
            except sqlite3.OperationalError as error:
                warnings.warn(
                    "Index cleared, but shrinking the database (VACUUM) "
                    f"failed: {error}"
                )
            self._set_dirty(False)
        return int(file_count)

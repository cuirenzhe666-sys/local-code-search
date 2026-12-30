# Ignore Patterns (`.codefindignore`)

`codefind` supports a project-level `.codefindignore` file placed at the root of the indexed folder. Each non-empty, non-comment line specifies a glob pattern for files or directories that indexing should skip.

If `.codefindignore` is absent, indexing behaves identically to before and only built-in exclusions apply.

## Built-in Exclusions

Patterns in `.codefindignore` are additive. The following are always skipped regardless of `.codefindignore`:

- Directories: `.git`, `.svn`, `.hg`, `node_modules`, `dist`, `build`
- Symbolic links (files and directories)
- Windows directory junctions
- Binary files containing NUL (`\x00`) bytes
- Files that cannot be decoded as UTF-8
- Files whose names cannot be encoded as UTF-8 (skipped with a warning)
- Files larger than 10 MiB (skipped with a warning; a previously indexed file that grows past the cap is removed from the index)

Other reparse points (for example cloud-storage placeholders) are indexed like regular files.

## File Format

- Location: `<project-root>/.codefindignore`
- Encoding: UTF-8 (optional UTF-8 BOM is accepted). Invalid UTF-8 bytes are replaced with U+FFFD instead of aborting indexing, so a mis-encoded comment never breaks a run. If the ignore file cannot be read at all, indexing continues with a warning as if it were absent.
- Line endings: LF (`\n`), CRLF (`\r\n`), and CR (`\r`) are supported
- Blank lines and lines starting with `#` (after trimming leading whitespace) are ignored
- Leading and trailing whitespace on each line is trimmed
- Inline comments are not supported (`*.log # logs` is treated as a literal pattern)
- Backslashes (`\`) in patterns are normalized to forward slashes (`/`)
- Matching is case-sensitive on all platforms

## Wildcards

| Pattern | Meaning |
| --- | --- |
| `*` | Matches any sequence of characters except `/` |
| `?` | Matches any single character except `/` |
| `[abc]` | Matches one character listed in the brackets |
| `[a-z]` | Matches one character in the range |
| `[!abc]` | Matches one character not in the brackets and not `/` |
| `**/` | Matches zero or more directory segments |
| `**` | Matches any sequence of characters, including `/` |

An unclosed `[` or invalid character class (for example `[z-a]`) is matched literally: the whole bracket span — including any `*` or `?` inside it — is treated as literal text, never as wildcards.

Patterns are matched by a linear-time matcher (no regex backtracking), so any pattern — including many single `*` wildcards such as `*a*a*a*a*a*a*a*a*b` — is matched safely in time proportional to pattern length times path length. Runs of three or more consecutive `*` are collapsed to `**`. For compatibility, a pattern containing more than three `**` wildcards in its original text (for example `**a**a**a**a**b` or `***a***a***a***a***b`) is matched literally instead of as a glob; the literal fallback matches the original pattern text as written, before any `***` collapse.

## Anchoring and Directory Rules

- **Basename pattern** (no `/` after removing any trailing `/`): matches files or directories with that name at any depth.
  - `*.log` skips `app.log`, `src/app.log`, and `a/b/c.log`.
  - `temp` skips both files and directories named `temp` at any depth.
- **Root-anchored pattern** (starts with `/`): matches relative to the indexed project root only.
  - `/root.txt` skips `root.txt`, not `src/root.txt`.
  - `/cache/` skips the top-level `cache` directory, not `src/cache`.
- **Path pattern** (contains an internal `/`): matches against the full POSIX path relative to the project root.
  - `generated/*.py` skips `generated/a.py`, not `generated/sub/a.py` or `src/generated/a.py`.
  - `generated/**/*.py` skips `generated/a.py`, `generated/sub/a.py`, and deeper matches.
  - `out/**` skips all files and subdirectories under `out/`.
- **Directory-only pattern** (ends with `/`): matches directories only and skips everything inside them.
  - `cache/` skips a directory named `cache` (and its contents) at any depth, but does not skip a regular file named `cache`.
  - `**/tmp/` skips any directory named `tmp` at any depth.

## Behavior Notes

- `.codefindignore` itself is indexed as a regular text file unless it matches a pattern (for example, adding `.codefindignore` to the file skips it).
- Negation patterns (such as `!important.log`) are not supported.
- When you add patterns to `.codefindignore` and re-index a folder, previously indexed files that now match are removed from the index automatically. Removing patterns re-indexes those files on the next run.
- When indexed roots overlap, each file is managed by the deepest indexed root containing it. A parent root's re-index never re-adds files excluded by a child root's `.codefindignore`, and a child root's rules never remove files outside that child.

## Example

```text
# Logs and temporary files
*.log
*.tmp
temp/

# Root-only artifacts
/coverage.xml
/cache/

# Generated code
generated/**/*.py
out/**
```

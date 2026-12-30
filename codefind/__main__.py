import argparse
import json
import sqlite3
import sys

from . import __version__
from .core import CodeFind


class _JsonAwareParser(argparse.ArgumentParser):
    json_errors = False

    def error(self, message):
        if self.json_errors:
            print(json.dumps({"error": message}), file=sys.stderr)
            raise SystemExit(1)
        super().error(message)


def build_parser(json_errors: bool = False) -> argparse.ArgumentParser:
    parser = _JsonAwareParser(
        prog="codefind",
        description="Search a local codebase with SQLite FTS5.",
        allow_abbrev=False,
    )
    parser.add_argument(
        "--version", action="version", version=f"codefind {__version__}"
    )
    parser.json_errors = json_errors
    subparsers = parser.add_subparsers(dest="command", required=True)

    index_parser = subparsers.add_parser("index", help="Index a folder", allow_abbrev=False)
    index_parser.add_argument("folder")

    search_parser = subparsers.add_parser("search", help="Search indexed text", allow_abbrev=False)
    search_parser.add_argument("query", nargs="+")
    search_parser.add_argument(
        "--limit",
        type=int,
        default=None,
        help="Maximum number of results to return",
    )

    status_parser = subparsers.add_parser("status", help="Show index status", allow_abbrev=False)
    clear_parser = subparsers.add_parser("clear", help="Clear the index", allow_abbrev=False)

    remove_parser = subparsers.add_parser("remove", help="Remove an indexed root", allow_abbrev=False)
    remove_parser.add_argument("folder")

    for subparser in (
        index_parser,
        search_parser,
        status_parser,
        clear_parser,
        remove_parser,
    ):
        subparser.add_argument(
            "--json",
            action="store_true",
            help="Emit machine-readable JSON instead of human-readable text",
        )
        subparser.add_argument(
            "--database",
            default=None,
            help="Index database path (default: .codefind.sqlite3 in the current directory)",
        )
        subparser.json_errors = json_errors
    return parser


def _json_requested(argv_list: list[str]) -> bool:
    for arg in argv_list:
        if arg == "--":
            break
        if arg == "--json" or arg.startswith("--json="):
            return True
    return False


def main(argv=None) -> int:
    argv_list = list(argv) if argv is not None else sys.argv[1:]
    parser = build_parser(json_errors=_json_requested(argv_list))
    args = parser.parse_args(argv_list)
    as_json = args.json

    if not as_json and hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace")

    try:
        with CodeFind(args.database) as index:
            if args.command == "index":
                result = index.index(args.folder)
                if as_json:
                    print(json.dumps(result))
                else:
                    print(
                        f"Indexed {result['indexed']} files "
                        f"({result['changed']} changed, "
                        f"{result['unchanged']} unchanged, "
                        f"{result['removed']} removed)"
                    )
                    for warning in result["warnings"]:
                        print(f"Warning: {warning}", file=sys.stderr)
            elif args.command == "search":
                query = " ".join(args.query)
                results = index.search(query, limit=args.limit)
                if as_json:
                    print(json.dumps({
                        "query": query,
                        "count": len(results),
                        "results": [
                            {"path": path, "line_number": line_number, "line": line}
                            for path, line_number, line in results
                        ],
                    }))
                else:
                    for path, line_number, line in results:
                        print(f"{path}:{line_number}:{line}")
                    print(f"{len(results)} result(s)")
            elif args.command == "status":
                status = index.status()
                if as_json:
                    print(json.dumps(status))
                else:
                    print(f"Database: {status['database']}")
                    print(f"Files: {status['files']}")
                    print(f"Lines: {status['lines']}")
                    print("Roots:")
                    if status["roots"]:
                        for root in status["roots"]:
                            print(f"  {root}")
                    else:
                        print("  (none)")
            elif args.command == "clear":
                removed = index.clear()
                if as_json:
                    print(json.dumps({"cleared": removed}))
                else:
                    print(f"Cleared {removed} files")
            elif args.command == "remove":
                result = index.remove(args.folder)
                if as_json:
                    print(json.dumps(result))
                else:
                    print(
                        f"Removed {result['removed']} files "
                        f"for root {result['root']}"
                    )
        return 0
    except (OSError, ValueError, sqlite3.Error) as error:
        if as_json:
            print(json.dumps({"error": str(error)}), file=sys.stderr)
        else:
            print(f"Error: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

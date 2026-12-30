"""Build the standalone codefind.exe with PyInstaller (build-time only).

Usage:
    py -m pip install pyinstaller
    py scripts/build_exe.py [--dist-dir DIR] [--work-dir DIR]

The executable bundles Python and SQLite (FTS5); end users need no Python.
"""

import argparse
import subprocess
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def main() -> int:
    parser = argparse.ArgumentParser(description="Build codefind.exe")
    parser.add_argument("--dist-dir", default=str(PROJECT_ROOT / "dist"))
    parser.add_argument(
        "--work-dir", default=str(PROJECT_ROOT / "build" / "pyinstaller")
    )
    args = parser.parse_args()

    subprocess.run(
        [
            sys.executable,
            "-m",
            "PyInstaller",
            str(PROJECT_ROOT / "codefind.spec"),
            "--noconfirm",
            "--distpath",
            args.dist_dir,
            "--workpath",
            args.work_dir,
        ],
        cwd=str(PROJECT_ROOT),
        check=True,
    )
    exe = Path(args.dist_dir) / "codefind.exe"
    print(f"Built {exe} ({exe.stat().st_size} bytes)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

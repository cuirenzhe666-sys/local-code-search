"""PyInstaller entry point for the standalone codefind executable."""

from codefind.__main__ import main

if __name__ == "__main__":
    raise SystemExit(main())

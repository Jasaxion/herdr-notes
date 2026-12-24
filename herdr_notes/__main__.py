"""Module entrypoint for `python3 -m herdr_notes`."""

import sys

from .cli import main

if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))

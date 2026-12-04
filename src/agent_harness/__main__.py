"""Module entrypoint for `python3 -m agent_harness`."""

from __future__ import annotations

import sys

from agent_harness.cli import main

if __name__ == "__main__":
    sys.exit(main())

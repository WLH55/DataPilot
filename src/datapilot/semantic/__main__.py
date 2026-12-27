"""Allow invoking the semantic CLI via `python -m datapilot.semantic`."""

from __future__ import annotations

import sys

from datapilot.semantic.cli import main

if __name__ == "__main__":
    sys.exit(main())

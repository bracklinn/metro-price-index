#!/usr/bin/env python3
"""Launcher for running the CLI under ``python3 -I`` (isolated mode).

``-I`` stops Python importing from the current directory or PYTHONPATH, which is what you want when
the tool is parsing downloaded pages.  ``python3 -I -m menu_scraper`` therefore cannot find the
package; this script adds the package's parent directory explicitly instead:

    cd /some/other/dir && python3 -I /path/to/menu_scraper/run_isolated.py run --retailer mcdonalds ...
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from menu_scraper.cli import main  # noqa: E402

if __name__ == "__main__":
    sys.exit(main())

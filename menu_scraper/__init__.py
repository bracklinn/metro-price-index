"""menu_scraper: a polite framework for collecting local menu prices.

Purpose: economic research (local price indexes built from observed prices).
It is deliberately conservative: it obeys robots.txt (fail closed), rate
limits per host, caches everything, identifies itself honestly and never
attempts to evade access controls.  See README.md.
"""

__version__ = "0.1.0"

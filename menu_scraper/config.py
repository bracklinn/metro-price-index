"""Settings shared by every component (HTTP layer, storage, adapters)."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, Optional

from . import __version__

PACKAGE_DIR = Path(__file__).resolve().parent

ENV_CONTACT = "MENU_SCRAPER_CONTACT"
ENV_DATA_DIR = "MENU_SCRAPER_DATA_DIR"

#: Used when the operator has not configured a contact.  Deliberately a
#: placeholder: no personal details are ever baked into the code.
PLACEHOLDER_CONTACT = "contact-not-configured; set env MENU_SCRAPER_CONTACT"

#: robots.txt "product token" this crawler answers to.
PRODUCT_TOKEN = "MenuPriceResearchBot"

#: Hosts for which a published usage policy demands more than our default.
#: Nominatim: max 1 request/second absolute; we stay well above that.
DEFAULT_HOST_DELAYS: Dict[str, float] = {
    "nominatim.openstreetmap.org": 2.0,
}


def _clean_header_value(value: str, max_len: int = 200) -> str:
    """Strip control characters (prevents header injection) and cap length."""
    value = re.sub(r"[\x00-\x1f\x7f]+", " ", value).strip()
    return value[:max_len]


def contact_from_env() -> str:
    return _clean_header_value(os.environ.get(ENV_CONTACT, "")) or PLACEHOLDER_CONTACT


def build_user_agent(contact: Optional[str] = None) -> str:
    contact = _clean_header_value(contact) if contact else contact_from_env()
    return (
        f"{PRODUCT_TOKEN}/{__version__} "
        f"(academic price research; non-commercial; low-volume; obeys robots.txt; "
        f"contact: {contact})"
    )


def default_data_dir() -> Path:
    env = os.environ.get(ENV_DATA_DIR)
    return Path(env).expanduser() if env else PACKAGE_DIR / "data"


@dataclass
class Settings:
    """Runtime settings.  All delays are seconds."""

    user_agent: str = field(default_factory=build_user_agent)
    #: Minimum gap between two requests to the same host (conservative).
    min_delay_s: float = 5.0
    host_delays: Dict[str, float] = field(default_factory=lambda: dict(DEFAULT_HOST_DELAYS))
    #: Upper bound on the delay we will adopt from robots.txt Crawl-delay.
    max_crawl_delay_s: float = 60.0
    max_retries: int = 3
    backoff_base_s: float = 5.0
    #: If a server asks for (Retry-After) or backoff exceeds this, give up.
    backoff_max_s: float = 120.0
    timeout_s: float = 30.0
    max_redirects: int = 5
    max_body_bytes: int = 8 * 1024 * 1024
    data_dir: Path = field(default_factory=default_data_dir)
    #: Fresh-cache lifetimes.
    cache_ttl_s: float = 6 * 3600.0
    negative_ttl_s: float = 3600.0  # 403/404 etc. (don't re-hit a wall)
    robots_ttl_s: float = 24 * 3600.0
    #: Cache-only mode: never touch the network.
    offline: bool = False

    @property
    def cache_dir(self) -> Path:
        return Path(self.data_dir) / "http_cache"

    @property
    def raw_dir(self) -> Path:
        return Path(self.data_dir) / "raw"

    @property
    def db_path(self) -> Path:
        return Path(self.data_dir) / "observations.sqlite"

    def delay_for(self, host: str) -> float:
        return max(self.host_delays.get(host, self.min_delay_s), 0.0)

    def contact_is_placeholder(self) -> bool:
        return PLACEHOLDER_CONTACT in self.user_agent

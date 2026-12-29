"""Tiny on-disk HTTP response cache (one .json meta + one .body per key)."""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Optional

from .models import iso_utc, parse_iso_utc


def cache_key(method: str, url: str, headers: Optional[Dict[str, str]] = None) -> str:
    h = "".join(f"{k.lower()}={v}\n" for k, v in sorted((headers or {}).items()))
    return hashlib.sha256(f"{method.upper()}\n{url}\n{h}".encode("utf-8")).hexdigest()


@dataclass
class CacheEntry:
    key: str
    meta: Dict[str, Any]
    body: bytes

    @property
    def fetched_at(self) -> datetime:
        return parse_iso_utc(self.meta["fetched_at"])


def _atomic_write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".tmp-")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


class DiskCache:
    def __init__(self, root: Path) -> None:
        self.root = Path(root)

    def _paths(self, key: str):
        d = self.root / key[:2]
        return d / f"{key}.json", d / f"{key}.body"

    def get(self, key: str) -> Optional[CacheEntry]:
        meta_p, body_p = self._paths(key)
        try:
            meta = json.loads(meta_p.read_text(encoding="utf-8"))
            body = body_p.read_bytes()
        except (OSError, ValueError):
            return None
        if hashlib.sha256(body).hexdigest() != meta.get("body_sha256"):
            return None  # corrupt entry: treat as a miss
        return CacheEntry(key, meta, body)

    def put(self, key: str, meta: Dict[str, Any], body: bytes, fetched_at: datetime) -> None:
        meta = dict(meta)
        meta["fetched_at"] = iso_utc(fetched_at)
        meta["body_sha256"] = hashlib.sha256(body).hexdigest()
        meta["size"] = len(body)
        meta_p, body_p = self._paths(key)
        _atomic_write(body_p, body)
        _atomic_write(meta_p, json.dumps(meta, sort_keys=True).encode("utf-8"))

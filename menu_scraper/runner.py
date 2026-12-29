"""Orchestration: query point -> nearest verified store -> menu -> canonical item
prices -> quality flags -> storage.  Shared by every adapter."""

from __future__ import annotations

import logging
import uuid
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from typing import Callable, Dict, Iterable, List, Optional, Sequence

from .adapters.base import MenuFetch, RetailerAdapter, StoreSearch
from .catalog import CATALOG, ItemRegistry, ItemSpec, select_item
from .geo import QueryPoint, pick_nearest, require_latlon
from .models import Channel, Flag, PriceObservation, Status, Store, iso_utc, utcnow
from .polite import (BlockedError, FetchError, FetchResult, Fetcher, OfflineCacheMiss, RobotsDisallowed)
from .quality import (DEFAULT_BIG_CHANGE, DEFAULT_STALE_AFTER_S, change_flag, channel_flags, dedupe, price_flags,
                      stale_flag)
from .storage import Storage

log = logging.getLogger("menu_scraper.runner")


@dataclass
class RunOptions:
    items: List[str]
    channel: Optional[Channel] = None
    radius_km: float = 16.0  # search radius handed to the finder (~10 miles)
    max_store_km: float = 25.0  # nearest store farther than this => no_store
    max_results: int = 10
    stale_after_s: float = DEFAULT_STALE_AFTER_S
    big_change: float = DEFAULT_BIG_CHANGE
    #: stop a batch after this many consecutive blocked responses (circuit breaker)
    max_consecutive_blocks: int = 2


@dataclass
class RunReport:
    run_id: str
    points: int = 0
    observations: List[PriceObservation] = field(default_factory=list)
    inserted: int = 0
    duplicates: int = 0
    refused: List[str] = field(default_factory=list)
    aborted: bool = False
    abort_reason: str = ""

    def by_status(self) -> Dict[str, int]:
        return dict(Counter(o.status.value for o in self.observations))

    @property
    def usable(self) -> int:
        return sum(1 for o in self.observations if o.is_usable())


class Runner:
    def __init__(
        self,
        adapter: RetailerAdapter,
        storage: Optional[Storage],
        options: RunOptions,
        *,
        run_id: Optional[str] = None,
        catalog: ItemRegistry = CATALOG,
        now: Callable[[], datetime] = utcnow,
    ) -> None:
        self.adapter = adapter
        self.storage = storage
        self.options = options
        self.run_id = run_id or f"run-{iso_utc(now()).replace(':', '')}-{uuid.uuid4().hex[:6]}"
        self.catalog = catalog
        self._now = now
        self.specs: List[ItemSpec] = [catalog.get(i) for i in options.items]  # fail early on unknown items
        self._blocks = 0

    # -- helpers -------------------------------------------------------------
    def _archive(self, f: FetchResult) -> str:
        if self.storage is None:
            return f.sha256
        return self.storage.archive_raw(
            f.body, url=f.url, final_url=f.final_url, status=f.status, fetched_at=f.fetched_at,
            content_type=f.content_type, from_cache=f.from_cache, blocked=f.blocked, run_id=self.run_id,
        )

    def _make(self, point: QueryPoint, spec: ItemSpec, status: Status, *, store: Optional[Store] = None,
              price: Optional[Decimal] = None, listed: str = "", detail: str = "", flags: Sequence[str] = (),
              channel: Channel = Channel.UNSPECIFIED, tax_inclusive: Optional[bool] = None,
              delivery_markup: Optional[bool] = None, observed_at: Optional[datetime] = None, source_url: str = "",
              raw_ref: str = "", price_source: str = "", parser_version: str = "", currency: str = "USD",
              from_cache: bool = False, cache_age_s: Optional[float] = None,
              evidence_ref: str = "") -> PriceObservation:
        a = self.adapter
        return PriceObservation(
            retailer=a.name, store_id=store.store_id if store else "", query_lat=point.lat, query_lon=point.lon,
            item_id=spec.item_id, item_name_listed=listed, price=price, currency=currency, channel=channel,
            tax_inclusive=tax_inclusive, includes_delivery_markup=delivery_markup,
            observed_at=observed_at or self._now(), source_url=source_url, raw_ref=raw_ref, adapter=a.name,
            adapter_version=a.version, parser_version=parser_version or a.parser_version, status=status,
            status_detail=detail, price_scope=spec.scope, price_source=price_source,
            store_name=store.name if store else "", store_address=store.address if store else "",
            store_lat=store.lat if store else None, store_lon=store.lon if store else None,
            distance_km=store.distance_km if store else None, query_id=point.point_id, query_city=point.city,
            run_id=self.run_id, from_cache=from_cache, cache_age_s=cache_age_s, flags=dedupe(list(flags)),
            evidence_ref=evidence_ref,
        )

    def _record(self, obs_list: List[PriceObservation], report: RunReport) -> None:
        for o in obs_list:
            report.observations.append(o)
            if self.storage is not None:
                if self.storage.add(o):
                    report.inserted += 1
                else:
                    report.duplicates += 1

    def _failure_rows(self, point: QueryPoint, status: Status, detail: str, *, store: Optional[Store] = None,
                      fetches: Sequence[FetchResult] = (), flags: Sequence[str] = ()) -> List[PriceObservation]:
        raw = ""
        for f in fetches:
            raw = self._archive(f)
        when = fetches[-1].fetched_at if fetches else self._now()
        url = fetches[-1].final_url if fetches else ""
        return [self._make(point, s, status, store=store, detail=detail, flags=flags, observed_at=when,
                           source_url=url, raw_ref=raw) for s in self.specs]

    # -- single point ---------------------------------------------------------
    def run_point(self, point: QueryPoint, report: Optional[RunReport] = None) -> List[PriceObservation]:
        report = report if report is not None else RunReport(self.run_id)
        require_latlon(point.lat, point.lon)
        opt = self.options
        log.info("point %s (%.5f, %.5f) %s", point.point_id, point.lat, point.lon, point.city)

        # 1. find candidate stores
        try:
            search: StoreSearch = self.adapter.find_stores(point.lat, point.lon, radius_km=opt.radius_km,
                                                            max_results=opt.max_results)
        except RobotsDisallowed as e:
            report.refused.append(str(e))
            rows = self._failure_rows(point, Status.ROBOTS_DISALLOWED, e.decision.reason)
            self._record(rows, report)
            return rows
        except BlockedError as e:
            return self._on_block(point, report, e.reason, [e.result] if e.result else [])
        except OfflineCacheMiss as e:
            rows = self._failure_rows(point, Status.FETCH_ERROR, f"offline mode: {e.url} not cached")
            self._record(rows, report)
            return rows
        except FetchError as e:
            rows = self._failure_rows(point, Status.FETCH_ERROR, str(e))
            self._record(rows, report)
            return rows
        if search.status is Status.BLOCKED:
            return self._on_block(point, report, search.detail, search.fetches)
        self._blocks = 0
        if search.status is not Status.OK or not search.stores:
            st = search.status if search.status is not Status.OK else Status.NO_STORE
            rows = self._failure_rows(point, st, search.detail or "no stores returned", fetches=search.fetches)
            self._record(rows, report)
            return rows

        # 2. nearest store, verified with our own haversine
        verdict = pick_nearest(search.stores, point.lat, point.lon, max_km=opt.max_store_km)
        if not verdict.ok or verdict.store is None:
            rows = self._failure_rows(point, Status.NO_STORE, "; ".join(verdict.notes) or "no usable store",
                                      store=verdict.store, fetches=search.fetches, flags=verdict.flags)
            self._record(rows, report)
            return rows
        store = verdict.store
        log.info("nearest: %s %s %.2f km%s", store.store_id, store.name, store.distance_km or -1,
                 f" flags={verdict.flags}" if verdict.flags else "")

        # 3. menu
        try:
            menu = self.adapter.fetch_menu(store, opt.channel)
        except RobotsDisallowed as e:
            report.refused.append(str(e))
            rows = self._failure_rows(point, Status.ROBOTS_DISALLOWED, e.decision.reason, store=store,
                                      fetches=search.fetches, flags=verdict.flags)
            self._record(rows, report)
            return rows
        except BlockedError as e:
            return self._on_block(point, report, e.reason, ([e.result] if e.result else []), store=store,
                                  flags=verdict.flags)
        except OfflineCacheMiss as e:
            rows = self._failure_rows(point, Status.FETCH_ERROR, f"offline mode: {e.url} not cached", store=store,
                                      flags=verdict.flags)
            self._record(rows, report)
            return rows
        except FetchError as e:
            rows = self._failure_rows(point, Status.FETCH_ERROR, str(e), store=store, flags=verdict.flags)
            self._record(rows, report)
            return rows
        if menu.status is Status.BLOCKED:
            return self._on_block(point, report, menu.detail, menu.fetches, store=store, flags=verdict.flags)
        for f in search.fetches:  # archive the locator evidence too
            self._archive(f)
        rows = self.observe_store_menu(point, store, menu, extra_flags=verdict.flags,
                                       search_fetches=search.fetches)
        self._record(rows, report)
        return rows

    def _on_block(self, point: QueryPoint, report: RunReport, reason: str, fetches: Sequence[FetchResult], *,
                  store: Optional[Store] = None, flags: Sequence[str] = ()) -> List[PriceObservation]:
        self._blocks += 1
        rows = self._failure_rows(point, Status.BLOCKED, reason, store=store, fetches=fetches, flags=flags)
        self._record(rows, report)
        if self._blocks >= self.options.max_consecutive_blocks:
            report.aborted = True
            report.abort_reason = (f"{self._blocks} consecutive blocked responses ({reason}); stopping. "
                                   f"The framework does not retry or work around access controls.")
        return rows

    # -- menu -> observations ---------------------------------------------------
    def observe_store_menu(self, point: QueryPoint, store: Store, menu: MenuFetch, *,
                           extra_flags: Sequence[str] = (),
                           search_fetches: Sequence[FetchResult] = ()) -> List[PriceObservation]:
        opt = self.options
        raw_ref = ""
        for f in menu.fetches:
            raw_ref = self._archive(f)  # the last fetch is the one prices came from
        # With no menu response (e.g. no price source) the evidence is the store-search
        # response; using its timestamp (not the wall clock) keeps re-runs idempotent.
        evidence = list(menu.fetches) or list(search_fetches)
        if not menu.fetches and search_fetches:
            raw_ref = self._archive(search_fetches[-1])
        primary = evidence[-1] if evidence else None
        observed_at = menu.captured_at or (primary.fetched_at if primary else self._now())
        from_cache = any(f.from_cache for f in evidence)
        cache_age = max((f.age_s(self._now()) for f in evidence if f.from_cache), default=None)
        source_url = menu.source_url or (primary.final_url if primary else "")
        evidence_ref = self._archive(menu.evidence) if menu.evidence is not None else ""
        common = dict(store=store, channel=menu.channel, tax_inclusive=menu.tax_inclusive,
                      delivery_markup=menu.delivery_markup, observed_at=observed_at, source_url=source_url,
                      raw_ref=raw_ref, price_source=menu.price_source, parser_version=menu.parser_version,
                      from_cache=from_cache, cache_age_s=cache_age, evidence_ref=evidence_ref)
        base_flags: List[str] = list(extra_flags)
        base_flags += channel_flags(menu.channel, menu.tax_inclusive, menu.delivery_markup)
        base_flags += stale_flag(from_cache, cache_age, opt.stale_after_s)
        if menu.price_source.startswith(("manual", "human")):
            base_flags.append(Flag.MANUAL_SOURCE)
        if "heuristic_parse" in menu.notes:
            base_flags.append(Flag.HEURISTIC_PARSE)
        out: List[PriceObservation] = []
        for spec in self.specs:
            if menu.status is not Status.OK:
                out.append(self._make(point, spec, menu.status, detail=menu.detail, flags=base_flags, **common))
                continue
            sel = select_item(menu.items, spec)
            rej = "; ".join(f"{n!r}: {why}" for n, why in sel.rejected)
            if not sel.candidates:
                flags = base_flags + ([Flag.REJECTED_NEAR_MATCH] if sel.rejected else [])
                detail = "no listing matched" + (f"; near matches rejected -> {rej}" if rej else "")
                out.append(self._make(point, spec, Status.ITEM_UNAVAILABLE, detail=detail, flags=flags, **common))
                continue
            if sel.conflict:
                listing = ", ".join(f"{c.name!r}={c.price}" for c in sel.candidates)
                out.append(self._make(point, spec, Status.AMBIGUOUS, detail=f"conflicting prices: {listing}",
                                      flags=base_flags, **common))
                continue
            item = sel.candidates[0]
            flags = list(base_flags) + price_flags(spec, item.price)
            if len(sel.candidates) > 1:
                flags.append(Flag.MULTIPLE_MATCHES)
            if sel.rejected:
                flags.append(Flag.REJECTED_NEAR_MATCH)
            if self.storage is not None:
                prior = self.storage.latest_price(self.adapter.name, store.store_id, spec.item_id,
                                                   menu.channel.value, spec.scope, before=observed_at)
                flags += change_flag(item.price, Decimal(str(prior[0])) if prior else None, opt.big_change)
            out.append(self._make(point, spec, Status.OK, price=item.price, listed=item.name,
                                  detail=(f"near matches rejected -> {rej}" if rej else ""), flags=flags,
                                  currency=item.currency, **common))
        return out

    # -- many points ---------------------------------------------------------------
    def run_points(self, points: Iterable[QueryPoint], *, params: Optional[dict] = None, mode: str = "") -> RunReport:
        report = RunReport(self.run_id)
        if self.storage is not None:
            ua = ""
            f = getattr(self.adapter, "fetcher", None)
            if f is not None:
                ua = f.settings.user_agent
            self.storage.start_run(self.run_id, user_agent=ua, mode=mode, params=params)
        for p in points:
            report.points += 1
            self.run_point(p, report)
            if report.refused:
                report.aborted = True
                report.abort_reason = "robots.txt disallows the request; no further points attempted"
            if report.aborted:
                log.error("ABORT: %s", report.abort_reason)
                break
        return report

    def dry_run(self, points: Iterable[QueryPoint], fetcher: Optional[Fetcher]) -> List[str]:
        lines: List[str] = []
        for p in points:
            lines.append(f"point {p.point_id} ({p.lat:.5f}, {p.lon:.5f}) {p.city}".rstrip())
            for r in self.adapter.plan(p.lat, p.lon, radius_km=self.options.radius_km, max_results=self.options.max_results):
                verdict = ""
                if r.needs_network and fetcher is not None:
                    d = fetcher.robots_decision(r.url, network=False)
                    verdict = ("robots.txt NOT CACHED (a live run would fetch it first; fail closed)" if d is None
                               else ("robots: ALLOWED" if d.allowed else f"robots: DISALLOWED -> a live run would REFUSE ({d.reason})"))
                if r.url == "-":
                    lines.append(f"  - {r.purpose}")
                    continue
                lines.append(f"  - {r.purpose}: {r.url}{' ' + str(r.params) if r.params else ''} {verdict}".rstrip())
        return lines


def import_feed(runner: Runner, feed, storage: Storage) -> RunReport:
    """Record every (store, capture time, channel) group of a CSV feed as observations."""
    from .adapters.sources import FeedError
    from .geo import valid_latlon

    report = RunReport(runner.run_id)
    storage.start_run(runner.run_id, mode="import-csv", params={"file": str(feed.path)})
    storage.archive_raw(feed._file_bytes, url=feed.path.resolve().as_uri(), status=200, content_type="text/csv",
                        run_id=runner.run_id)  # the whole input file, once, for traceability
    for store, menu, first in feed.menus():
        qlat = first.query_lat if first.query_lat is not None else store.lat
        qlon = first.query_lon if first.query_lon is not None else store.lon
        if not valid_latlon(qlat, qlon):
            raise FeedError(f"{feed.path} line {first.line}: need store_lat/store_lon or query_lat/query_lon")
        if not valid_latlon(store.lat, store.lon):
            store.lat, store.lon = float(qlat), float(qlon)
        point = QueryPoint(point_id=first.query_id or f"import:{store.store_id}", lat=float(qlat), lon=float(qlon),
                           city=first.query_city)
        report.points += 1
        runner._record(runner.observe_store_menu(point, store, menu), report)
    return report

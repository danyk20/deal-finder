"""Core adapter contract: the normalized query in, normalized listings out.

Add a new marketplace by subclassing :class:`BaseAdapter`, implementing ``search``,
and registering it in :mod:`deal_finder.registry`. Nothing else in the app needs to
change — the pipeline, matching engine, and web UI all work in terms of these types.
"""

from __future__ import annotations

import dataclasses
import hashlib
import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from ..config import Settings


@dataclass
class MarketplaceQuery:
    """Normalized search intent, produced by a Category from a Watch."""

    category: str
    terms: list[str] = field(default_factory=list)  # e.g. ["Tesla", "Model S"]
    price_min: float | None = None
    price_max: float | None = None
    location: str | None = None
    radius_km: int | None = None
    keywords_include: list[str] = field(default_factory=list)
    keywords_exclude: list[str] = field(default_factory=list)
    params: dict[str, Any] = field(default_factory=dict)  # raw category params
    # Adapter key -> the marketplace's own category id the search is limited to, as picked
    # by the AI from that adapter's category_tree() (see site_categories.py). A missing
    # key or None means "search all categories".
    site_categories: dict[str, str | None] = field(default_factory=dict)

    @property
    def text(self) -> str:
        return " ".join(self.terms).strip()


# A photo, not a fact: photos reach the AI as pictures (``Listing.image_urls``).
_IMAGE_REF_RE = re.compile(r"\.(?:jpe?g|png|webp|gif|avif)(?:\?|$)", re.IGNORECASE)


def _known(value: Any) -> bool:
    """False for an empty field. ``False`` and ``0`` are facts ("had_accident: False")."""
    return value not in (None, "", [], {}) and not (isinstance(value, str) and _IMAGE_REF_RE.search(value))


def _flat(record: dict[str, Any], prefix: str = "") -> Iterable[tuple[str, str]]:
    """Every known value of a nested scraper record as ("seller.city", "Lindau") pairs."""
    for key, value in record.items():
        if isinstance(value, dict):
            yield from _flat(value, f"{prefix}{key}.")
        elif isinstance(value, (list, tuple)):
            parts = [
                ", ".join(f"{k}={v}" for k, v in _flat(entry)) if isinstance(entry, dict) else str(entry)
                for entry in value
                if _known(entry)
            ]
            if text := "; ".join(p for p in parts if p):
                yield f"{prefix}{key}", text
        elif _known(value):
            yield f"{prefix}{key}", str(value).strip()


@dataclass
class Listing:
    """A normalized marketplace result. All adapters map their raw data into this."""

    marketplace: str
    external_id: str
    url: str
    title: str
    description: str = ""
    language: str | None = None  # ISO code if known ("de", "fr", "it", "en")
    price: float | None = None
    currency: str = "CHF"
    location: str | None = None
    posted_at: datetime | None = None
    attributes: dict[str, Any] = field(default_factory=dict)  # year, mileage_km, fuel, ...
    image_urls: list[str] = field(default_factory=list)
    # An aggregator's listing (AutoUncle) links to the ad on the portal it comes from: the
    # pipeline fetches that ad with the portal's own adapter, or skips it if another
    # marketplace already found it (see pipeline._Run._from_aggregator).
    original_url: str | None = None
    # Label of the aggregator a listing was found through, e.g. "AutoUncle" -- shown next
    # to its marketplace ("autoscout24 via AutoUncle").
    via: str | None = None
    # The scraper's complete record. Adapters map what the app itself needs into the fields
    # above; the AI also gets everything else in here (see as_key_value_text), so a field no
    # adapter maps -- or one a scraper adds later -- is never lost.
    raw: dict[str, Any] = field(default_factory=dict)
    # Why the AI couldn't check (all of) the watch's non-negotiables; None = it could. Such
    # a listing is kept, but shown as "not checked" (set by ai.dealbreakers).
    not_checked: str | None = None

    def content_hash(self) -> str:
        """Stable short hash of the fields that matter for "did this listing change?"."""
        basis = f"{self.title}|{self.price}|{self.description}".encode("utf-8", "ignore")
        return hashlib.sha256(basis).hexdigest()[:16]

    @property
    def searchable_text(self) -> str:
        return f"{self.title}\n{self.description}".lower()

    @property
    def as_key_value_text(self) -> str:
        """Every known field flattened into ``key: value`` lines, so the AI (questions and
        non-negotiables) can use facts (year, mileage, fuel, seller, ...) that live in
        structured fields rather than the free-text description. Includes the scraper's
        whole record (``raw``), minus photo links and long texts already in here."""
        lines = [
            f"marketplace: {self.marketplace}" + (f" (found through {self.via})" if self.via else ""),
            f"title: {self.title}",
            f"price: {self.price} {self.currency}" if self.price is not None else "price: not stated",
            f"location: {self.location or 'not stated'}",
            f"posted_at: {self.posted_at.isoformat() if self.posted_at else 'not stated'}",
        ]
        for key, value in (self.attributes or {}).items():
            if value not in (None, ""):
                lines.append(f"{key}: {value}")
        description = f"description: {self.description or 'not stated'}"
        shown = "\n".join([*lines, description])
        for key, value in _flat(self.raw or {}):
            # Only a long text is certainly a repeat; "5" may be the doors or the seats.
            if f"{key}: {value}" in lines or (len(value) >= 30 and value in shown):
                continue
            lines.append(f"{key}: {value}")
        lines.append(description)
        return "\n".join(lines)


@dataclass(frozen=True)
class SiteCategory:
    """One node of a marketplace's own category tree, as offered by its scraper package.

    ``selectable`` is False for grouping nodes the marketplace can't actually filter on
    (e.g. tutti's category groups: only their sub-categories are valid search filters)."""

    id: str
    name: str
    parent_id: str | None = None
    selectable: bool = True


class AdapterError(Exception):
    """Recoverable adapter failure (network error, bot challenge, parse problem).

    The pipeline catches this per-adapter so one marketplace failing never aborts a run.

    ``partial_listings`` lets an adapter that fails partway through a multi-item fetch
    (e.g. a bot-wall hit after some listings' details were already retrieved) attach
    whatever it already collected, so the pipeline keeps those results instead of
    discarding a run's worth of successful work over one later failure -- see
    pipeline.py's _Run._searched.
    """

    def __init__(self, message: str, *, partial_listings: list | None = None):
        super().__init__(message)
        self.partial_listings = partial_listings or []


class BaseAdapter:
    key: str = ""
    label: str = ""
    supported_categories: set[str] = set()
    enabled_by_default: bool = True
    # Short human note shown in the UI, e.g. "experimental" or "needs browser".
    status_note: str = ""
    # True for adapters that exist for testing/development only (e.g. offline sample
    # data) and should stay registered (a watch that already uses one keeps working,
    # and tests can still reach it via get_adapter) but never be offered to end users
    # in the web UI or the public /api/marketplaces listing.
    internal_only: bool = False

    def search(
        self, query: MarketplaceQuery, settings: Settings | None = None
    ) -> Iterable[Listing]:  # pragma: no cover - interface
        """``settings``, when given, is the caller's already-resolved effective settings
        (env defaults + DB overrides — see config.effective_settings) for this run. Adapter
        instances are shared singletons across concurrent watch runs (see registry.py), so
        this must be taken as a plain argument rather than stored on ``self``. Adapters
        that don't need any settings can ignore it; adapters that do should prefer it over
        calling config.get_settings() themselves, which only sees env/.env values and
        misses anything the user configured via the web UI's Settings page."""
        raise NotImplementedError

    def health_check(self) -> bool:
        """Quick self-test that the endpoint/parser still works. Override per adapter."""
        return True

    def category_tree(self) -> list[SiteCategory]:
        """The marketplace's own categories a search can be limited to (flat list, linked
        by ``parent_id``). Empty = this marketplace/scraper doesn't support a category
        filter, so the AI category pick is skipped for it and it searches as before."""
        return []

    def listing_id_from_url(self, url: str) -> str | None:
        """The ``external_id`` this marketplace's listings get for a link to one of its
        ads, or None if the link isn't one -- so an ad an aggregator links to is
        recognised as the one this marketplace finds itself, whatever form the link has."""
        return None

    def fetch_listing(self, url: str, settings: Settings | None = None) -> Listing | None:
        """One ad, by its link, mapped the way search() maps it -- or None if this
        marketplace can't fetch single ads, or the page had nothing to map. Raises
        AdapterError when the request itself fails."""
        return None

    def with_original(self, listing: Listing, original: Listing | None) -> Listing:
        """For an aggregator: what to use for one of its listings, given ``original`` --
        the same ad, fetched from its own portal (None: no adapter here for that portal,
        or the fetch failed). That listing, marked as found via this one, with this one's
        location where a single ad's data has none (AutoScout24's has a seller id only) and
        this one's whole record next to its own; else this one, linking to the original ad."""
        if original is None:
            return dataclasses.replace(listing, url=listing.original_url or listing.url)
        return dataclasses.replace(
            original, via=self.label, location=original.location or listing.location,
            raw={**original.raw, self.key: listing.raw},
        )

"""
auctions/management/commands/collect_ah.py

Run hourly:  python manage.py collect_ah
For every active house it fetches BOTH feeds:
  /data/wow/ruleset/{rs}/auctions/{house}               -> regular items (buyout per listing)
  /data/wow/ruleset/{rs}/auctions/{house}/commodities   -> stackables (unit_price)
namespace: dynamic-forever-{region}

Then it aggregates per item (from ALL listings), stores hourly rows and replaces
CurrentListing with the cheapest few listings per item (CURRENT_LISTINGS_PER_ITEM).
"""
import heapq
import random
import time
from collections import defaultdict
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime

import httpx
import numpy as np
import orjson
from django.conf import settings
from django.core.management.base import BaseCommand
from django.db import transaction

from auctions.models import (AuctionHouse, CurrentListing, Item,
                             ItemPriceHourly, Snapshot)

TOKEN_URL = "https://oauth.battle.net/token"
HTTP_DATE = "%a, %d %b %Y %H:%M:%S GMT"


RETRY_STATUS = {429, 500, 502, 503, 504}


def get_with_retry(client: httpx.Client, url: str, attempts: int = 4, **kwargs) -> httpx.Response:
    """
    GET with retries for transient problems: timeouts, dropped connections,
    429 (rate limited, honours Retry-After) and 5xx. Waits ~1s, 2s, 4s between tries.
    Other statuses (200, 304, 404, ...) are returned as-is for the caller to handle.
    """
    for attempt in range(attempts):
        last = attempt == attempts - 1
        try:
            r = client.get(url, **kwargs)
        except httpx.TransportError:  # includes timeouts and connection errors
            if last:
                raise
            time.sleep(2 ** attempt + random.random())
            continue
        if r.status_code in RETRY_STATUS and not last:
            retry_after = r.headers.get("Retry-After", "")
            time.sleep(float(retry_after) if retry_after.isdigit()
                       else 2 ** attempt + random.random())
            continue
        return r
    raise RuntimeError("unreachable")


def get_token(client: httpx.Client) -> str:
    r = client.post(
        TOKEN_URL,
        data={"grant_type": "client_credentials"},
        auth=(settings.BLIZZARD_CLIENT_ID, settings.BLIZZARD_CLIENT_SECRET),
    )
    r.raise_for_status()
    return r.json()["access_token"]


def weighted_percentile(prices: np.ndarray, weights: np.ndarray, q: float) -> int:
    order = np.argsort(prices)
    p, w = prices[order], weights[order]
    cum = np.cumsum(w)
    idx = np.searchsorted(cum, q * cum[-1])
    return int(p[min(idx, len(p) - 1)])


def normalize(raw: dict, is_commodity: bool) -> dict | None:
    """Turn one API listing into a flat dict with a unit price. None = bid-only, skip for pricing."""
    qty = raw.get("quantity", 1) or 1
    if is_commodity:
        unit = raw.get("unit_price")
    else:
        unit = raw["buyout"] / qty if raw.get("buyout") else None
    return {
        "auction_id": raw["id"],
        "item_id": raw["item"]["id"],
        "is_commodity": is_commodity,
        "quantity": qty,
        "bid": raw.get("bid"),
        "buyout": raw.get("buyout"),
        "unit_price": int(unit) if unit else None,
        "bonus_lists": raw["item"].get("bonus_lists", []),
        "time_left": raw.get("time_left", ""),
    }


def aggregate(listings: list[dict]) -> dict[int, dict]:
    """Collapse listings to one stats dict per item id (priced listings only)."""
    prices = defaultdict(list)
    weights = defaultdict(list)
    for l in listings:
        if l["unit_price"] is None:
            continue
        prices[l["item_id"]].append(l["unit_price"])
        weights[l["item_id"]].append(l["quantity"])

    out = {}
    for item_id, ps in prices.items():
        p = np.array(ps)
        w = np.array(weights[item_id])
        out[item_id] = {
            "min_buyout": int(p.min()),
            "p10_buyout": weighted_percentile(p, w, 0.10),
            "median_buyout": weighted_percentile(p, w, 0.50),
            "quantity": int(w.sum()),
            "num_auctions": len(p),
        }
    return out


def cheapest_listings(listings: list[dict], per_item: int) -> list[dict]:
    """
    Keep only the `per_item` cheapest priced listings of each item for CurrentListing.
    Price stats are computed from ALL listings before this; deals only ever point at
    the cheapest ones, so the rest is just disk writes. Bid-only listings are dropped.
    """
    by_item = defaultdict(list)
    for l in listings:
        if l["unit_price"] is not None:
            by_item[l["item_id"]].append(l)
    kept = []
    for item_listings in by_item.values():
        kept += heapq.nsmallest(per_item, item_listings,
                                key=lambda l: l["unit_price"])
    return kept


class Command(BaseCommand):
    help = "Fetch WoW Forever auction + commodity dumps from the Blizzard API"

    def handle(self, *args, **opts):
        with httpx.Client(timeout=90) as client:
            token = get_token(client)
            houses = AuctionHouse.objects.filter(
                active=True).select_related("ruleset")
            for ah in houses:
                self.collect(client, token, ah)

    def fetch(self, client, token, url, namespace, since):
        """Returns (json or None if unchanged, last_modified datetime or None)."""
        headers = {"Authorization": f"Bearer {token}"}
        if since:
            headers["If-Modified-Since"] = since.strftime(HTTP_DATE)
        r = get_with_retry(client, url, params={
                           "namespace": namespace, "locale": "en_US"}, headers=headers)
        if r.status_code == 304:
            return None, since
        r.raise_for_status()
        lm = r.headers.get("Last-Modified")
        return orjson.loads(r.content), (parsedate_to_datetime(lm) if lm else None)

    def collect(self, client: httpx.Client, token: str, ah: AuctionHouse):
        started = time.monotonic()
        now = datetime.now(timezone.utc).replace(
            minute=0, second=0, microsecond=0)

        try:
            auc_json, auc_lm = self.fetch(
                client, token, ah.auctions_url, ah.namespace, ah.last_modified)
            com_json, com_lm = self.fetch(
                client, token, ah.commodities_url, ah.namespace, ah.commodities_last_modified
            )
        except httpx.HTTPError as e:
            Snapshot.objects.create(
                auction_house=ah, fetched_at=now, ok=False, error=str(e))
            self.stderr.write(f"{ah}: {e}")
            return

        # Both unchanged -> nothing new this hour. If only one changed we still
        # need both for a complete snapshot, so refetch the other without the header.
        if auc_json is None and com_json is None:
            self.stdout.write(f"{ah}: unchanged, skipping")
            return
        if auc_json is None:
            auc_json, auc_lm = self.fetch(
                client, token, ah.auctions_url, ah.namespace, None)
        if com_json is None:
            com_json, com_lm = self.fetch(
                client, token, ah.commodities_url, ah.namespace, None)

        listings = [normalize(a, False) for a in auc_json.get("auctions", [])]
        listings += [normalize(a, True) for a in com_json.get("auctions", [])]
        stats = aggregate(listings)
        commodity_ids = {l["item_id"] for l in listings if l["is_commodity"]}

        with transaction.atomic():
            all_item_ids = {l["item_id"] for l in listings}
            Item.objects.bulk_create(
                [Item(id=i) for i in all_item_ids], ignore_conflicts=True)
            if commodity_ids:
                Item.objects.filter(id__in=commodity_ids, is_commodity=False).update(
                    is_commodity=True)

            ItemPriceHourly.objects.bulk_create(
                [ItemPriceHourly(auction_house=ah, item_id=i, ts=now, **s)
                 for i, s in stats.items()],
                batch_size=5000,
                ignore_conflicts=True,  # safe to re-run within the same hour
            )

            # Only the cheapest few per item (setting CURRENT_LISTINGS_PER_ITEM, default 10)
            per_item = getattr(settings, "CURRENT_LISTINGS_PER_ITEM", 10)
            kept = cheapest_listings(listings, per_item)
            CurrentListing.objects.filter(auction_house=ah).delete()
            CurrentListing.objects.bulk_create(
                [CurrentListing(auction_house=ah, **l) for l in kept],
                batch_size=5000,
            )

            Snapshot.objects.create(
                auction_house=ah,
                fetched_at=now,
                data_last_modified=auc_lm,
                listing_count=len(listings),
                item_count=len(stats),
                duration_ms=int((time.monotonic() - started) * 1000),
            )
            ah.last_modified = auc_lm
            ah.commodities_last_modified = com_lm
            ah.save(update_fields=["last_modified",
                    "commodities_last_modified"])

        self.stdout.write(
            f"{ah}: {len(listings)} listings, {len(stats)} items, {len(kept)} kept as current")

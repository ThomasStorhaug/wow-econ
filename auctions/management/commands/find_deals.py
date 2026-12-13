"""
auctions/management/commands/find_deals.py

Run after each collect_ah:  python manage.py find_deals

For each active house, compares the latest snapshot with a baseline:
    baseline = average hourly p10 over the last 14 days (excluding the latest hour)
An item is a deal when its cheapest unit price is at least --min-discount below
the baseline, the item has enough history, and the baseline is worth bothering with.

For deals it also looks at the actual listings (CurrentListing) to count how
many units are cheap and estimate the profit of buying them all and reselling
at the baseline after the AH cut. CurrentListing only holds the cheapest
CURRENT_LISTINGS_PER_ITEM listings per item, so for an item with more cheap
listings than that, quantity and profit are a lower bound.

Each run deactivates the house's previous deals and writes the new ones, so
old rows stay as history (active=False).
"""
from datetime import timedelta

from django.core.management.base import BaseCommand
from django.db import transaction
from django.db.models import Avg, Count, Max

from auctions.models import AuctionHouse, CurrentListing, Deal, ItemPriceHourly


class Command(BaseCommand):
    help = "Find listings priced well below their 14-day baseline"

    def add_arguments(self, parser):
        parser.add_argument("--min-discount", type=float,
                            default=0.30, help="0.3 = 30%% below baseline")
        parser.add_argument("--min-baseline", type=int, default=1000,
                            help="Ignore items with baseline below this (copper)")
        parser.add_argument("--min-hours", type=int, default=48,
                            help="Hours of history an item needs")
        parser.add_argument("--min-profit", type=int, default=500,
                            help="Skip deals with less est. profit (copper)")
        parser.add_argument("--days", type=int, default=14,
                            help="Baseline window")

    def handle(self, *args, min_discount, min_baseline, min_hours, min_profit, days, **opts):
        for ah in AuctionHouse.objects.filter(active=True):
            ts = ItemPriceHourly.objects.filter(
                auction_house=ah).aggregate(t=Max("ts"))["t"]
            if ts is None:
                continue
            cut = 0.15 if ah.faction == "neutral" else 0.05

            baselines = {
                r["item_id"]: (r["avg_p10"], r["n"])
                for r in ItemPriceHourly.objects
                .filter(auction_house=ah, ts__gte=ts - timedelta(days=days), ts__lt=ts)
                .values("item_id")
                .annotate(avg_p10=Avg("p10_buyout"), n=Count("ts"))
            }

            candidates = {}
            for item_id, current_min in ItemPriceHourly.objects.filter(auction_house=ah, ts=ts).values_list(
                "item_id", "min_buyout"
            ):
                base, n = baselines.get(item_id, (None, 0))
                if not base or n < min_hours or base < min_baseline:
                    continue
                if current_min <= base * (1 - min_discount):
                    candidates[item_id] = base

            # Look at the actual cheap listings for the candidates
            deals = []
            listings = CurrentListing.objects.filter(
                auction_house=ah, item_id__in=candidates, unit_price__isnull=False
            ).values_list("item_id", "unit_price", "quantity")
            cheap = {}
            for item_id, unit, qty in listings:
                base = candidates[item_id]
                if unit <= base * (1 - min_discount):
                    c = cheap.setdefault(
                        item_id, {"min": unit, "qty": 0, "profit": 0})
                    c["min"] = min(c["min"], unit)
                    c["qty"] += qty
                    c["profit"] += (base * (1 - cut) - unit) * qty

            for item_id, c in cheap.items():
                if c["profit"] < min_profit:
                    continue
                base = candidates[item_id]
                deals.append(Deal(
                    auction_house=ah, item_id=item_id, found_at=ts,
                    current_price=c["min"], baseline_price=round(base),
                    discount=1 - c["min"] / base, quantity_at_price=c["qty"],
                    est_profit=round(c["profit"]), rule="below_baseline", active=True,
                ))

            with transaction.atomic():
                Deal.objects.filter(
                    auction_house=ah, active=True).update(active=False)
                Deal.objects.bulk_create(deals)
            self.stdout.write(f"{ah}: {len(deals)} deals")

"""
auctions/management/commands/rollup.py

Run nightly:  python manage.py rollup

1. Hourly -> daily: for every whole UTC day older than --keep-hourly-days (30),
   it writes one ItemPriceDaily row per item per house, then deletes that day's
   ItemPriceHourly rows. One day per transaction, so an interrupted run loses
   nothing and the next run carries on.
2. Housekeeping: deletes old Snapshot rows and old inactive Deal rows.

The history endpoint already reads daily rows where hourly ones are gone,
so charts keep working across the boundary.

    python manage.py rollup --dry-run            # show what would happen
    python manage.py rollup --keep-hourly-days 45
"""
from datetime import datetime, time, timedelta, timezone

from django.core.management.base import BaseCommand
from django.db import transaction
from django.db.models import Avg, Count, Max, Min

from auctions.models import (AuctionHouse, Deal, ItemPriceDaily,
                             ItemPriceHourly, Snapshot)


class Command(BaseCommand):
    help = "Roll old hourly prices into daily rows and prune old snapshots/deals"

    def add_arguments(self, parser):
        parser.add_argument("--keep-hourly-days", type=int, default=30)
        parser.add_argument("--keep-snapshots-days", type=int, default=90)
        parser.add_argument("--keep-deals-days", type=int,
                            default=30, help="Inactive deals only")
        parser.add_argument("--dry-run", action="store_true")
        parser.add_argument(
            "--now", help="Pretend it's this UTC date (YYYY-MM-DD), for testing")

    def handle(self, *args, keep_hourly_days, keep_snapshots_days, keep_deals_days, dry_run, now, **opts):
        now = (
            datetime.combine(datetime.fromisoformat(
                now).date(), time.min, tzinfo=timezone.utc)
            if now else datetime.now(timezone.utc)
        )
        # Only whole days strictly before the cutoff day are rolled up
        cutoff = datetime.combine(
            (now - timedelta(days=keep_hourly_days)).date(), time.min, tzinfo=timezone.utc)
        self.dry_run = dry_run
        if dry_run:
            self.stdout.write(self.style.WARNING(
                "Dry run: nothing is changed"))

        for ah in AuctionHouse.objects.all():
            self.roll_house(ah, cutoff)

        self.prune(now, keep_snapshots_days, keep_deals_days)

    def roll_house(self, ah, cutoff: datetime):
        oldest = ItemPriceHourly.objects.filter(
            auction_house=ah, ts__lt=cutoff).aggregate(t=Min("ts"))["t"]
        if oldest is None:
            return
        day = datetime.combine(oldest.astimezone(
            timezone.utc).date(), time.min, tzinfo=timezone.utc)
        total_days = total_rows = 0
        while day < cutoff:
            nxt = day + timedelta(days=1)
            hourly = ItemPriceHourly.objects.filter(
                auction_house=ah, ts__gte=day, ts__lt=nxt)
            stats = list(
                hourly.values("item_id").annotate(
                    mn=Min("min_buyout"), p10=Avg("p10_buyout"), med=Avg("median_buyout"),
                    qty=Avg("quantity"), mx=Max("quantity"), n=Count("ts"),
                )
            )
            if stats and not self.dry_run:
                with transaction.atomic():
                    # Replace any daily rows for this day (e.g. from a half-finished earlier run)
                    ItemPriceDaily.objects.filter(
                        auction_house=ah, date=day.date()).delete()
                    ItemPriceDaily.objects.bulk_create(
                        [
                            ItemPriceDaily(
                                auction_house=ah, item_id=s["item_id"], date=day.date(
                                ),
                                min_buyout=s["mn"], avg_p10_buyout=round(
                                    s["p10"]),
                                avg_median_buyout=round(s["med"]), avg_quantity=round(s["qty"]),
                                max_quantity=s["mx"], hours_seen=s["n"],
                            )
                            for s in stats
                        ],
                        batch_size=5000,
                    )
                    deleted, _ = hourly.delete()
                    total_rows += deleted
            elif stats:
                total_rows += hourly.count()
            total_days += bool(stats)
            day = nxt
        if total_days:
            verb = "would roll up" if self.dry_run else "rolled up"
            self.stdout.write(
                f"{ah}: {verb} {total_days} days ({total_rows} hourly rows)")

    def prune(self, now: datetime, keep_snapshots_days: int, keep_deals_days: int):
        snaps = Snapshot.objects.filter(
            fetched_at__lt=now - timedelta(days=keep_snapshots_days))
        deals = Deal.objects.filter(
            active=False, found_at__lt=now - timedelta(days=keep_deals_days))
        if self.dry_run:
            self.stdout.write(
                f"Would delete {snaps.count()} snapshots and {deals.count()} old deals")
            return
        n_snaps, _ = snaps.delete()
        n_deals, _ = deals.delete()
        self.stdout.write(
            f"Deleted {n_snaps} old snapshots and {n_deals} old deals")

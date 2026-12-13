"""
auctions/tests.py — starter tests. Run with:  python manage.py test auctions

They build a tiny world (one house, a few items, three days of hourly prices,
a two-step tailoring recipe chain) and check that the main endpoints answer
and that the important numbers come out right. No Blizzard API calls.

Add a test whenever you fix a bug, so it can't come back unnoticed.
"""
import datetime as dt
import io

from django.core.management import call_command
from django.test import TestCase

from auctions.management.commands.collect_ah import cheapest_listings
from auctions.models import (AuctionHouse, CurrentListing, Item,
                             ItemPriceDaily, ItemPriceHourly, Profession,
                             Recipe, RecipeReagent, Ruleset)

NOW = dt.datetime(2026, 11, 27, 10, tzinfo=dt.timezone.utc)

LINEN, BOLT, THREAD, SHIRT = 2589, 2996, 2320, 2577


class ApiTestCase(TestCase):
    @classmethod
    def setUpTestData(cls):
        rs = Ruleset.objects.create(
            region="eu", blizzard_ruleset_id=2, name="Normal")
        cls.ah = AuctionHouse.objects.create(
            region="eu", blizzard_ah_id=111, faction="alliance", ruleset=rs, ruleset_verified=True
        )

        Item.objects.create(id=LINEN, name="Linen Cloth", item_class_id=7, item_class="Trade Goods",
                            item_subclass_id=5, item_subclass="Cloth", metadata_status="ok")
        Item.objects.create(
            id=BOLT, name="Bolt of Linen Cloth", metadata_status="ok")
        Item.objects.create(id=THREAD, name="Coarse Thread",
                            vendor_buy_price=10, metadata_status="ok")
        Item.objects.create(id=SHIRT, name="Linen Shirt", item_class_id=4, item_class="Armor",
                            item_subclass_id=1, item_subclass="Cloth", inventory_type="SHIRT",
                            metadata_status="ok")

        # 72 hours of stable history, then a cheap Linen dip in the latest snapshot
        rows = []
        for h in range(1, 73):
            ts = NOW - dt.timedelta(hours=h)
            for item_id, price in [(LINEN, 1000), (BOLT, 3000), (SHIRT, 10000)]:
                rows.append(ItemPriceHourly(auction_house=cls.ah, item_id=item_id, ts=ts, min_buyout=price,
                                            p10_buyout=price, median_buyout=price, quantity=100, num_auctions=10))
        rows += [
            ItemPriceHourly(auction_house=cls.ah, item_id=LINEN, ts=NOW, min_buyout=400, p10_buyout=1000,
                            median_buyout=1000, quantity=120, num_auctions=12),
            ItemPriceHourly(auction_house=cls.ah, item_id=BOLT, ts=NOW, min_buyout=3000, p10_buyout=3000,
                            median_buyout=3000, quantity=100, num_auctions=10),
            ItemPriceHourly(auction_house=cls.ah, item_id=SHIRT, ts=NOW, min_buyout=10000, p10_buyout=10000,
                            median_buyout=10000, quantity=100, num_auctions=10),
        ]
        ItemPriceHourly.objects.bulk_create(rows)

        CurrentListing.objects.bulk_create([
            CurrentListing(auction_house=cls.ah, auction_id=1, item_id=LINEN, is_commodity=True,
                           quantity=20, unit_price=400, time_left="LONG"),
            CurrentListing(auction_house=cls.ah, auction_id=2, item_id=LINEN, is_commodity=True,
                           quantity=50, unit_price=1000, time_left="LONG"),
        ])

        tailoring = Profession.objects.create(id=197, name="Tailoring")
        bolt = Recipe.objects.create(id=1, profession=tailoring, skill_tier_id=1, name="Bolt of Linen Cloth",
                                     crafted_item_id=BOLT)
        RecipeReagent.objects.create(recipe=bolt, item_id=LINEN, quantity=2)
        shirt = Recipe.objects.create(id=2, profession=tailoring, skill_tier_id=1, name="Linen Shirt",
                                      crafted_item_id=SHIRT)
        RecipeReagent.objects.create(recipe=shirt, item_id=BOLT, quantity=1)
        RecipeReagent.objects.create(recipe=shirt, item_id=THREAD, quantity=1)

    def get(self, url):
        r = self.client.get(url)
        self.assertEqual(r.status_code, 200,
                         f"{url} -> {r.status_code}: {r.content[:300]!r}")
        return r.json()


class MarketTests(ApiTestCase):
    def test_houses(self):
        data = self.get("/api/houses/")
        self.assertEqual(len(data["houses"]), 1)
        self.assertEqual(data["houses"][0]["blizzard_ah_id"], 111)

    def test_item_search_and_detail(self):
        self.assertEqual(self.get("/api/items/?q=linen")["count"], 3)
        detail = self.get(f"/api/items/{LINEN}/")
        self.assertEqual(detail["item"]["name"], "Linen Cloth")
        self.assertTrue(detail["item"]["icon"].startswith("/icons/"))

    def test_market_table_and_filters(self):
        house = self.ah.pk
        data = self.get(f"/api/houses/{house}/market/")
        self.assertEqual(data["count"], 3)
        armor = self.get(f"/api/houses/{house}/market/?class=4")
        self.assertEqual([r["item"]["name"]
                         for r in armor["rows"]], ["Linen Shirt"])

    def test_history(self):
        hourly = self.get(
            f"/api/houses/{self.ah.pk}/items/{LINEN}/history/?from=2026-11-26&to=2026-11-27")
        self.assertEqual(hourly["resolution"], "hour")
        self.assertGreater(len(hourly["points"]), 24)
        daily = self.get(
            f"/api/houses/{self.ah.pk}/items/{LINEN}/history/?from=2026-11-01&to=2026-11-27")
        self.assertEqual(daily["resolution"], "day")

    def test_find_deals(self):
        call_command("find_deals", min_hours=24, stdout=io.StringIO())
        deals = self.get("/api/deals/")["deals"]
        self.assertEqual(len(deals), 1)
        self.assertEqual(deals[0]["item"]["id"], LINEN)
        # the 50 at full price aren't a deal
        self.assertEqual(deals[0]["quantity_at_price"], 20)

    def test_item_classes(self):
        names = [c["name"] for c in self.get("/api/item-classes/")["classes"]]
        self.assertIn("Armor", names)


class RollupTests(ApiTestCase):
    def test_rollup_moves_old_hours_to_daily(self):
        hourly_before = ItemPriceHourly.objects.count()
        # Pretend it's 40 days later: every test hour is older than the 30-day window
        call_command("rollup", now="2027-01-06", stdout=io.StringIO())
        self.assertEqual(ItemPriceHourly.objects.count(), 0)
        days = ItemPriceDaily.objects.filter(item_id=LINEN).order_by("date")
        self.assertEqual(days.count(), 4)  # Nov 24 (partial) .. Nov 27
        nov26 = days.get(date=dt.date(2026, 11, 26))
        self.assertEqual(nov26.hours_seen, 24)
        self.assertEqual(nov26.min_buyout, 1000)
        self.assertEqual(sum(d.hours_seen for d in days), hourly_before // 3)

        # History still works, now from the daily table
        daily = self.get(
            f"/api/houses/{self.ah.pk}/items/{LINEN}/history/?from=2026-11-01&to=2026-11-30")
        self.assertEqual(len(daily["points"]), 4)

    def test_rollup_keeps_recent_hours(self):
        before = ItemPriceHourly.objects.count()
        call_command("rollup", now="2026-11-28", stdout=io.StringIO())
        self.assertEqual(ItemPriceHourly.objects.count(), before)

    def test_dry_run_changes_nothing(self):
        before = ItemPriceHourly.objects.count()
        call_command("rollup", now="2027-01-06",
                     dry_run=True, stdout=io.StringIO())
        self.assertEqual(ItemPriceHourly.objects.count(), before)
        self.assertEqual(ItemPriceDaily.objects.count(), 0)


class CheapestListingsTests(TestCase):
    def test_keeps_cheapest_per_item_and_drops_bid_only(self):
        listings = [{"item_id": 1, "unit_price": p}
                    for p in (50, 10, 40, 20, 30)]
        listings += [{"item_id": 2, "unit_price": 5},
                     {"item_id": 2, "unit_price": None}]
        kept = cheapest_listings(listings, per_item=2)
        self.assertEqual(sorted(l["unit_price"]
                         for l in kept if l["item_id"] == 1), [10, 20])
        self.assertEqual([l["unit_price"]
                         for l in kept if l["item_id"] == 2], [5])


class CraftingTests(ApiTestCase):
    def test_crafts_profit(self):
        crafts = {c["name"]: c for c in self.get(
            f"/api/houses/{self.ah.pk}/professions/197/crafts/")["crafts"]}
        shirt = crafts["Linen Shirt"]
        # bolt bought 3000 + thread 10
        self.assertEqual(shirt["cost_buy_all"], 3010)
        # bolt crafted from 2 linen (2000) + thread
        self.assertEqual(shirt["cost_best"], 2010)
        self.assertEqual(shirt["revenue"], 9500)       # 10000 after 5% cut

    def test_tree(self):
        tree = self.get(f"/api/houses/{self.ah.pk}/recipes/2/tree/")["tree"]
        bolt = next(r for r in tree["reagents"] if r["item"]["id"] == BOLT)
        self.assertEqual(bolt["best"]["choice"], "craft")


class SchemaTests(ApiTestCase):
    def test_schema_and_docs(self):
        r = self.client.get("/api/schema/")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(self.client.get("/doc/").status_code, 200)

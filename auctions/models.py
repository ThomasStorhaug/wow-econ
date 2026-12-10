"""
auctions/models.py — data model for the WoW Forever AH collector (EU + US).

Design rules:
- All prices are stored in copper (BigIntegerField). 1g = 10_000c.
- Raw listings are NOT kept historically. Each hourly fetch is collapsed to
  one row per (auction house, item) in ItemPriceHourly.
- Hourly rows are kept ~30 days, then rolled into ItemPriceDaily.
- CurrentListing holds only the latest snapshot (replaced every hour), so you
  can still point at the exact cheap auction behind a deal.

Requires Django >= 5.2 (CompositePrimaryKey).
"""
from django.db import models


class Ruleset(models.Model):
    """
    A WoW Forever ruleset in one region. Forever has one mega realm per
    ruleset per region, so a ruleset effectively *is* the realm.

    Known ruleset ids: 1 = PvP, 2 = Normal, 3 = Roleplay, 15 = Roleplay PvP
    (Hardcore comes later).
    """

    REGION_CHOICES = [("eu", "EU"), ("us", "US")]

    region = models.CharField(max_length=2, choices=REGION_CHOICES)
    blizzard_ruleset_id = models.IntegerField()
    name = models.CharField(max_length=50)  # "PvP", "Normal", ...
    active = models.BooleanField(default=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["region", "blizzard_ruleset_id"], name="uniq_ruleset")
        ]

    def __str__(self):
        return f"{self.region.upper()} {self.name}"


def api_base(region: str) -> str:
    return f"https://{region}.api.blizzard.com"


def dynamic_namespace(region: str) -> str:
    """Rulesets and auctions."""
    return f"dynamic-forever-{region}"


def static_namespace(region: str) -> str:
    """Items and other game data."""
    return f"static-forever-{region}"


# Any valid ruleset id works in the auctions URL today (the id isn't a filter).
FALLBACK_RULESET_ID = 2


class AuctionHouse(models.Model):
    """
    One Blizzard auction house in one region. EU and US use the same ids (110–125).

    Factions follow from the house names in the API (110–112 Alliance,
    113–115 Horde, 116–118 Blackwater, then A/H/B for 119–121 and 123–125).
    Which *ruleset* each house serves is NOT exposed by the API, so `ruleset`
    may be a guess until verified in game: see `ruleset_verified`.
    """

    FACTION_CHOICES = [("alliance", "Alliance"),
                       ("horde", "Horde"), ("neutral", "Blackwater")]

    region = models.CharField(max_length=2, choices=Ruleset.REGION_CHOICES)
    blizzard_ah_id = models.IntegerField(help_text="110–121, 123–125")
    faction = models.CharField(max_length=10, choices=FACTION_CHOICES)
    ruleset = models.ForeignKey(
        Ruleset, null=True, blank=True, on_delete=models.SET_NULL, related_name="auction_houses"
    )
    ruleset_verified = models.BooleanField(default=False)
    active = models.BooleanField(default=True)
    last_modified = models.DateTimeField(
        null=True, blank=True, help_text="Last-Modified of the latest auctions dump"
    )
    commodities_last_modified = models.DateTimeField(
        null=True, blank=True, help_text="Last-Modified of the latest commodities dump"
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["region", "blizzard_ah_id"], name="uniq_ah")
        ]

    @property
    def namespace(self) -> str:
        return dynamic_namespace(self.region)

    @property
    def auctions_url(self) -> str:
        # Use the house's own ruleset when known, so this keeps working if
        # Blizzard starts treating the ruleset id as a filter.
        rs_id = self.ruleset.blizzard_ruleset_id if self.ruleset else FALLBACK_RULESET_ID
        return f"{api_base(self.region)}/data/wow/ruleset/{rs_id}/auctions/{self.blizzard_ah_id}"

    @property
    def commodities_url(self) -> str:
        return f"{self.auctions_url}/commodities"

    def __str__(self):
        rs = self.ruleset.name if self.ruleset else "unknown ruleset"
        flag = "" if self.ruleset_verified else "?"
        return f"{self.region.upper()} {rs}{flag} – {self.get_faction_display()} ({self.blizzard_ah_id})"


class Item(models.Model):
    """
    Static item data. Filled lazily from
    {region}.api.blizzard.com/data/wow/item/{id}?namespace=static-forever-{region}.
    Assumes item ids/data are the same in EU and US.

    Many Classic-era items currently 404 in static-forever, so name lookups
    need a fallback (e.g. a local item dump); `metadata_status` tracks that.
    """

    STATUS_CHOICES = [("pending", "Pending"), ("ok", "OK"),
                      ("missing", "404 from API")]

    id = models.IntegerField(primary_key=True)  # Blizzard item id
    name = models.CharField(max_length=200, blank=True)
    # POOR, COMMON, RARE, ...
    quality = models.CharField(max_length=20, blank=True)
    # Auction house categories. Use the ids for filtering (names depend on locale).
    # Armor / Plate / Head = item_class_id 4, item_subclass_id 4, inventory_type "HEAD".
    item_class = models.CharField(max_length=50, blank=True)
    item_subclass = models.CharField(max_length=50, blank=True)
    # BigIntegerField: Forever returns some subclass ids above the 32-bit integer range
    item_class_id = models.BigIntegerField(null=True, blank=True)
    item_subclass_id = models.BigIntegerField(null=True, blank=True)
    # "HEAD", "WEAPON", "NON_EQUIP"...
    inventory_type = models.CharField(max_length=30, blank=True)
    # "Head", "One-Hand"...
    inventory_type_name = models.CharField(max_length=50, blank=True)
    item_level = models.IntegerField(null=True, blank=True)
    required_level = models.IntegerField(null=True, blank=True)
    vendor_sell_price = models.BigIntegerField(
        null=True, blank=True)  # copper, what a vendor pays you
    # What it costs to buy from a vendor (thread, vials, flux...). Only set for items
    # actually sold by vendors; the Item API's purchase_price alone doesn't prove that.
    vendor_buy_price = models.BigIntegerField(null=True, blank=True)
    # Icon: Blizzard's source URL plus the file name (e.g. "inv_fabric_linen_01").
    # Many items share an icon; files are cached once per name and served from /icons/<name>.jpg.
    icon_url = models.URLField(blank=True)
    icon_name = models.CharField(max_length=100, blank=True, db_index=True)

    @property
    def icon(self) -> str:
        from auctions.icons import icon_path_url
        return icon_path_url(self.icon_name)
    is_commodity = models.BooleanField(
        default=False)  # seen in the commodities feed
    metadata_status = models.CharField(
        max_length=10, choices=STATUS_CHOICES, default="pending")

    class Meta:
        indexes = [
            models.Index(
                fields=["item_class_id", "item_subclass_id"], name="item_category"),
            models.Index(fields=["inventory_type"], name="item_slot"),
        ]

    def __str__(self):
        return self.name or f"Item {self.id}"


class ItemClass(models.Model):
    """Top level of the AH category tree (Weapon, Armor, Trade Goods...). From /data/wow/item-class/index."""

    # Blizzard class id (0 = Consumable)
    id = models.BigIntegerField(primary_key=True)
    name = models.CharField(max_length=50)

    class Meta:
        ordering = ["id"]

    def __str__(self):
        return self.name


class ItemSubclass(models.Model):
    """Second level (Plate, One-Handed Swords, Cloth...). Subclass ids are only unique within a class."""

    item_class = models.ForeignKey(
        ItemClass, on_delete=models.CASCADE, related_name="subclasses")
    # some Forever ids exceed the 32-bit range
    subclass_id = models.BigIntegerField()
    name = models.CharField(max_length=80)

    class Meta:
        ordering = ["item_class", "subclass_id"]
        constraints = [
            models.UniqueConstraint(
                fields=["item_class", "subclass_id"], name="uniq_item_subclass")
        ]

    def __str__(self):
        return f"{self.item_class.name} / {self.name}"


class Snapshot(models.Model):
    """One fetch of one auction house. Lets you audit gaps and failures."""

    auction_house = models.ForeignKey(
        AuctionHouse, on_delete=models.CASCADE, related_name="snapshots")
    fetched_at = models.DateTimeField(db_index=True)
    data_last_modified = models.DateTimeField(null=True)
    listing_count = models.IntegerField(default=0)
    item_count = models.IntegerField(default=0)
    duration_ms = models.IntegerField(default=0)
    ok = models.BooleanField(default=True)
    error = models.TextField(blank=True)

    class Meta:
        ordering = ["-fetched_at"]


class ItemPriceHourly(models.Model):
    """
    One row per item per auction house per snapshot. This is the main table.

    Unit prices = buyout / quantity. Percentiles are weighted by quantity,
    so one stack of 20 counts as 20 units.
    """

    pk = models.CompositePrimaryKey("auction_house", "item", "ts")
    auction_house = models.ForeignKey(AuctionHouse, on_delete=models.CASCADE)
    item = models.ForeignKey(
        Item, on_delete=models.DO_NOTHING, db_constraint=False)
    ts = models.DateTimeField()  # snapshot time, truncated to the hour

    min_buyout = models.BigIntegerField()      # cheapest unit price
    p10_buyout = models.BigIntegerField()      # robust "floor" price
    median_buyout = models.BigIntegerField()
    quantity = models.IntegerField()           # total units listed
    num_auctions = models.IntegerField()       # number of listings

    class Meta:
        indexes = [
            # "price history for item X on AH Y" and "latest prices on AH Y"
            models.Index(fields=["item", "auction_house",
                         "-ts"], name="hourly_item_ah_ts"),
            models.Index(fields=["auction_house", "-ts"], name="hourly_ah_ts"),
        ]


class ItemPriceDaily(models.Model):
    """Rollup of the hourly rows. Kept forever."""

    pk = models.CompositePrimaryKey("auction_house", "item", "date")
    auction_house = models.ForeignKey(AuctionHouse, on_delete=models.CASCADE)
    item = models.ForeignKey(
        Item, on_delete=models.DO_NOTHING, db_constraint=False)
    date = models.DateField()

    min_buyout = models.BigIntegerField()         # lowest of the day
    avg_p10_buyout = models.BigIntegerField()
    avg_median_buyout = models.BigIntegerField()
    avg_quantity = models.IntegerField()
    max_quantity = models.IntegerField()
    # how many hourly snapshots had it listed
    hours_seen = models.SmallIntegerField()

    class Meta:
        indexes = [models.Index(
            fields=["item", "auction_house", "-date"], name="daily_item_ah_date")]


class CurrentListing(models.Model):
    """Raw listings from the LATEST snapshot only. Truncated + bulk-inserted each hour."""

    auction_house = models.ForeignKey(AuctionHouse, on_delete=models.CASCADE)
    auction_id = models.BigIntegerField()
    item = models.ForeignKey(
        Item, on_delete=models.DO_NOTHING, db_constraint=False)
    is_commodity = models.BooleanField(default=False)
    quantity = models.IntegerField()
    bid = models.BigIntegerField(null=True)
    # total buyout (non-commodity)
    buyout = models.BigIntegerField(null=True)
    # per unit (commodity, or buyout/quantity)
    unit_price = models.BigIntegerField(null=True)
    bonus_lists = models.JSONField(
        default=list, blank=True)  # e.g. random suffix info
    time_left = models.CharField(max_length=12)

    class Meta:
        indexes = [models.Index(
            fields=["auction_house", "item"], name="current_ah_item")]


class Deal(models.Model):
    """Output of find_deals. Recomputed after each snapshot."""

    auction_house = models.ForeignKey(AuctionHouse, on_delete=models.CASCADE)
    item = models.ForeignKey(
        Item, on_delete=models.DO_NOTHING, db_constraint=False)
    found_at = models.DateTimeField(db_index=True)
    current_price = models.BigIntegerField()    # current min unit buyout
    baseline_price = models.BigIntegerField()   # e.g. 14-day median of p10
    discount = models.FloatField()              # 1 - current/baseline
    quantity_at_price = models.IntegerField()
    # after the AH cut (5% faction, 15% Blackwater)
    est_profit = models.BigIntegerField()
    rule = models.CharField(max_length=50, default="below_median")
    active = models.BooleanField(default=True)

    class Meta:
        indexes = [models.Index(
            fields=["auction_house", "active", "-discount"], name="deal_lookup")]


# ---------------------------------------------------------------------------
# Professions & crafting
# ---------------------------------------------------------------------------


class Profession(models.Model):
    id = models.IntegerField(primary_key=True)  # Blizzard profession id
    name = models.CharField(max_length=50)

    def __str__(self):
        return self.name


class Recipe(models.Model):
    """
    One recipe from /data/wow/recipe/{id} (static-forever).

    crafted_item is null for recipes that don't make an item (most Enchanting).
    Quantity is min/max because some recipes make a random amount (e.g. 1–3).
    """

    id = models.IntegerField(primary_key=True)  # Blizzard recipe id
    profession = models.ForeignKey(
        Profession, on_delete=models.CASCADE, related_name="recipes")
    skill_tier_id = models.IntegerField()
    category = models.CharField(max_length=100, blank=True)
    name = models.CharField(max_length=200)
    crafted_item = models.ForeignKey(
        "Item", null=True, blank=True, on_delete=models.SET_NULL,
        db_constraint=False, related_name="crafted_by",
    )
    crafted_quantity_min = models.FloatField(default=1)
    crafted_quantity_max = models.FloatField(default=1)
    # full API response, for odd recipes
    raw = models.JSONField(default=dict, blank=True)
    # what the importer had to work around
    parse_notes = models.TextField(blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    @property
    def crafted_quantity_avg(self) -> float:
        return (self.crafted_quantity_min + self.crafted_quantity_max) / 2

    def __str__(self):
        return f"{self.profession}: {self.name}"


class RecipeReagent(models.Model):
    pk = models.CompositePrimaryKey("recipe", "item")
    recipe = models.ForeignKey(
        Recipe, on_delete=models.CASCADE, related_name="reagents")
    item = models.ForeignKey(
        "Item", on_delete=models.DO_NOTHING, db_constraint=False)
    quantity = models.IntegerField()


class CraftProfit(models.Model):
    """
    Optional stored output of the crafting engine (auctions/crafting.py), e.g. from a
    nightly command, so you can chart a recipe's profit over time. The browse API
    computes live and doesn't need this table.
    """

    pk = models.CompositePrimaryKey("auction_house", "recipe", "computed_at")
    auction_house = models.ForeignKey("AuctionHouse", on_delete=models.CASCADE)
    recipe = models.ForeignKey(Recipe, on_delete=models.CASCADE)
    computed_at = models.DateTimeField()
    cost_buy_all = models.BigIntegerField(null=True)   # every reagent bought
    # cheapest make-or-buy per reagent
    cost_best = models.BigIntegerField(null=True)
    revenue = models.BigIntegerField(null=True)        # after AH cut
    profit_buy_all = models.BigIntegerField(null=True)
    profit_best = models.BigIntegerField(null=True)
    margin_best = models.FloatField(null=True)
    crafted_units_listed = models.IntegerField(default=0)

    class Meta:
        indexes = [models.Index(fields=[
                                "auction_house", "-computed_at", "-profit_best"], name="craft_profit_lookup")]

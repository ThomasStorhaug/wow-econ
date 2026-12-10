"""
auctions/serializers.py — response shapes for the API.

These are plain `Serializer`s (not `ModelSerializer`s) because the views build
their responses as dicts, not straight from model instances. Here they are used
for OUTPUT only:

  1. drf-spectacular reads them to write the OpenAPI schema -> real TypeScript types.
  2. The view passes its dict through them (`Serializer(data_dict).data`), so the
     response is guaranteed to match the schema: a field missing from the
     serializer is never sent, so the docs and the API can't drift apart.

Build them bottom-up: small reusable pieces (Item, House) first, then the
pieces that nest them (Deal), then the full response (DealListResponse).
"""
from rest_framework import serializers

# ----------------------------------------------------------- reusable pieces


class ItemSerializer(serializers.Serializer):
    """The `item` object that appears in most responses (see market_views.item_dict)."""

    id = serializers.IntegerField()
    name = serializers.CharField()
    icon = serializers.CharField(
        help_text="Path on this server, e.g. /icons/inv_fabric_linen_01.jpg")
    quality = serializers.CharField(
        help_text="POOR, COMMON, UNCOMMON, RARE, EPIC… or empty if unknown")
    item_class = serializers.CharField()
    item_subclass = serializers.CharField()
    item_class_id = serializers.IntegerField(allow_null=True)
    item_subclass_id = serializers.IntegerField(allow_null=True)
    inventory_type = serializers.CharField(
        help_text='Slot, e.g. "HEAD"; empty if unknown')
    item_level = serializers.IntegerField(allow_null=True)
    required_level = serializers.IntegerField(allow_null=True)
    is_commodity = serializers.BooleanField()
    # allow_null=True -> `number | null` in TypeScript
    vendor_buy_price = serializers.IntegerField(
        allow_null=True, help_text="Copper")
    vendor_sell_price = serializers.IntegerField(
        allow_null=True, help_text="Copper")


class HouseSerializer(serializers.Serializer):
    """The `house` object (see market_views.house_dict)."""

    id = serializers.IntegerField(
        help_text="Database id, used as {house} in URLs")
    region = serializers.ChoiceField(choices=["eu", "us"])  # -> "eu" | "us"
    blizzard_ah_id = serializers.IntegerField()
    faction = serializers.ChoiceField(choices=["alliance", "horde", "neutral"])
    ruleset = serializers.CharField(allow_null=True)
    ruleset_id = serializers.IntegerField(allow_null=True)


class PriceSerializer(serializers.Serializer):
    """The `price` object (see market_views.price_dict). All copper."""
    min = serializers.IntegerField()
    p10 = serializers.IntegerField()
    median = serializers.IntegerField()
    quantity = serializers.IntegerField()
    auctions = serializers.IntegerField()


class MarketRowSerializer(serializers.Serializer):
    item = ItemSerializer()
    price = PriceSerializer()
    p10_24h_ago = serializers.IntegerField(allow_null=True)
    p10_avg_7d = serializers.IntegerField(allow_null=True)
    change_24h = serializers.FloatField(
        allow_null=True, help_text="0.1 = +10%")
    vs_7d = serializers.FloatField(allow_null=True, help_text="0.1 = +10%")


class HistoryPointSerializer(serializers.Serializer):
    t = serializers.CharField(help_text="ISO datetime (hour) or date (day)")
    min = serializers.IntegerField()
    p10 = serializers.IntegerField()
    median = serializers.IntegerField()
    quantity = serializers.IntegerField()
    auctions = serializers.IntegerField(
        required=False, help_text="Hourly points only")
    max_quantity = serializers.IntegerField(
        required=False, help_text="Daily points only")
    hours_seen = serializers.IntegerField(
        required=False, help_text="Daily points only")


# -------------------------------------------------------------------- deals


class DealSerializer(serializers.Serializer):
    house = HouseSerializer()  # nesting: a serializer used as a field
    item = ItemSerializer()
    found_at = serializers.DateTimeField()
    current_price = serializers.IntegerField(
        help_text="Cheapest unit price now (copper)")
    baseline_price = serializers.IntegerField(
        help_text="14-day average p10 (copper)")
    discount = serializers.FloatField(help_text="0.4 = 40% below baseline")
    quantity_at_price = serializers.IntegerField(
        help_text="Units listed at or below the deal threshold")
    est_profit = serializers.IntegerField(help_text="Copper, after AH cut")
    rule = serializers.CharField()


class DealListResponseSerializer(serializers.Serializer):
    count = serializers.IntegerField(
        help_text="Total matching deals (before limit/offset)")
    deals = DealSerializer(many=True)  # many=True -> an array of Deal

# ---------------------------------------------------------------------- market


class MarketTableSerializer(serializers.Serializer):
    house = HouseSerializer()
    snapshot = serializers.DateTimeField(allow_null=True)
    count = serializers.IntegerField()
    rows = MarketRowSerializer(many=True)


class ItemHistorySerializer(serializers.Serializer):
    house = HouseSerializer()
    item = ItemSerializer()
    resolution = serializers.ChoiceField(choices=["hour", "day"])
    from_ = serializers.DateField(source="from")
    to = serializers.DateField()
    point = HistoryPointSerializer()


class HouseSnapshotSerializer(HouseSerializer):
    latest_snapshot = serializers.DateTimeField(allow_null=True)


class HouseListSerializer(serializers.Serializer):
    houses = HouseSnapshotSerializer(many=True)

"""
auctions/category_views.py — the AH category tree for building filter menus.

GET /api/item-classes/            every class -> subclasses -> slots, with item counts
GET /api/item-classes/?house=3    counts only items listed in that house's latest snapshot

The tree merges two sources:
  - ItemClass / ItemSubclass, synced from Blizzard's item-class endpoints (if Forever has them)
  - the categories actually found on items, so nothing is missing if the endpoints don't exist
Slots (inventory types) come from the items, since Blizzard has no endpoint listing them per subclass.

Use the ids with /api/houses/{house}/market/?class=4&subclass=4&slot=HEAD
"""
from django.db.models import Count, Max
from django.shortcuts import get_object_or_404
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import serializers
from rest_framework.response import Response
from rest_framework.views import APIView

from auctions.models import (AuctionHouse, Item, ItemClass, ItemPriceHourly,
                             ItemSubclass)

# ------------------------------------------------------------------ serializers


class SlotSerializer(serializers.Serializer):
    type = serializers.CharField(help_text='Use as ?slot=, e.g. "HEAD"')
    name = serializers.CharField(help_text='e.g. "Head"')
    item_count = serializers.IntegerField()


class SubclassSerializer(serializers.Serializer):
    id = serializers.IntegerField(
        help_text="Use as ?subclass= (only unique within its class)")
    name = serializers.CharField()
    item_count = serializers.IntegerField()
    slots = SlotSerializer(many=True)


class ClassSerializer(serializers.Serializer):
    id = serializers.IntegerField(help_text="Use as ?class=")
    name = serializers.CharField()
    item_count = serializers.IntegerField()
    subclasses = SubclassSerializer(many=True)


class ItemClassTreeSerializer(serializers.Serializer):
    house = serializers.IntegerField(
        allow_null=True, help_text="Counts are limited to this house, if given")
    classes = ClassSerializer(many=True)
    unknown_count = serializers.IntegerField(
        help_text="Items with no category (not in the item API). ?class=unknown")


# ------------------------------------------------------------------------ view


@extend_schema(
    tags=["market"],
    summary="Auction house category tree",
    description="Classes → subclasses → slots with item counts, for building filter menus. "
                "Filter the market table with `class`, `subclass` and `slot`.",
    parameters=[OpenApiParameter("house", OpenApiTypes.INT, OpenApiParameter.QUERY,
                                 description="Count only items listed in this house's latest snapshot")],
    responses=ItemClassTreeSerializer,
)
class ItemClassTree(APIView):
    def get(self, request):
        items = Item.objects.all()
        house_id = request.query_params.get("house")
        if house_id:
            ah = get_object_or_404(AuctionHouse, pk=int(house_id))
            ts = ItemPriceHourly.objects.filter(
                auction_house=ah).aggregate(t=Max("ts"))["t"]
            items = items.filter(id__in=ItemPriceHourly.objects.filter(
                auction_house=ah, ts=ts).values("item_id"))

        # Start with the synced tree (may be empty)
        classes: dict[int, dict] = {}
        for c in ItemClass.objects.all():
            classes[c.id] = {"id": c.id, "name": c.name,
                             "item_count": 0, "subclasses": {}}
        for sc in ItemSubclass.objects.all():
            classes[sc.item_class_id]["subclasses"][sc.subclass_id] = {
                "id": sc.subclass_id, "name": sc.name, "item_count": 0, "slots": {},
            }

        # Add counts (and any categories the synced tree doesn't know) from the items
        rows = (
            items.filter(item_class_id__isnull=False)
            .values("item_class_id", "item_class", "item_subclass_id", "item_subclass",
                    "inventory_type", "inventory_type_name")
            .annotate(n=Count("id"))
        )
        for r in rows:
            c = classes.setdefault(r["item_class_id"], {
                "id": r["item_class_id"], "name": r["item_class"], "item_count": 0, "subclasses": {},
            })
            c["item_count"] += r["n"]
            if r["item_subclass_id"] is None:
                continue
            sc = c["subclasses"].setdefault(r["item_subclass_id"], {
                "id": r["item_subclass_id"], "name": r["item_subclass"], "item_count": 0, "slots": {},
            })
            sc["item_count"] += r["n"]
            # Only list real equipment slots, not "NON_EQUIP"
            if r["inventory_type"] and r["inventory_type"] != "NON_EQUIP":
                slot = sc["slots"].setdefault(r["inventory_type"], {
                    "type": r["inventory_type"], "name": r["inventory_type_name"], "item_count": 0,
                })
                slot["item_count"] += r["n"]

        data = {
            "house": int(house_id) if house_id else None,
            "classes": [
                {**c, "subclasses": [
                    {**sc, "slots": sorted(sc["slots"].values(),
                                           key=lambda s: s["name"])}
                    for sc in sorted(c["subclasses"].values(), key=lambda s: s["id"])
                ]}
                for c in sorted(classes.values(), key=lambda c: c["id"])
            ],
            "unknown_count": items.filter(item_class_id__isnull=True).count(),
        }
        return Response(ItemClassTreeSerializer(data).data)

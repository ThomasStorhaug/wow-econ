"""
auctions/market_views.py — houses, prices, history and deals.

GET /api/houses/                                     active auction houses
GET /api/items/?q=linen                              item search
GET /api/items/{item}/                               item info + current price in every house
GET /api/houses/{house}/market/?q=&quality=&sort=    latest price table (paged)
GET /api/houses/{house}/items/{item}/history/        price history (hourly or daily)
GET /api/deals/?house=&region=&min_profit=           current deals from find_deals

All money is in copper. {house} is the AuctionHouse primary key.
"""
from datetime import datetime, time, timedelta, timezone

from django.db.models import Avg, Count, Max, Min, Q
from django.db.models.functions import TruncDate
from django.shortcuts import get_object_or_404
from django.utils.dateparse import parse_date
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework.response import Response
from rest_framework.views import APIView

from auctions.models import (AuctionHouse, Deal, Item, ItemPriceDaily,
                             ItemPriceHourly)
from auctions.serializers import (DealListResponseSerializer,
                                  HouseListSerializer, ItemHistorySerializer,
                                  MarketTableSerializer)

MAX_LIMIT = 500


def P(name, type_=OpenApiTypes.STR, **kw):
    return OpenApiParameter(name, type_, OpenApiParameter.QUERY, **kw)


def latest_ts(ah):
    return ItemPriceHourly.objects.filter(auction_house=ah).aggregate(t=Max("ts"))["t"]


def item_dict(item: Item) -> dict:
    return {
        "id": item.id,
        "name": item.name or f"Item {item.id}",
        "icon": item.icon,  # path on this server, e.g. /icons/inv_fabric_linen_01.jpg
        "quality": item.quality,
        "item_class": item.item_class,
        "item_subclass": item.item_subclass,
        "item_class_id": item.item_class_id,
        "item_subclass_id": item.item_subclass_id,
        "inventory_type": item.inventory_type,
        "item_level": item.item_level,
        "required_level": item.required_level,
        "is_commodity": item.is_commodity,
        "vendor_buy_price": item.vendor_buy_price,
        "vendor_sell_price": item.vendor_sell_price,
    }


def house_dict(ah: AuctionHouse) -> dict:
    return {
        "id": ah.pk,
        "region": ah.region,
        "blizzard_ah_id": ah.blizzard_ah_id,
        "faction": ah.faction,
        "ruleset": ah.ruleset.name if ah.ruleset else None,
        "ruleset_id": ah.ruleset.blizzard_ruleset_id if ah.ruleset else None,
    }


def price_dict(row: ItemPriceHourly) -> dict:
    return {
        "min": row.min_buyout,
        "p10": row.p10_buyout,
        "median": row.median_buyout,
        "quantity": row.quantity,
        "auctions": row.num_auctions,
    }


def paging(request) -> tuple[int, int]:
    limit = min(int(request.query_params.get("limit", 100)), MAX_LIMIT)
    offset = max(int(request.query_params.get("offset", 0)), 0)
    return limit, offset


# --------------------------------------------------------------------- houses


@extend_schema(tags=["market"], summary="List auction houses", responses=HouseListSerializer,
               parameters=[P("region", enum=["eu", "us"])])
class HouseList(APIView):
    def get(self, request):
        qs = AuctionHouse.objects.filter(active=True).select_related(
            "ruleset").order_by("region", "blizzard_ah_id")
        if region := request.query_params.get("region"):
            qs = qs.filter(region=region)
        last = dict(
            ItemPriceHourly.objects.values_list("auction_house").annotate(
                t=Max("ts")).values_list("auction_house", "t")
        )
        return Response(HouseListSerializer({"houses": [{**house_dict(ah), "latest_snapshot": last.get(ah.pk)} for ah in qs]}).data)


# ---------------------------------------------------------------------- items

# region
@extend_schema(tags=["market"], summary="Search items", responses=OpenApiTypes.OBJECT,
               parameters=[P("q", description="Name contains (case-insensitive), or an item id"),
                           P("limit", OpenApiTypes.INT, default=100), P("offset", OpenApiTypes.INT, default=0)])
class ItemSearch(APIView):
    @extend_schema(operation_id="items_search")
    def get(self, request):
        q = request.query_params.get("q", "").strip()
        qs = Item.objects.all().order_by("name")
        if q.isdigit():
            qs = qs.filter(id=int(q))
        elif q:
            qs = qs.filter(name__icontains=q)
        limit, offset = paging(request)
        return Response({"count": qs.count(), "items": [item_dict(i) for i in qs[offset:offset + limit]]})


@extend_schema(tags=["market"], summary="Item details and current price in every house",
               responses=OpenApiTypes.OBJECT, parameters=[P("region", enum=["eu", "us"])])
class ItemDetail(APIView):
    @extend_schema(operation_id="item_detail")
    def get(self, request, item):
        it = get_object_or_404(Item, pk=item)
        houses = AuctionHouse.objects.filter(
            active=True).select_related("ruleset")
        if region := request.query_params.get("region"):
            houses = houses.filter(region=region)
        prices = []
        for ah in houses:
            ts = latest_ts(ah)
            row = ItemPriceHourly.objects.filter(
                auction_house=ah, item=it, ts=ts).first() if ts else None
            prices.append({"house": house_dict(ah), "snapshot": ts,
                          "price": price_dict(row) if row else None})
        return Response({"item": item_dict(it), "prices": prices})
# endregion


# --------------------------------------------------------------------- market
# region
MARKET_SORTS = {
    "name": "item__name", "p10": "-p10_buyout", "min": "-min_buyout", "median": "-median_buyout",
    "quantity": "-quantity", "auctions": "-num_auctions",
}


@extend_schema(
    tags=["market"], summary="Latest price table for a house", responses=MarketTableSerializer,
    description="One row per item listed in the latest snapshot, with 24h-ago p10 and 7-day average p10 "
                "for trend arrows. `change_24h` / `vs_7d` are fractions (0.1 = +10%).",
    parameters=[
        P("q", description="Item name contains"),
        P("quality", description="e.g. COMMON, UNCOMMON, RARE, EPIC"),
        P("item_class", description="e.g. Trade Goods, Consumable"),
        P("ids", description="Comma-separated item ids"),
        P("sort", enum=sorted(MARKET_SORTS), default="quantity"),
        P("limit", OpenApiTypes.INT, default=100), P(
            "offset", OpenApiTypes.INT, default=0),
        P("class", description="Item class id from /api/item-classes/, or `unknown`"),
        P("subclass", OpenApiTypes.INT,
          description="Item subclass id (use together with class)"),
        P("slot", description="Inventory type, e.g. HEAD, CHEST, WEAPON, 2HWEAPON"),
        P("min_level", OpenApiTypes.INT, description="Minimum required level"),
        P("max_level", OpenApiTypes.INT, description="Maximum required level"),
    ],
)
class MarketTable(APIView):
    def get(self, request, house):
        ah = get_object_or_404(AuctionHouse, pk=house)
        ts = latest_ts(ah)
        if ts is None:
            return Response({"house": house_dict(ah), "snapshot": None, "count": 0, "rows": []})

        qs = ItemPriceHourly.objects.filter(
            auction_house=ah, ts=ts).select_related("item")
        qp = request.query_params
        if q := qp.get("q"):
            qs = qs.filter(item__name__icontains=q)
        if quality := qp.get("quality"):
            qs = qs.filter(item__quality=quality.upper())
        if item_class := qp.get("item_class"):
            qs = qs.filter(item__item_class__iexact=item_class)
        if c := qp.get("class"):
            if c == "unknown":
                qs = qs.filter(item__item_class_id__isnull=True)
            else:
                qs = qs.filter(item__item_class_id=int(c))
        if sc := qp.get("subclass"):
            qs = qs.filter(item__item_subclass_id=int(sc))
        if slot := qp.get("slot"):
            qs = qs.filter(item__inventory_type=slot.upper())
        if lv := qp.get("min_level"):
            qs = qs.filter(item__required_level__gte=int(lv))
        if lv := qp.get("max_level"):
            qs = qs.filter(item__required_level__lte=int(lv))
        if ids := qp.get("ids"):
            qs = qs.filter(item_id__in=[int(x)
                           for x in ids.split(",") if x.strip().isdigit()])
        qs = qs.order_by(MARKET_SORTS.get(
            qp.get("sort", "quantity"), "-quantity"))

        limit, offset = paging(request)
        count = qs.count()
        rows = list(qs[offset:offset + limit])
        page_ids = [r.item_id for r in rows]

        # Trend context for just this page
        day_ago = dict(
            ItemPriceHourly.objects.filter(
                auction_house=ah, ts=ts - timedelta(hours=24), item_id__in=page_ids)
            .values_list("item_id", "p10_buyout")
        )
        week_avg = dict(
            ItemPriceHourly.objects.filter(
                auction_house=ah, ts__gte=ts - timedelta(days=7), item_id__in=page_ids)
            .values("item_id").annotate(a=Avg("p10_buyout")).values_list("item_id", "a")
        )

        def rel(now, then):
            return round(now / then - 1, 4) if then else None

        out = []
        for r in rows:
            p24, p7 = day_ago.get(r.item_id), week_avg.get(r.item_id)
            out.append({
                "item": item_dict(r.item),
                "price": price_dict(r),
                "p10_24h_ago": p24,
                "p10_avg_7d": round(p7) if p7 else None,
                "change_24h": rel(r.p10_buyout, p24),
                "vs_7d": rel(r.p10_buyout, p7),
            })
        return Response(MarketTableSerializer({"house": house_dict(ah), "snapshot": ts, "count": count, "rows": out}).data)
# endregion

# -------------------------------------------------------------------- history
# region


@extend_schema(
    tags=["market"], summary="Price history for one item in one house", responses=ItemHistorySerializer,
    description="`resolution=hour` returns the raw hourly points (kept ~30 days). "
                "`resolution=day` returns daily points: built from hourly data where it still exists, "
                "otherwise from the daily rollup. Default: hour for ranges up to 7 days, else day.",
    parameters=[
        P("from", OpenApiTypes.DATE, description="Start date (default: 30 days ago)"),
        P("to", OpenApiTypes.DATE, description="End date, inclusive (default: today)"),
        P("resolution", enum=["hour", "day"]),
    ],
)
class ItemHistory(APIView):
    def get(self, request, house, item):
        ah = get_object_or_404(AuctionHouse, pk=house)
        it = get_object_or_404(Item, pk=item)
        qp = request.query_params

        today = datetime.now(timezone.utc).date()
        d_to = parse_date(qp.get("to", "")) or today
        d_from = parse_date(qp.get("from", "")) or d_to - timedelta(days=30)
        resolution = qp.get("resolution") or (
            "hour" if (d_to - d_from).days <= 7 else "day")
        start = datetime.combine(d_from, time.min, tzinfo=timezone.utc)
        end = datetime.combine(d_to + timedelta(days=1),
                               time.min, tzinfo=timezone.utc)

        hourly = ItemPriceHourly.objects.filter(
            auction_house=ah, item=it, ts__gte=start, ts__lt=end)

        if resolution == "hour":
            points = [{"t": r.ts.isoformat(), **price_dict(r)}
                      for r in hourly.order_by("ts")]
        else:
            from_hourly = {
                r["date"]: {
                    "t": r["date"].isoformat(), "min": r["mn"], "p10": round(r["p10"]), "median": round(r["med"]),
                    "quantity": round(r["qty"]), "max_quantity": r["mx"], "hours_seen": r["n"],
                }
                for r in hourly.annotate(date=TruncDate("ts")).values("date").annotate(
                    mn=Min("min_buyout"), p10=Avg("p10_buyout"), med=Avg("median_buyout"),
                    qty=Avg("quantity"), mx=Max("quantity"), n=Count("ts"),
                )
            }
            from_daily = {
                d.date: {
                    "t": d.date.isoformat(), "min": d.min_buyout, "p10": d.avg_p10_buyout, "median": d.avg_median_buyout,
                    "quantity": d.avg_quantity, "max_quantity": d.max_quantity, "hours_seen": d.hours_seen,
                }
                for d in ItemPriceDaily.objects.filter(auction_house=ah, item=it, date__gte=d_from, date__lte=d_to)
            }
            # hourly wins where both exist
            merged = {**from_daily, **from_hourly}
            points = [merged[k] for k in sorted(merged)]

        return Response({
            "house": house_dict(ah), "item": item_dict(it), "resolution": resolution,
            "from": d_from, "to": d_to, "points": points,
        })
# endregion

# ---------------------------------------------------------------------- deals
# region


DEAL_SORTS = {"profit": "-est_profit",
              "discount": "-discount", "found": "-found_at"}


@extend_schema(
    tags=["market"], summary="Current deals",
    # <- the schema now comes from the serializer
    responses=DealListResponseSerializer,
    description="Listings well below the item's 14-day baseline, written by `manage.py find_deals` "
                "after each snapshot. `est_profit` = for every unit listed at or below the deal price: "
                "baseline after AH cut minus what you pay.",
    parameters=[
        P("house", OpenApiTypes.INT), P("region", enum=["eu", "us"]),
        P("faction", enum=["alliance", "horde", "neutral"]),
        P("min_profit", OpenApiTypes.INT, description="Copper"),
        P("min_discount", OpenApiTypes.FLOAT,
          description="0.3 = at least 30% below baseline"),
        P("sort", enum=sorted(DEAL_SORTS), default="profit"),
        P("limit", OpenApiTypes.INT, default=100), P(
            "offset", OpenApiTypes.INT, default=0),
    ],
)
class DealList(APIView):
    def get(self, request):
        qp = request.query_params
        qs = Deal.objects.filter(active=True).select_related(
            "item", "auction_house__ruleset")
        if h := qp.get("house"):
            qs = qs.filter(auction_house_id=int(h))
        if region := qp.get("region"):
            qs = qs.filter(auction_house__region=region)
        if faction := qp.get("faction"):
            qs = qs.filter(auction_house__faction=faction)
        if mp := qp.get("min_profit"):
            qs = qs.filter(est_profit__gte=int(mp))
        if md := qp.get("min_discount"):
            qs = qs.filter(discount__gte=float(md))
        qs = qs.order_by(DEAL_SORTS.get(
            qp.get("sort", "profit"), "-est_profit"))

        limit, offset = paging(request)
        data = {
            "count": qs.count(),
            "deals": [
                {
                    "house": house_dict(d.auction_house),
                    "item": item_dict(d.item),
                    "found_at": d.found_at,
                    "current_price": d.current_price,
                    "baseline_price": d.baseline_price,
                    "discount": round(d.discount, 4),
                    "quantity_at_price": d.quantity_at_price,
                    "est_profit": d.est_profit,
                    "rule": d.rule,
                }
                for d in qs[offset:offset + limit]
            ],
        }
        # Passing the dict through the serializer makes the response match the schema exactly
        return Response(DealListResponseSerializer(data).data)
# endregion

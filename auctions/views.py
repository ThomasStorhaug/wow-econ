"""
auctions/views.py — crafting endpoints.

GET /api/houses/{house}/professions/
    Professions with recipe counts.

GET /api/houses/{house}/professions/{prof}/crafts/?sort=profit_best&crafting=197,171&min_listed=5
    Every recipe in the profession with projected cost, revenue and profit.
    crafting = profession ids you can use for intermediate reagents (default: all).

GET /api/houses/{house}/recipes/{recipe}/tree/?quantity=1&depth=6&crafting=...
    Full make-or-buy drill-down for one recipe.

{house} is the AuctionHouse primary key.
"""
from django.db.models import Count
from django.shortcuts import get_object_or_404
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import (OpenApiExample, OpenApiParameter,
                                   extend_schema)
from rest_framework.response import Response
from rest_framework.views import APIView

from auctions.crafting import Engine
from auctions.models import AuctionHouse, Profession

SORT_FIELDS = {"profit_best", "profit_buy_all",
               "margin_best", "revenue", "cost_best", "name"}


def _crafting_param(request) -> set[int] | None:
    raw = request.query_params.get("crafting")
    if not raw:
        return None
    return {int(x) for x in raw.split(",") if x.strip().isdigit()}


def _meta(engine: Engine, ah: AuctionHouse) -> dict:
    return {"house": str(ah), "snapshot": engine.ts, "ah_cut": engine.ah_cut}


CRAFTING_PARAM = OpenApiParameter(
    "crafting", OpenApiTypes.STR, OpenApiParameter.QUERY,
    description="Comma-separated profession ids allowed to craft intermediate reagents, "
    "e.g. `197,171`. Default: all professions.",
)

CRAFT_ROW_EXAMPLE = {
    "recipe_id": 2,
    "name": "Linen Shirt",
    "category": "Shirts",
    "crafted_item": {"id": 2577, "name": "Linen Shirt"},
    "crafted_quantity": 1.0,
    "cost_buy_all": 310,
    "cost_best": 210,
    "revenue": 950,
    "sell_via": "ah",
    "profit_buy_all": 640,
    "profit_best": 740,
    "margin_best": 3.52,
    "crafted_units_listed": 50,
    "missing_prices": [],
}

META_EXAMPLE = {
    "house": "EU Normal – Alliance (111)", "snapshot": "2026-11-27T10:00:00Z", "ah_cut": 0.05}


@extend_schema(tags=["crafting"])
class ProfessionList(APIView):
    @extend_schema(
        summary="List professions",
        description="Professions that have at least one imported recipe.",
        responses=OpenApiTypes.OBJECT,
        examples=[OpenApiExample("Example", response_only=True, value={
            "house": "EU Normal – Alliance (111)",
            "professions": [{"id": 197, "name": "Tailoring", "recipe_count": 112}],
        })],
    )
    def get(self, request, house):
        ah = get_object_or_404(AuctionHouse, pk=house)
        profs = Profession.objects.annotate(
            recipe_count=Count("recipes")).filter(recipe_count__gt=0)
        return Response({
            "house": str(ah),
            "professions": [{"id": p.id, "name": p.name, "recipe_count": p.recipe_count} for p in profs],
        })


@extend_schema(tags=["crafting"])
class ProfessionCrafts(APIView):
    @extend_schema(
        summary="Browse a profession's crafts",
        description=(
            "Every recipe in the profession with projected cost, revenue and profit, "
            "using the latest snapshot of the auction house. All money is in copper.\n\n"
            "- `cost_buy_all`: every reagent bought (AH p10 or vendor, whichever is cheaper)\n"
            "- `cost_best`: each reagent bought *or crafted*, recursively, whichever is cheaper\n"
            "- `revenue`: crafted quantity × max(AH p10 after cut, vendor sell price)\n"
            "- `profit_*` / `margin_best`: `null` when a price is missing (see `missing_prices`)"
        ),
        parameters=[
            OpenApiParameter("sort", OpenApiTypes.STR, OpenApiParameter.QUERY,
                             enum=sorted(SORT_FIELDS), default="profit_best",
                             description="Sort field (descending, except `name`)."),
            OpenApiParameter("min_listed", OpenApiTypes.INT, OpenApiParameter.QUERY, default=0,
                             description="Hide crafts whose output has fewer units listed on the AH."),
            CRAFTING_PARAM,
        ],
        responses=OpenApiTypes.OBJECT,
        examples=[OpenApiExample("Example", response_only=True, value={
            **META_EXAMPLE, "profession": "Tailoring", "crafts": [CRAFT_ROW_EXAMPLE],
        })],
    )
    def get(self, request, house, prof):
        ah = get_object_or_404(AuctionHouse, pk=house)
        profession = get_object_or_404(Profession, pk=prof)
        engine = Engine.for_house(ah, _crafting_param(request))

        rows = [engine.recipe_summary(
            r) for r in engine.recipes.values() if r.profession_id == profession.id]

        min_listed = int(request.query_params.get("min_listed", 0))
        if min_listed:
            rows = [r for r in rows if r["crafted_units_listed"] >= min_listed]

        sort = request.query_params.get("sort", "profit_best")
        if sort not in SORT_FIELDS:
            sort = "profit_best"
        if sort == "name":
            rows.sort(key=lambda r: r["name"])
        else:
            # None (unknown) always last
            rows.sort(key=lambda r: (r[sort] is None, -(r[sort] or 0)))

        return Response({**_meta(engine, ah), "profession": profession.name, "crafts": rows})


@extend_schema(tags=["crafting"])
class RecipeTree(APIView):
    @extend_schema(
        summary="Make-or-buy tree for a recipe",
        description=(
            "Drill-down of a recipe's reagents. Each reagent node has its `buy` price, "
            "every recipe that crafts it (`craft_options`, expanded the same way), and the "
            "cheaper `best` choice. Cycle-safe; past `depth` the reagent's overall best cost is used."
        ),
        parameters=[
            OpenApiParameter("quantity", OpenApiTypes.FLOAT, OpenApiParameter.QUERY, default=1,
                             description="Number of crafts."),
            OpenApiParameter("depth", OpenApiTypes.INT, OpenApiParameter.QUERY, default=6,
                             description="How many crafted layers to expand (max 10)."),
            CRAFTING_PARAM,
        ],
        responses=OpenApiTypes.OBJECT,
        examples=[OpenApiExample("Example", response_only=True, value={
            **META_EXAMPLE,
            "summary": CRAFT_ROW_EXAMPLE,
            "tree": {
                "recipe_id": 2, "name": "Linen Shirt", "profession": "Tailoring",
                "crafts_needed": 1.0, "cost_buy_all_total": 310, "cost_best_total": 210,
                "reagents": [{
                    "item": {"id": 2996, "name": "Bolt of Linen Cloth"},
                    "quantity": 1.0,
                    "buy": {"unit": 300, "total": 300, "source": "ah"},
                    "craft_options": ["…recipe nodes like the root…"],
                    "best": {"total": 200, "unit": 200, "choice": "craft", "recipe_id": 1},
                    "expanded": True,
                }],
            },
        })],
    )
    def get(self, request, house, recipe):
        ah = get_object_or_404(AuctionHouse, pk=house)
        engine = Engine.for_house(ah, _crafting_param(request))
        r = engine.recipes.get(recipe)
        if r is None:
            return Response({"detail": "Recipe not found"}, status=404)

        quantity = float(request.query_params.get("quantity", 1))
        depth = min(int(request.query_params.get("depth", 6)), 10)
        summary = engine.recipe_summary(r)
        # quantity = number of crafts
        tree = engine.recipe_tree(r, quantity * r.qty_avg, depth)
        return Response({**_meta(engine, ah), "summary": summary, "tree": tree})

"""
auctions/crafting.py — make-or-buy pricing engine.

For one auction house and its latest snapshot, it works out for EVERY item the
cheapest way to obtain one unit:
    - buy on the AH   (p10 unit price of the latest snapshot)
    - buy from vendor (Item.vendor_buy_price)
    - craft it        (sum of the reagents' cheapest costs / crafted quantity),
                      recursively, through any number of crafted layers.

This is done with an iterative relaxation (like Bellman-Ford): start with buy
prices, then repeatedly let recipes lower the cost of their output until nothing
changes. That handles deep chains and cycles (e.g. lesser <-> greater essences)
without recursion blowing up.

Everything is loaded into memory once (~7k prices, ~2k recipes) and is fast;
results are cached per (house, snapshot, allowed professions).
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field

from django.core.cache import cache
from django.db.models import Max

from auctions.icons import icon_path_url
from auctions.models import Item, ItemPriceHourly, Recipe, RecipeReagent

MAX_RELAX_ROUNDS = 12  # caps damage from "arbitrage loops" in odd recipe data
INF = math.inf


@dataclass
class RecipeInfo:
    id: int
    name: str
    profession_id: int
    profession: str
    category: str
    crafted_item_id: int | None
    qty_avg: float
    reagents: list[tuple[int, int]]  # (item_id, quantity)


@dataclass
class PriceInfo:
    p10: int
    min: int
    quantity: int


@dataclass
class Best:
    unit_cost: float
    source: str                  # "ah" | "vendor" | "craft"
    recipe_id: int | None = None


@dataclass
class Engine:
    house_id: int
    ts: object
    ah_cut: float
    # None = all professions may craft intermediates
    allowed_professions: frozenset[int] | None
    recipes: dict[int, RecipeInfo] = field(default_factory=dict)
    by_output: dict[int, list[int]] = field(default_factory=dict)
    prices: dict[int, PriceInfo] = field(default_factory=dict)
    vendor_buy: dict[int, int] = field(default_factory=dict)
    vendor_sell: dict[int, int] = field(default_factory=dict)
    names: dict[int, str] = field(default_factory=dict)
    icons: dict[int, str] = field(default_factory=dict)
    best: dict[int, Best] = field(default_factory=dict)

    # ------------------------------------------------------------------ build

    @classmethod
    def for_house(cls, ah, allowed_professions: set[int] | None = None) -> "Engine":
        ts = ItemPriceHourly.objects.filter(
            auction_house=ah).aggregate(t=Max("ts"))["t"]
        allowed = frozenset(
            allowed_professions) if allowed_professions else None
        stamp = int(ts.timestamp()) if ts else 0
        profs = "-".join(map(str, sorted(allowed))) if allowed else "all"
        key = f"craft-engine-{ah.pk}-{stamp}-{profs}"
        engine = cache.get(key)
        if engine is None:
            engine = cls(
                house_id=ah.pk, ts=ts,
                ah_cut=0.15 if ah.faction == "neutral" else 0.05,
                allowed_professions=allowed,
            )
            engine._load(ah)
            engine._solve()
            cache.set(key, engine, timeout=2 * 3600)
        return engine

    def _load(self, ah):
        for r in Recipe.objects.select_related("profession"):
            self.recipes[r.id] = RecipeInfo(
                id=r.id, name=r.name, profession_id=r.profession_id, profession=r.profession.name,
                category=r.category, crafted_item_id=r.crafted_item_id,
                qty_avg=r.crafted_quantity_avg or 1, reagents=[],
            )
        for rid, item_id, qty in RecipeReagent.objects.values_list("recipe_id", "item_id", "quantity"):
            if rid in self.recipes:
                self.recipes[rid].reagents.append((item_id, qty))
        for r in self.recipes.values():
            if r.crafted_item_id and self._may_craft(r):
                self.by_output.setdefault(r.crafted_item_id, []).append(r.id)

        if self.ts:
            rows = ItemPriceHourly.objects.filter(auction_house=ah, ts=self.ts).values_list(
                "item_id", "p10_buyout", "min_buyout", "quantity"
            )
            self.prices = {i: PriceInfo(p10, mn, q) for i, p10, mn, q in rows}

        for i, name, icon, vb, vs in Item.objects.values_list(
            "id", "name", "icon_name", "vendor_buy_price", "vendor_sell_price"
        ):
            self.names[i] = name
            if icon:
                self.icons[i] = icon
            if vb:
                self.vendor_buy[i] = vb
            if vs:
                self.vendor_sell[i] = vs

    def _may_craft(self, r: RecipeInfo) -> bool:
        return self.allowed_professions is None or r.profession_id in self.allowed_professions

    def _solve(self):
        for item_id in set(self.prices) | set(self.vendor_buy):
            unit, src = self.buy_unit(item_id)
            self.best[item_id] = Best(unit, src)

        for _ in range(MAX_RELAX_ROUNDS):
            changed = False
            for out_id, recipe_ids in self.by_output.items():
                for rid in recipe_ids:
                    unit = self._craft_unit_from_table(
                        self.recipes[rid], out_id)
                    if unit < self.best.get(out_id, Best(INF, "none")).unit_cost - 1e-6:
                        self.best[out_id] = Best(unit, "craft", rid)
                        changed = True
            if not changed:
                break

    def _craft_unit_from_table(self, r: RecipeInfo, out_id: int) -> float:
        total = 0.0
        for item_id, qty in r.reagents:
            if item_id == out_id:  # recipe consuming its own output
                return INF
            b = self.best.get(item_id)
            if b is None:
                return INF
            total += b.unit_cost * qty
        return total / r.qty_avg if r.reagents else INF

    # --------------------------------------------------------------- queries

    def name(self, item_id: int | None) -> str:
        return self.names.get(item_id, "") or (f"Item {item_id}" if item_id else "")

    def ref(self, item_id: int) -> dict:
        return {"id": item_id, "name": self.name(item_id), "icon": icon_path_url(self.icons.get(item_id))}

    def buy_unit(self, item_id: int) -> tuple[float, str]:
        options = []
        if item_id in self.prices:
            options.append((self.prices[item_id].p10, "ah"))
        if item_id in self.vendor_buy:
            options.append((self.vendor_buy[item_id], "vendor"))
        return min(options) if options else (INF, "none")

    def sell_unit(self, item_id: int) -> tuple[float | None, str]:
        """What you get per unit after selling: AH p10 minus cut, or vendor, whichever is higher."""
        options = []
        if item_id in self.prices:
            options.append(
                (self.prices[item_id].p10 * (1 - self.ah_cut), "ah"))
        if item_id in self.vendor_sell:
            options.append((self.vendor_sell[item_id], "vendor"))
        return max(options) if options else (None, "none")

    def best_unit(self, item_id: int) -> float:
        b = self.best.get(item_id)
        return b.unit_cost if b else INF

    def recipe_summary(self, r: RecipeInfo) -> dict:
        """One row in the profession browser."""
        cost_buy = cost_best = 0.0
        missing = []
        for item_id, qty in r.reagents:
            bu, _ = self.buy_unit(item_id)
            be = self.best_unit(item_id)
            if be == INF:
                missing.append(item_id)
            cost_buy += bu * qty
            cost_best += be * qty

        out = r.crafted_item_id
        sell, sell_src = self.sell_unit(out) if out else (None, "none")
        revenue = sell * r.qty_avg if sell is not None else None
        price = self.prices.get(out) if out else None

        def money(x):
            return None if x is None or x == INF else round(x)

        return {
            "recipe_id": r.id,
            "name": r.name,
            "category": r.category,
            "crafted_item": self.ref(out) if out else None,
            "crafted_quantity": r.qty_avg,
            "cost_buy_all": money(cost_buy),       # every reagent bought
            # cheapest make-or-buy per reagent
            "cost_best": money(cost_best),
            "revenue": money(revenue),             # after AH cut (or vendor)
            "sell_via": sell_src,
            "profit_buy_all": money(revenue - cost_buy) if revenue is not None and cost_buy != INF else None,
            "profit_best": money(revenue - cost_best) if revenue is not None and cost_best != INF else None,
            "margin_best": (revenue - cost_best) / cost_best
            if revenue is not None and cost_best not in (0, INF) else None,
            "crafted_units_listed": price.quantity if price else 0,
            "missing_prices": [self.ref(i) for i in missing],
        }

    def tree(self, item_id: int, quantity: float, max_depth: int = 6, _path: frozenset = frozenset()) -> dict:
        """
        Drill-down for one item: buy price, and every recipe that makes it,
        with each reagent expanded the same way. Cycle-safe and depth-limited;
        where it stops, the reagent's global best cost is used.
        """
        bu, bsrc = self.buy_unit(item_id)
        node = {
            "item": self.ref(item_id),
            "quantity": quantity,
            "buy": {"unit": _m(bu), "total": _m(bu * quantity), "source": bsrc},
            "craft_options": [],
        }
        can_expand = max_depth > 0 and item_id not in _path
        if can_expand:
            for rid in self.by_output.get(item_id, []):
                node["craft_options"].append(
                    self.recipe_tree(
                        self.recipes[rid], quantity, max_depth - 1, _path | {item_id})
                )

        options = [(bu * quantity, "buy", None)]
        for opt in node["craft_options"]:
            options.append((opt["cost_best_total"] or INF,
                           "craft", opt["recipe_id"]))
        if not can_expand and self.best.get(item_id, Best(INF, "none")).source == "craft":
            b = self.best[item_id]
            options.append((b.unit_cost * quantity, "craft", b.recipe_id))
        total, choice, rid = min(options, key=lambda o: o[0])
        node["best"] = {"total": _m(total), "unit": _m(total / quantity) if quantity else None,
                        "choice": choice, "recipe_id": rid}
        node["expanded"] = can_expand
        return node

    def recipe_tree(self, r: RecipeInfo, output_quantity: float, max_depth: int = 6,
                    _path: frozenset = frozenset()) -> dict:
        crafts = output_quantity / r.qty_avg
        children = [self.tree(i, q * crafts, max_depth, _path)
                    for i, q in r.reagents]
        buy_all = sum(c["buy"]["total"] or INF for c in children)
        best = sum(c["best"]["total"] or INF for c in children)
        return {
            "recipe_id": r.id,
            "name": r.name,
            "profession": r.profession,
            "crafts_needed": crafts,
            "cost_buy_all_total": _m(buy_all),
            "cost_best_total": _m(best),
            "reagents": children,
        }


def _m(x):
    return None if x is None or x == INF else round(x)

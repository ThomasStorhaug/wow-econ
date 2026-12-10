"""
auctions/management/commands/sync_professions.py

Imports all professions and recipes from the static-forever API into the DB.
Safe to re-run (upserts). seed_forever calls it, or run it on its own after a patch:

    python manage.py sync_professions
    python manage.py sync_professions --region us --only Tailoring Alchemy

Odd recipes don't stop the import: whatever can be parsed is stored, the full
API response goes in Recipe.raw, and workarounds are written to Recipe.parse_notes.
"""
import httpx
from django.core.management.base import BaseCommand
from django.db import transaction

from auctions.management.commands.collect_ah import get_token, get_with_retry
from auctions.models import (Item, Profession, Recipe, RecipeReagent, api_base,
                             static_namespace)


class Command(BaseCommand):
    help = "Import WoW Forever professions and recipes"

    def add_arguments(self, parser):
        parser.add_argument("--region", default="eu", choices=["eu", "us"])
        parser.add_argument("--only", nargs="*",
                            help="Profession names to import (default: all)")

    def handle(self, *args, region, only, **opts):
        self.region = region
        self.errors: list[str] = []
        with httpx.Client(timeout=30) as client:
            self.client = client
            self.token = get_token(client)

            index = self.get("/data/wow/profession/index")
            for p in index.get("professions", []):
                if only and p["name"] not in only:
                    continue
                self.import_profession(p["id"], p["name"])

        self.stdout.write(self.style.SUCCESS("Done."))
        if self.errors:
            self.stdout.write(self.style.WARNING(
                f"{len(self.errors)} problems:"))
            for e in self.errors:
                self.stdout.write(f"  - {e}")

    # -- HTTP ---------------------------------------------------------------

    def get(self, path: str) -> dict:
        r = get_with_retry(
            self.client,
            api_base(self.region) + path,
            params={"namespace": static_namespace(
                self.region), "locale": "en_GB"},
            headers={"Authorization": f"Bearer {self.token}"},
        )
        r.raise_for_status()
        return r.json()

    # -- Import -------------------------------------------------------------

    def import_profession(self, prof_id: int, name: str):
        prof, _ = Profession.objects.update_or_create(
            id=prof_id, defaults={"name": name})
        detail = self.get(f"/data/wow/profession/{prof_id}")
        tiers = detail.get("skill_tiers", [])
        if not tiers:
            self.stdout.write(
                f"{name}: no skill tiers (e.g. gathering), skipping")
            return

        count = 0
        for tier in tiers:
            tier_data = self.get(
                f"/data/wow/profession/{prof_id}/skill-tier/{tier['id']}")
            for category in tier_data.get("categories", []):
                cat_name = category.get("name", "")
                for r in category.get("recipes", []):
                    try:
                        self.import_recipe(prof, tier["id"], cat_name, r["id"])
                        count += 1
                    except httpx.HTTPError as e:
                        self.errors.append(
                            f"{name} / {r.get('name', r['id'])}: {e!r} (re-run to retry)")
        self.stdout.write(f"{name}: {count} recipes")

    def import_recipe(self, prof: Profession, tier_id: int, category: str, recipe_id: int):
        raw = self.get(f"/data/wow/recipe/{recipe_id}")
        notes = []

        # Crafted item: normal, faction-specific, or none (enchants)
        crafted = raw.get("crafted_item") or raw.get(
            "alliance_crafted_item") or raw.get("horde_crafted_item")
        if crafted is None:
            notes.append("no crafted_item")
        elif "crafted_item" not in raw:
            notes.append("faction-specific crafted item")

        # Quantity: {"value": n} or {"minimum": a, "maximum": b} or missing
        q = raw.get("crafted_quantity") or {}
        if "value" in q:
            qmin = qmax = q["value"]
        elif "minimum" in q:
            qmin, qmax = q["minimum"], q.get("maximum", q["minimum"])
        else:
            qmin = qmax = 1
            if crafted:
                notes.append("no crafted_quantity, assumed 1")

        # Reagents: keep what parses, note the rest
        reagents = {}
        for rg in raw.get("reagents", []):
            try:
                item = rg["reagent"]
                reagents[item["id"]] = (item.get("name", ""), rg["quantity"])
            except (KeyError, TypeError) as e:
                notes.append(f"bad reagent {rg!r}: missing {e}")
        if not reagents:
            notes.append("no reagents")

        with transaction.atomic():
            # Recipe data includes names, which fills in items the Item API 404s on.
            names = dict((i, n) for i, (n, _) in reagents.items())
            if crafted:
                names[crafted["id"]] = crafted.get("name", "")
            for item_id, item_name in names.items():
                item, created = Item.objects.get_or_create(
                    id=item_id, defaults={"name": item_name})
                if not created and not item.name and item_name:
                    item.name = item_name
                    item.save(update_fields=["name"])

            recipe, _ = Recipe.objects.update_or_create(
                id=recipe_id,
                defaults={
                    "profession": prof,
                    "skill_tier_id": tier_id,
                    "category": category,
                    "name": raw.get("name", f"Recipe {recipe_id}"),
                    "crafted_item_id": crafted["id"] if crafted else None,
                    "crafted_quantity_min": qmin,
                    "crafted_quantity_max": qmax,
                    "raw": raw,
                    "parse_notes": "; ".join(notes),
                },
            )
            RecipeReagent.objects.filter(recipe=recipe).delete()
            RecipeReagent.objects.bulk_create(
                [RecipeReagent(recipe=recipe, item_id=i, quantity=qty)
                 for i, (_, qty) in reagents.items()]
            )

        if notes:
            self.errors.append(
                f"{prof.name} / {recipe.name}: {'; '.join(notes)}")

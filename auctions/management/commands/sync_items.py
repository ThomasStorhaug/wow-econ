"""
auctions/management/commands/sync_items.py

Fills Item metadata from /data/wow/item/{id} (static-forever) and sets
vendor_buy_price for known vendor-sold reagents.

    python manage.py sync_items                # vendor reagents + all items still 'pending'
    python manage.py sync_items --vendor-only  # just the vendor list (fast)
    python manage.py sync_items --limit 500    # cap the metadata pass
    python manage.py sync_items --icons-only   # icons for items that have metadata but no icon yet
    python manage.py sync_items --refresh      # re-fetch items synced before categories were stored
    python manage.py sync_items --refresh-all  # re-fetch every item (e.g. after a big patch)
    python manage.py sync_items --classes-only # just the AH category tree (item classes/subclasses)

Icons: for every item fetched successfully it also reads /data/wow/media/item/{id},
stores the icon URL/name and downloads the .jpg into ICON_DIR (see auctions/icons.py).

Why a curated list: the Item API has a purchase_price for almost every item,
including ones no vendor sells (e.g. Linen Cloth), so it can't tell us what a
vendor actually stocks. The list below says WHICH items are vendor-sold; the
API supplies the price. Each entry has the expected name, and the command warns
if the API returns a different name, so a wrong id is easy to spot.

Edit VENDOR_REAGENTS freely: add anything you see under missing_prices that you
know is sold by a vendor. Items the API 404s on can be priced by hand in the
admin (vendor_buy_price, in copper).
"""
import httpx
from django.core.management.base import BaseCommand
from django.db import DataError, transaction

from auctions import icons
from auctions.management.commands.collect_ah import get_token, get_with_retry
from auctions.models import (Item, ItemClass, ItemSubclass, api_base,
                             static_namespace)

VENDOR_REAGENTS = {
    # Thread
    2320: "Coarse Thread",
    2321: "Fine Thread",
    4291: "Silken Thread",
    8343: "Heavy Silken Thread",
    14341: "Rune Thread",
    # Vials
    3371: "Empty Vial",
    3372: "Leaded Vial",
    8925: "Crystal Vial",
    18256: "Imbued Vial",
    # Dyes, bleach, salt
    2324: "Bleach",
    2325: "Black Dye",
    2604: "Red Dye",
    2605: "Green Dye",
    4340: "Gray Dye",
    4341: "Yellow Dye",
    4342: "Purple Dye",
    6260: "Blue Dye",
    6261: "Orange Dye",
    10290: "Pink Dye",
    4289: "Salt",
    # Blacksmithing / engineering
    2880: "Weak Flux",
    3466: "Strong Flux",
    18567: "Elemental Flux",
    3857: "Coal",
    4399: "Wooden Stock",
    4400: "Heavy Stock",
    7191: "Fused Wiring",
    # Enchanting / inscription-ish
    6217: "Copper Rod",
    4470: "Simple Wood",
    10647: "Engineer's Ink",
    10648: "Blank Parchment",
    # Cooking
    159: "Refreshing Spring Water",
    1179: "Ice Cold Milk",
    2678: "Mild Spices",
    2692: "Hot Spices",
    3713: "Soothing Spices",
    2665: "Stormwind Seasoning Herbs",
    2894: "Rhapsody Malt",
    17194: "Holiday Spices",
}


class Command(BaseCommand):
    help = "Fill item metadata and vendor prices from the Item API"

    def add_arguments(self, parser):
        parser.add_argument("--region", default="eu", choices=["eu", "us"])
        parser.add_argument("--vendor-only", action="store_true")
        parser.add_argument("--limit", type=int, default=0,
                            help="Max pending items to fetch (0 = all)")
        parser.add_argument("--icons-only", action="store_true",
                            help="Only fetch missing icons")
        parser.add_argument("--no-icons", action="store_true",
                            help="Skip icon fetching")
        parser.add_argument("--refresh", action="store_true",
                            help="Re-fetch items that have metadata but no category yet")
        parser.add_argument("--refresh-all", action="store_true",
                            help="Re-fetch metadata for every item")
        parser.add_argument("--classes-only", action="store_true",
                            help="Only sync the item class tree")

    def handle(self, *args, region, vendor_only, limit, icons_only, no_icons,
               refresh, refresh_all, classes_only, **opts):
        self.region = region
        self.with_icons = not no_icons
        with httpx.Client(timeout=30) as client:
            self.client = client
            self.token = get_token(client)
            if icons_only:
                self.sync_icons(limit)
                return
            if classes_only:
                self.sync_item_classes()
                return
            if refresh_all:
                n = Item.objects.filter(metadata_status="ok").update(
                    metadata_status="pending")
                self.stdout.write(f"Marked {n} items for re-fetch")
            elif refresh:
                n = Item.objects.filter(metadata_status="ok", item_class_id__isnull=True).update(
                    metadata_status="pending"
                )
                self.stdout.write(
                    f"Marked {n} items without a category for re-fetch")
            if not vendor_only:
                self.sync_item_classes()
            self.sync_vendor_list()
            if not vendor_only:
                self.sync_pending(limit)
                if self.with_icons:
                    # items that got metadata in earlier runs
                    self.sync_icons(limit)
        self.stdout.write(self.style.WARNING(
            "Note: the crafting engine caches results per snapshot. Restart the server "
            "(or wait for the next collect_ah) to see new vendor prices."
        ))

    def fetch(self, item_id: int, path: str = "/data/wow/item/{id}") -> dict | None:
        r = get_with_retry(
            self.client,
            api_base(self.region) + path.format(id=item_id),
            params={"namespace": static_namespace(
                self.region), "locale": "en_GB"},
            headers={"Authorization": f"Bearer {self.token}"},
        )
        if r.status_code == 404:
            return None
        r.raise_for_status()
        return r.json()

    def apply_metadata(self, item: Item, data: dict | None):
        if data is None:
            item.metadata_status = "missing"
            return
        item.name = data.get("name") or item.name
        item.quality = (data.get("quality") or {}).get("type", "")
        cls = data.get("item_class") or {}
        sub = data.get("item_subclass") or {}
        inv = data.get("inventory_type") or {}
        item.item_class = cls.get("name", "")
        item.item_subclass = sub.get("name", "")
        # careful: 0 (Consumable) is a valid id
        item.item_class_id = cls.get("id")
        item.item_subclass_id = sub.get("id")
        item.inventory_type = inv.get("type", "")
        item.inventory_type_name = inv.get("name", "")
        item.item_level = data.get("level")
        item.required_level = data.get("required_level")
        if data.get("sell_price"):
            item.vendor_sell_price = data["sell_price"]
        item.metadata_status = "ok"
        if self.with_icons and not item.icon_name:  # don't re-fetch icons on --refresh
            self.fetch_icon(item)

    def sync_item_classes(self):
        """The AH category tree. ~20 requests. Skipped quietly if Forever doesn't have the endpoint."""
        try:
            index = self.fetch(0, "/data/wow/item-class/index")
        except httpx.HTTPError as e:
            self.stdout.write(self.style.WARNING(
                f"Item classes: {e!r}, skipped"))
            return
        if not index:
            self.stdout.write(self.style.WARNING(
                "Item classes: endpoint not available, the category tree will be built from item data only"
            ))
            return
        classes = index.get("item_classes", [])
        for c in classes:
            ic, _ = ItemClass.objects.update_or_create(
                id=c["id"], defaults={"name": c.get("name", "")})
            try:
                detail = self.fetch(c["id"], "/data/wow/item-class/{id}") or {}
            except httpx.HTTPError:
                continue
            for sc in detail.get("item_subclasses", []):
                try:
                    with transaction.atomic():  # a failed insert mustn't break the rest
                        ItemSubclass.objects.update_or_create(
                            item_class=ic, subclass_id=sc["id"], defaults={
                                "name": sc.get("name", "")}
                        )
                except (DataError, KeyError, TypeError) as e:
                    self.stdout.write(self.style.WARNING(
                        f"  skipped subclass {sc!r} of {ic.name}: {e}"
                    ))
        self.stdout.write(
            f"Item classes: {len(classes)} classes, {ItemSubclass.objects.count()} subclasses")

    def fetch_icon(self, item: Item) -> bool:
        """Read the item's media, store icon URL/name, download the file. Doesn't save the item.
        Network failures just return False; a later run (or --icons-only) picks the icon up."""
        try:
            media = self.fetch(item.id, "/data/wow/media/item/{id}")
        except httpx.HTTPError as e:
            self.stdout.write(self.style.WARNING(
                f"  icon for {item.id}: {e!r}, will retry next run"))
            return False
        if not media:
            return False
        url = next((a["value"] for a in media.get(
            "assets", []) if a.get("key") == "icon"), None)
        if not url:
            return False
        item.icon_url = url
        item.icon_name = icons.name_from_url(url)
        icons.download(item.icon_name, url, self.client)
        return True

    def sync_icons(self, limit: int):
        qs = Item.objects.filter(metadata_status="ok",
                                 icon_name="").order_by("id")
        if limit:
            qs = qs[:limit]
        items = list(qs)
        self.stdout.write(f"Icons for {len(items)} items...")
        got = 0
        for n, item in enumerate(items, 1):
            if self.fetch_icon(item):
                item.save(update_fields=["icon_url", "icon_name"])
                got += 1
            if n % 250 == 0:
                self.stdout.write(f"  {n}/{len(items)}")
        self.stdout.write(
            f"Done: {got} icons, {len(items) - got} without media")

    def sync_vendor_list(self):
        self.stdout.write(f"Vendor reagents ({len(VENDOR_REAGENTS)})...")
        for item_id, expected in VENDOR_REAGENTS.items():
            item, _ = Item.objects.get_or_create(
                id=item_id, defaults={"name": expected})
            try:
                data = self.fetch(item_id)
            except httpx.HTTPError as e:
                self.stdout.write(self.style.ERROR(
                    f"  {expected}: {e!r}, skipped (run again later)"))
                continue
            self.apply_metadata(item, data)

            if data is None:
                self.stdout.write(self.style.WARNING(
                    f"  {item_id} {expected}: 404 from API, set vendor_buy_price by hand in admin"
                ))
            else:
                if data.get("name") != expected:
                    self.stdout.write(self.style.ERROR(
                        f"  {item_id}: expected '{expected}', API says '{data.get('name')}', check the id"
                    ))
                    item.save()
                    continue
                price = data.get("purchase_price")
                per = data.get("purchase_quantity") or 1
                if price:
                    item.vendor_buy_price = round(price / per)
                    self.stdout.write(
                        f"  {expected}: {item.vendor_buy_price}c")
                else:
                    self.stdout.write(self.style.WARNING(
                        f"  {expected}: no purchase_price in API"))
            item.save()

    def sync_pending(self, limit: int):
        qs = Item.objects.filter(metadata_status="pending").order_by("id")
        if limit:
            qs = qs[:limit]
        items = list(qs)
        self.stdout.write(f"Item metadata for {len(items)} pending items...")
        missing = failed = 0
        for n, item in enumerate(items, 1):
            try:
                data = self.fetch(item.id)
            except httpx.HTTPError as e:
                # Still failing after retries: leave it 'pending' so the next run tries again
                failed += 1
                self.stdout.write(self.style.WARNING(
                    f"  {item.id}: {e!r}, will retry next run"))
                continue
            missing += data is None
            self.apply_metadata(item, data)
            try:
                with transaction.atomic():
                    item.save()
            except DataError as e:
                failed += 1
                self.stdout.write(self.style.WARNING(
                    f"  {item.id}: couldn't save ({e}), skipped"))
                continue
            if n % 250 == 0:
                self.stdout.write(
                    f"  {n}/{len(items)} ({missing} missing, {failed} failed)")
        ok = len(items) - missing - failed
        self.stdout.write(
            f"Done: {ok} ok, {missing} not in the API, {failed} failed")
        if failed:
            self.stdout.write(self.style.WARNING(
                "Run sync_items again to retry the failed items."))

"""
auctions/management/commands/seed_forever.py

Run once (safe to re-run):  python manage.py seed_forever
Creates the EU + US rulesets and the 15 auction houses per region,
then imports professions and recipes (sync_professions). Skip that with --skip-professions.

Mapping (Nov 2026, from a third-party Forever AH site that groups houses by ruleset):
  PvP (1):           110 Alliance, 113 Horde, 116 Blackwater
  Normal (2):        111 Alliance, 114 Horde, 117 Blackwater
  Roleplay (3):      119 Alliance, 120 Horde, 121 Blackwater
  Roleplay PvP (15): 123 Alliance, 124 Horde, 125 Blackwater
  Hardcore (?):      112 / 115 / 118, empty until Hardcore launches; ruleset id unknown.
The Blizzard API itself still doesn't expose this, so re-check if Blizzard changes the house list.
"""
from django.core.management import call_command
from django.core.management.base import BaseCommand

from auctions.models import AuctionHouse, Ruleset

REGIONS = ["eu", "us"]

RULESETS = {1: "PvP", 2: "Normal", 3: "Roleplay", 15: "Roleplay PvP"}

# house_id: (faction, ruleset id or None, active)
HOUSES = {
    110: ("alliance", 1, True),
    111: ("alliance", 2, True),
    112: ("alliance", None, False),  # empty, probably Hardcore
    113: ("horde", 1, True),
    114: ("horde", 2, True),
    115: ("horde", None, False),
    116: ("neutral", 1, True),
    117: ("neutral", 2, True),
    118: ("neutral", None, False),
    119: ("alliance", 3, True),
    120: ("horde", 3, True),
    121: ("neutral", 3, True),
    123: ("alliance", 15, True),
    124: ("horde", 15, True),
    125: ("neutral", 15, True),
}


class Command(BaseCommand):
    help = "Create WoW Forever rulesets and auction houses for EU and US"

    def add_arguments(self, parser):
        parser.add_argument("--skip-professions", action="store_true")

    def handle(self, *args, skip_professions=False, **opts):
        for region in REGIONS:
            rulesets = {}
            for rs_id, name in RULESETS.items():
                rulesets[rs_id], _ = Ruleset.objects.get_or_create(
                    region=region, blizzard_ruleset_id=rs_id, defaults={
                        "name": name}
                )

            for house_id, (faction, rs_id, active) in HOUSES.items():
                ah, created = AuctionHouse.objects.get_or_create(
                    region=region,
                    blizzard_ah_id=house_id,
                    defaults={
                        "faction": faction,
                        "ruleset": rulesets.get(rs_id),
                        "ruleset_verified": rs_id is not None,
                        "active": active,
                    },
                )
                self.stdout.write(
                    f"{'created' if created else 'exists '} {ah}")

        if not skip_professions:
            # Recipes are the same in both regions, so one import is enough.
            self.stdout.write(
                "Importing professions and recipes (takes a few minutes)...")
            call_command("sync_professions", region="eu")

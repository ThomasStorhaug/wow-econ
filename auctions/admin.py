from django.contrib import admin

from .models import AuctionHouse, Item, Recipe, Ruleset, Snapshot

for m in (AuctionHouse, Ruleset, Item, Recipe, Snapshot):
    admin.site.register(m)

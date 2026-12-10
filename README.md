# wow-econ server

A Django server that collects **WoW Forever** auction house data from the Blizzard API every hour, stores price history, finds deals and calculates crafting profits, and serves it all through a REST API.

Built to run on a Raspberry Pi 5; developed on macOS.

- **Collects** both feeds (regular auctions + commodities) for all auction houses in EU and US
- **Stores** one aggregated price row per item per house per hour (min, p10, median, quantity)
- **Finds deals**: listings well below an item's 14-day baseline
- **Crafting**: projected profit for every recipe, with a recursive make-or-buy breakdown of reagents
- **Serves** item icons from a local cache
- **Documents** itself with OpenAPI / Swagger at `/doc/`

---

## Requirements

- Python 3.12+
- PostgreSQL (SQLite works for quick local tests)
- A Blizzard API client: create one at <https://develop.battle.net/access/clients> (client credentials flow)

---

## Setup

### 1. Virtual environment and packages

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

If there's no `requirements.txt` yet:

```bash
pip install "django>=5.2" djangorestframework drf-spectacular "psycopg[binary]" httpx orjson numpy django-environ gunicorn
pip freeze > requirements.txt
```

| Package | Used for |
|---|---|
| django (≥ 5.2) | Framework (5.2+ needed for `CompositePrimaryKey`) |
| djangorestframework | REST API |
| drf-spectacular | OpenAPI schema + `/doc/` |
| psycopg[binary] | PostgreSQL driver |
| httpx | Blizzard API calls |
| orjson | Fast parsing of the large auction dumps |
| numpy | Weighted percentiles (p10, median) |
| django-environ | Settings from `.env` |
| gunicorn | Production server on the Pi |

### 2. Database

macOS (Homebrew):

```bash
brew install postgresql@17
brew services start postgresql@17
createdb wowecon
```

Raspberry Pi OS:

```bash
sudo apt install postgresql
sudo -u postgres createuser -P wowecon
sudo -u postgres createdb -O wowecon wowecon
```

### 3. `.env`

Create `.env` next to `manage.py` (never commit it):

```env
DEBUG=True
DATABASE_URL=postgres:///wowecon
# On the Pi: postgres://wowecon:PASSWORD@localhost/wowecon
BLIZZARD_CLIENT_ID=your-client-id
BLIZZARD_CLIENT_SECRET=your-client-secret
```

### 4. Settings (`config/settings.py`)

```python
import environ

env = environ.Env()
environ.Env.read_env(BASE_DIR / ".env")

DEBUG = env.bool("DEBUG", False)
DATABASES = {"default": env.db("DATABASE_URL")}

BLIZZARD_CLIENT_ID = env("BLIZZARD_CLIENT_ID")
BLIZZARD_CLIENT_SECRET = env("BLIZZARD_CLIENT_SECRET")

ICON_DIR = BASE_DIR / "icons"  # cached item icons

INSTALLED_APPS = [
    # ...django defaults...
    "rest_framework",
    "drf_spectacular",
    "auctions",
]

REST_FRAMEWORK = {"DEFAULT_SCHEMA_CLASS": "drf_spectacular.openapi.AutoSchema"}
SPECTACULAR_SETTINGS = {
    "TITLE": "wow-econ API",
    "DESCRIPTION": "WoW Forever auction and crafting data",
    "VERSION": "0.1.0",
}
```

`config/urls.py`:

```python
from django.contrib import admin
from django.urls import include, path

urlpatterns = [
    path("admin/", admin.site.urls),
    path("", include("auctions.urls")),
]
```

### 5. Create tables and seed

```bash
python manage.py makemigrations auctions
python manage.py migrate
python manage.py createsuperuser        # for /admin/
python manage.py seed_forever           # rulesets, auction houses, professions + recipes (a few minutes)
python manage.py sync_items             # item names, vendor prices, icons (~10–20 min the first time)
```

### 6. Collect data and run

```bash
python manage.py collect_ah             # one hourly snapshot of every active house
python manage.py find_deals             # needs ~48 hours of history before deals appear
python manage.py runserver
```

Open <http://127.0.0.1:8000/doc/> for the interactive API docs.

**Testing tip:** collecting both regions downloads a lot. To test with EU only:

```bash
python manage.py shell -c "from auctions.models import AuctionHouse; AuctionHouse.objects.filter(region='us').update(active=False)"
```

and use `python manage.py find_deals --min-hours 2` to see deals after a few snapshots.

---

## Project layout

```
auctions/
├── models.py              Ruleset, AuctionHouse, Item, Snapshot, ItemPriceHourly, ItemPriceDaily,
│                          CurrentListing, Deal, Profession, Recipe, RecipeReagent, CraftProfit
├── crafting.py            Make-or-buy pricing engine (recursive reagent costs, cached per snapshot)
├── icons.py               Icon cache + /icons/<name>.jpg view
├── serializers.py         Response shapes for the OpenAPI schema / TypeScript types
├── views.py               Crafting endpoints
├── market_views.py        Houses, items, market table, history, deals
├── urls.py
└── management/commands/
    ├── seed_forever.py    Rulesets + auction houses (+ runs sync_professions)
    ├── sync_professions.py Professions and recipes
    ├── sync_items.py      Item metadata, vendor prices, icons
    ├── collect_ah.py      Hourly auction + commodity collection
    └── find_deals.py      Deals vs. 14-day baseline
```

---

## Management commands

| Command | When | Options |
|---|---|---|
| `seed_forever` | Once (safe to re-run) | `--skip-professions` |
| `sync_professions` | After patches that add recipes | `--region eu\|us`, `--only Tailoring Alchemy` |
| `sync_items` | After seeding, then occasionally for new items | `--vendor-only`, `--icons-only`, `--no-icons`, `--limit N`, `--region` |
| `collect_ah` | Every hour | – |
| `find_deals` | After each `collect_ah` | `--min-discount 0.3`, `--min-hours 48`, `--min-baseline 1000`, `--min-profit 500`, `--days 14` |

All Blizzard calls retry timeouts, 429 and 5xx errors. Commands that loop over many items skip an item that keeps failing and leave it for the next run, so a command can simply be re-run.

---

## API

All prices are in **copper** (1g = 10 000c). `{house}` is the `AuctionHouse` database id. Get the ids from `/api/houses/`.

### Market

| Endpoint | Description |
|---|---|
| `GET /api/houses/` | Active auction houses + latest snapshot time (`?region=eu`) |
| `GET /api/items/?q=linen` | Search items by name or id |
| `GET /api/items/{item}/` | Item details + current price in every house |
| `GET /api/houses/{house}/market/` | Latest price table, paged. `q`, `quality`, `item_class`, `ids`, `sort`, `limit`, `offset`. Includes `change_24h` and `vs_7d`. |
| `GET /api/houses/{house}/items/{item}/history/` | Price history. `from`, `to` (dates), `resolution=hour\|day` |
| `GET /api/deals/` | Current deals. `house`, `region`, `faction`, `min_profit`, `min_discount`, `sort` |

### Crafting

| Endpoint | Description |
|---|---|
| `GET /api/houses/{house}/professions/` | Professions with recipes |
| `GET /api/houses/{house}/professions/{prof}/crafts/` | Every recipe with cost, revenue and profit. `sort`, `min_listed`, `crafting` |
| `GET /api/houses/{house}/recipes/{recipe}/tree/` | Make-or-buy tree for one recipe. `quantity`, `depth`, `crafting` |

`crafting=197,171` limits which professions may craft intermediate reagents (default: all).

### Other

| Endpoint | Description |
|---|---|
| `GET /icons/{name}.jpg` | Item icon (every item in the API has an `icon` path) |
| `GET /doc/` | Swagger UI |
| `GET /doc/redoc/` | ReDoc |
| `GET /api/schema/` | OpenAPI schema (YAML) |

### TypeScript types

```bash
npx openapi-typescript http://127.0.0.1:8000/api/schema/ -o src/api/schema.d.ts
```

Endpoints with a serializer in `serializers.py` get full response types; the rest are typed as generic objects until they get one.

---

## WoW Forever API notes

These are not officially documented (as of Dec 2026) and may change:

- No realms: one mega realm per **ruleset** per region. Rulesets: 1 PvP, 2 Normal, 3 Roleplay, 15 Roleplay PvP.
- Auctions: `/data/wow/ruleset/{ruleset}/auctions/{house}` and `.../{house}/commodities`, namespace `dynamic-forever-{region}`. The ruleset id in the URL doesn't filter anything at the moment.
- Items, recipes, media: namespace `static-forever-{region}`. Many Classic-era items return 404 from the item API.
- House ids (same in EU and US):

| Ruleset | Alliance | Horde | Blackwater |
|---|---|---|---|
| PvP (1) | 110 | 113 | 116 |
| Normal (2) | 111 | 114 | 117 |
| Roleplay (3) | 119 | 120 | 121 |
| Roleplay PvP (15) | 123 | 124 | 125 |
| Hardcore (not launched) | 112 | 115 | 118 |

- AH cut: 5% on faction houses, 15% on Blackwater.

---

## Deploying to the Raspberry Pi

1. Raspberry Pi OS Lite 64-bit, booting from an NVMe SSD (hourly writes wear out SD cards).
2. Install PostgreSQL, clone the project, create the venv, `pip install -r requirements.txt`, create `.env` with `DEBUG=False`.
3. Set `ALLOWED_HOSTS` in settings to the Pi's hostname / Tailscale name.
4. Run steps 5–6 of the setup.
5. Run gunicorn as a systemd service, e.g. `gunicorn config.wsgi --bind 0.0.0.0:8000 --workers 2`.
6. Schedule the hourly job with a systemd timer or cron:

```cron
5 * * * * cd /home/pi/wowecon && .venv/bin/python manage.py collect_ah && .venv/bin/python manage.py find_deals
```

7. Reach it from other devices over **Tailscale** instead of opening ports on the router.

---

## Known limitations / to do

- **No rollup yet**: `ItemPriceHourly` grows forever until a `rollup` command (hourly → daily after ~30 days) is written.
- **No authentication** on the API. Fine on localhost and Tailscale; add token auth before exposing it anywhere else.
- **Vendor prices** come from a hand-curated list in `sync_items.py` (`VENDOR_REAGENTS`). Add items there if they show up under `missing_prices`.
- Crafting profit uses p10 prices and ignores deposits and the chance an item doesn't sell; use `min_listed` to filter out dead markets.
- The crafting engine caches results per snapshot. Restart the server after changing vendor prices or recipes.
- `CurrentListing` rewrites every listing each hour (~1M rows per region). Consider storing only the cheapest listings per item if the Pi struggles.
- Add `icons/`, `.env` and `.venv/` to `.gitignore`.
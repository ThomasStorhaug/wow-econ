"""
auctions/icons.py — item icon cache.

Icons are saved as ICON_DIR/<name>.jpg and served at /icons/<name>.jpg.
The API returns that path (relative to the server) on every item as "icon";
the client prefixes it with the server's base URL.

- sync_items fills Item.icon_url / icon_name from the item media endpoint and
  downloads the files ahead of time.
- If a file is requested that isn't on disk yet, the view downloads it from
  Blizzard on the spot, saves it and serves it.
- Items without an icon (e.g. the ones the Forever API 404s on) get a
  question-mark placeholder.

ICON_DIR defaults to <BASE_DIR>/icons; override it in settings.
"""
import os
import re
import tempfile
from pathlib import Path

import httpx
from django.conf import settings
from django.http import FileResponse, Http404

from auctions.models import Item

PLACEHOLDER = "inv_misc_questionmark"
NAME_RE = re.compile(r"^[a-z0-9_\-]{1,100}$")
# icon names never change content
CACHE_HEADER = "public, max-age=31536000, immutable"


def icon_dir() -> Path:
    d = Path(getattr(settings, "ICON_DIR", Path(settings.BASE_DIR) / "icons"))
    d.mkdir(parents=True, exist_ok=True)
    return d


def icon_path_url(name: str | None) -> str:
    return f"/icons/{name or PLACEHOLDER}.jpg"


def name_from_url(url: str) -> str:
    """'https://render.../icons/56/inv_fabric_linen_01.jpg' -> 'inv_fabric_linen_01'"""
    return url.rsplit("/", 1)[-1].rsplit(".", 1)[0].lower()


def source_url(name: str) -> str | None:
    """Blizzard URL for an icon name: from the item that uses it, or built from any known icon URL."""
    url = Item.objects.filter(icon_name=name).exclude(
        icon_url="").values_list("icon_url", flat=True).first()
    if url:
        return url
    any_url = Item.objects.exclude(icon_url="").values_list(
        "icon_url", flat=True).first()
    return f"{any_url.rsplit('/', 1)[0]}/{name}.jpg" if any_url else None


def download(name: str, url: str, client: httpx.Client | None = None) -> Path | None:
    """Download one icon to disk (atomic write). Returns the path, or None on failure."""
    path = icon_dir() / f"{name}.jpg"
    if path.exists():
        return path
    try:
        r = (client or httpx).get(url, timeout=10, follow_redirects=True)
        r.raise_for_status()
    except httpx.HTTPError:
        return None
    fd, tmp = tempfile.mkstemp(dir=icon_dir(), suffix=".part")
    with os.fdopen(fd, "wb") as f:
        f.write(r.content)
    os.replace(tmp, path)
    return path


def _serve(path: Path) -> FileResponse:
    resp = FileResponse(open(path, "rb"), content_type="image/jpeg")
    resp["Cache-Control"] = CACHE_HEADER
    return resp


def icon_view(request, name: str):
    name = name.lower()
    if not NAME_RE.match(name):
        raise Http404
    path = icon_dir() / f"{name}.jpg"
    if path.exists():
        return _serve(path)

    url = source_url(name)
    if url and (path := download(name, url)):
        return _serve(path)

    # Fall back to the placeholder (also cached on disk once fetched)
    if name != PLACEHOLDER:
        ph = icon_dir() / f"{PLACEHOLDER}.jpg"
        if ph.exists() or ((u := source_url(PLACEHOLDER)) and download(PLACEHOLDER, u)):
            resp = FileResponse(open(ph, "rb"), content_type="image/jpeg")
            # retry the real icon later
            resp["Cache-Control"] = "public, max-age=3600"
            return resp
    raise Http404

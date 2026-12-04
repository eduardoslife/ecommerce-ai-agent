"""Photo upload: send local photos straight to the marketplace's image host.

Photos stay on the owner's computer until a listing is approved; only then
are they uploaded (Media API createImageFromFile) and the returned hosted
URLs are used in the listing. Nothing goes through the public repo.
"""

from __future__ import annotations

import mimetypes
from pathlib import Path

from . import auth
from .client import MarketplaceClient, MarketplaceError

MEDIA_HOSTS = {"sandbox": "https://apim.sandbox.ebay.com", "production": "https://apim.ebay.com"}
MEDIA_PATH = "/commerce/media/v1_beta/image"
ALLOWED = {".jpg", ".jpeg", ".png", ".gif", ".webp", ".heic", ".tif", ".tiff", ".bmp"}
MAX_BYTES = 12 * 1024 * 1024


def check_photo(path: str | Path) -> Path:
    p = Path(path).expanduser()
    if not p.is_file():
        raise ValueError(f"photo not found: {p}")
    if p.suffix.lower() not in ALLOWED:
        raise ValueError(f"unsupported photo type {p.suffix}; use JPG or PNG")
    if p.stat().st_size > MAX_BYTES:
        raise ValueError(f"photo too large (max 12 MB): {p.name}")
    return p


def upload_photo(c: MarketplaceClient, path: str | Path) -> str:
    """Upload one photo and return its hosted https URL."""
    p = check_photo(path)
    host = MEDIA_HOSTS[c.cfg.env]
    token = auth.access_token(c.cfg, c.http)
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
    mime = mimetypes.guess_type(p.name)[0] or "image/jpeg"
    with p.open("rb") as f:
        resp = c.http.request("POST", f"{host}{MEDIA_PATH}/create_image_from_file", headers=headers,
                              files={"image": (p.name, f, mime)}, timeout=120)
    c._log("POST", f"{MEDIA_PATH}/create_image_from_file", resp.status_code)
    body = resp.json() if resp.content else {}
    if resp.status_code >= 400:
        raise MarketplaceError(resp.status_code, "POST", MEDIA_PATH, body)
    if body.get("imageUrl"):
        return body["imageUrl"]
    location = resp.headers.get("Location") or resp.headers.get("location")
    if not location:
        raise MarketplaceError(resp.status_code, "POST", MEDIA_PATH, {"errors": [{"message": "no image URL returned"}]})
    got = c.http.request("GET", location, headers=headers, timeout=60)
    info = got.json() if got.content else {}
    if got.status_code >= 400 or not info.get("imageUrl"):
        raise MarketplaceError(got.status_code, "GET", MEDIA_PATH, info)
    return info["imageUrl"]


def upload_photos(c: MarketplaceClient, paths: list) -> list[str]:
    return [upload_photo(c, p) for p in paths]

"""
IIIF probe source (v0.1.0)
==========================
Reads a IIIF Presentation manifest (2.x or 3.0) or a IIIF Image API info.json
(2.x or 3.0) and reports what the holder actually serves: the master's pixel
dimensions, the largest image one request returns, whether the full resolution
can be had through tiles, and the rights, licence and attribution the
manifest states.

Why: a holder's page and its manifest can disagree with what the image server
delivers. On 9 Dec 2026 Ryukoku's 混一疆理歴代国都之図 (page 130090) carried an
18,724 × 17,449 master behind a 256-pixel per-request cap, served in full as
256-pixel tiles at scale factor 1; its 皇明輿地之図 (130060) capped single
requests at 1,500 pixels over a 3,459 × 7,369 master, also tiled at full
resolution. Neither fact is on the item page.

## What this source does and does not do

It reads JSON only: one manifest and at most MAX_IMAGES info.json documents
per call, serially, at least MIN_REQUEST_INTERVAL seconds apart. It downloads
no image, no tile and no thumbnail. Whether the holder's terms allow the
images to be reused is for the holder's own statement, which the manifest's
license, rights or requiredStatement usually points to; this source reports
that statement and never characterises an image as cleared.
"""
from __future__ import annotations

import asyncio
import json
import logging
import math
import time
from typing import Any, Optional
from urllib.parse import urlsplit

import httpx
from pydantic import BaseModel, ConfigDict, Field, field_validator
try:  # mcp SDK 1.x
    from mcp.server.fastmcp import FastMCP as _MCPServer
except ModuleNotFoundError:  # mcp SDK 2.x removed mcp.server.fastmcp
    from mcp.server.mcpserver import MCPServer as _MCPServer

from ... import mediation as M
from ... import receipt_ids as _rids

__version__ = "0.1.1"

logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)

SERVER_NAME = "iiif"
M.register_server(SERVER_NAME, __version__)
TIMEOUT = 45.0
USER_AGENT = f"bibliograph-mcp iiif/{__version__} (reads IIIF JSON only; no image download)"
MIN_REQUEST_INTERVAL = 1.0
MAX_BYTES = 8_000_000
MAX_IMAGES = 10
DEFAULT_IMAGES = 3
MAX_METADATA = 40

ATTRIBUTION = ("Read from the holder's own IIIF documents. The holder's license, rights "
               "and attribution statements govern any use of the images.")
COVERAGE_NOTE = (
    "A probe reads what one manifest and up to ten image services say about themselves; "
    "it fetches no image. Dimensions are those the holder's documents declare. A "
    "per-request cap (maxWidth, maxHeight, maxArea) limits one request, not the master: "
    "where tiles at scale factor 1 fit within the cap, the full resolution is "
    "reachable tile by tile. Reuse terms are the holder's, quoted as found."
)

PRES2 = "http://iiif.io/api/presentation/2"
PRES3 = "http://iiif.io/api/presentation/3"
IMG2 = "http://iiif.io/api/image/2"
IMG3 = "http://iiif.io/api/image/3"

# ==============================================================================
# Transport
# ==============================================================================

_lock = asyncio.Lock()
_last_request_at = 0.0


async def _get_json(url: str) -> tuple[Optional[Any], Optional[int], list[dict]]:
    """(parsed JSON or None, HTTP status or None, diagnostics)."""
    global _last_request_at
    diagnostics: list[dict] = []
    async with _lock:
        wait = MIN_REQUEST_INTERVAL - (time.monotonic() - _last_request_at)
        if wait > 0:
            await asyncio.sleep(wait)
        try:
            async with httpx.AsyncClient(timeout=TIMEOUT, follow_redirects=True,
                                         headers={"User-Agent": USER_AGENT,
                                                  "Accept": "application/ld+json, application/json"}) as client:
                async with client.stream("GET", url) as resp:
                    body = b""
                    async for chunk in resp.aiter_bytes():
                        body += chunk
                        if len(body) > MAX_BYTES:
                            diagnostics.append(M.diag(
                                "error", "TOO_LARGE", f"{url} exceeded {MAX_BYTES:,} bytes; not read.",
                                "Probe a single canvas's image service instead."))
                            return None, resp.status_code, diagnostics
                    status = resp.status_code
        except httpx.TimeoutException:
            diagnostics.append(M.diag("error", "READ_TIMEOUT", f"{url} did not answer within {TIMEOUT:.0f}s.",
                                      "A timeout says nothing about the image; try once more later."))
            return None, None, diagnostics
        except httpx.HTTPError as exc:
            diagnostics.append(M.diag("error", "TRANSPORT_ERROR", f"{url}: {type(exc).__name__}: {exc}",
                                      "Check that this machine can reach the host."))
            return None, None, diagnostics
        finally:
            _last_request_at = time.monotonic()
    if status != 200:
        diagnostics.append(M.diag("error", "HTTP_STATUS", f"{url} answered {status}.",
                                  "Report the status; it is not evidence the image is absent."))
        return None, status, diagnostics
    try:
        return json.loads(body.decode("utf-8-sig")), status, diagnostics
    except (ValueError, UnicodeDecodeError):
        diagnostics.append(M.diag("error", "NOT_IIIF", f"{url} answered 200 with a body that is not JSON.",
                                  "Pass the manifest or info.json URL, not the viewer page."))
        return None, status, diagnostics

# ==============================================================================
# Reading IIIF documents (pure functions; tested offline)
# ==============================================================================


def _d(x: Any) -> dict:
    return x if isinstance(x, dict) else {}


def _l(x: Any) -> list:
    return x if isinstance(x, list) else ([x] if x is not None else [])


def _int(x: Any) -> Optional[int]:
    return x if isinstance(x, int) and not isinstance(x, bool) and x > 0 else None


def _contexts(doc: dict) -> list[str]:
    return [c for c in _l(doc.get("@context")) if isinstance(c, str)]


def text(v: Any) -> Optional[str]:
    """A plain string from a 2.x value (string, list, {@value}) or a 3.0 language map."""
    if v is None:
        return None
    if isinstance(v, str):
        return v.strip() or None
    if isinstance(v, list):
        parts = [t for t in (text(x) for x in v) if t]
        return " / ".join(dict.fromkeys(parts)) or None
    if isinstance(v, dict):
        if "@value" in v:
            return text(v.get("@value"))
        parts: list[str] = []
        for lang in ("ja", "none", "en", *[k for k in v if k not in ("ja", "none", "en")]):
            for s in _l(v.get(lang)):
                if isinstance(s, str) and s.strip() and s.strip() not in parts:
                    parts.append(s.strip())
        return " / ".join(parts) or None
    return str(v)


def doc_kind(doc: Any) -> str:
    """'manifest2', 'manifest3', 'image2', 'image3', 'collection' or 'unknown'."""
    if not isinstance(doc, dict):
        return "unknown"
    ctx = " ".join(_contexts(doc))
    typ = str(doc.get("@type") or doc.get("type") or "")
    if "image/3" in ctx or typ == "ImageService3":
        return "image3"
    if "image/2" in ctx or doc.get("protocol") == "http://iiif.io/api/image":
        return "image2"
    if typ in ("sc:Collection", "Collection"):
        return "collection"
    if typ == "sc:Manifest" or ("presentation/2" in ctx and "sequences" in doc):
        return "manifest2"
    if typ == "Manifest" or "presentation/3" in ctx:
        return "manifest3"
    return "unknown"


def _service_of(svc: Any) -> tuple[Optional[str], Optional[str]]:
    """(image service base URL, 'image2'|'image3'|None) from a service block or list."""
    for s in _l(svc):
        if not isinstance(s, dict):
            continue
        sid = s.get("@id") or s.get("id")
        typ = str(s.get("@type") or s.get("type") or "")
        ctx = " ".join(_contexts(s))
        prof = " ".join(str(p) for p in _l(s.get("profile")) if isinstance(p, str))
        if typ == "ImageService3" or "image/3" in ctx:
            return (sid, "image3") if isinstance(sid, str) else (None, None)
        if typ in ("ImageService2", "iiif:ImageProfile") or "image/2" in ctx or "image/2" in prof:
            return (sid, "image2") if isinstance(sid, str) else (None, None)
    return None, None


def canvases(doc: dict, kind: str) -> list[dict]:
    """[{label, width, height, image_id, service_id, service_kind, format}] in order."""
    out: list[dict] = []
    if kind == "manifest2":
        seqs = _l(doc.get("sequences"))
        cvs = _l(_d(seqs[0]).get("canvases")) if seqs else []
        for cv in cvs:
            cv = _d(cv)
            img = _d(_l(cv.get("images"))[0]) if _l(cv.get("images")) else {}
            res = _d(img.get("resource"))
            if res.get("@type") == "oa:Choice":
                res = _d(res.get("default"))
            sid, sk = _service_of(res.get("service"))
            out.append({"label": text(cv.get("label")), "width": _int(cv.get("width")),
                        "height": _int(cv.get("height")), "image_id": res.get("@id"),
                        "image_width": _int(res.get("width")), "image_height": _int(res.get("height")),
                        "service_id": sid, "service_kind": sk, "format": res.get("format")})
    elif kind == "manifest3":
        for cv in _l(doc.get("items")):
            cv = _d(cv)
            body: dict = {}
            for page in _l(cv.get("items")):
                for anno in _l(_d(page).get("items")):
                    b = _d(anno).get("body")
                    b = _d(b[0]) if isinstance(b, list) and b else _d(b)
                    if b.get("type") == "Choice":
                        b = _d(_l(b.get("items"))[0]) if _l(b.get("items")) else {}
                    if b:
                        body = b
                        break
                if body:
                    break
            sid, sk = _service_of(body.get("service"))
            out.append({"label": text(cv.get("label")), "width": _int(cv.get("width")),
                        "height": _int(cv.get("height")), "image_id": body.get("id"),
                        "image_width": _int(body.get("width")), "image_height": _int(body.get("height")),
                        "service_id": sid, "service_kind": sk, "format": body.get("format")})
    return out


def manifest_summary(doc: dict, kind: str) -> dict:
    """Label, rights, attribution, metadata and layout of a manifest."""
    v3 = kind == "manifest3"
    meta = []
    for m in _l(doc.get("metadata"))[:MAX_METADATA]:
        m = _d(m)
        label, value = text(m.get("label")), text(m.get("value"))
        if label or value:
            meta.append({"label": label, "value": value})
    req = _d(doc.get("requiredStatement"))
    seqs = _l(doc.get("sequences"))
    return {
        "id": doc.get("id") if v3 else doc.get("@id"),
        "presentation_version": "3.0" if v3 else "2.x",
        "label": text(doc.get("label")),
        "summary": text(doc.get("summary") if v3 else doc.get("description")),
        "license": None if v3 else text(doc.get("license")),
        "rights": text(doc.get("rights")) if v3 else None,
        "attribution": text(doc.get("attribution")) if not v3 else None,
        "required_statement": ({"label": text(req.get("label")), "value": text(req.get("value"))}
                               if req else None),
        "provider": [text(_d(p).get("label")) for p in _l(doc.get("provider"))] if v3 else None,
        "homepage": [(_d(h).get("id")) for h in _l(doc.get("homepage"))] if v3 else
                    [x if isinstance(x, str) else _d(x).get("@id") for x in _l(doc.get("related"))],
        "viewing_direction": doc.get("viewingDirection") or (_d(seqs[0]).get("viewingDirection") if seqs else None),
        "metadata": meta,
        "metadata_truncated": len(_l(doc.get("metadata"))) > MAX_METADATA,
    }


def image_caps(info: dict) -> dict:
    """What an info.json declares: master size, per-request caps, tiles, level."""
    kind = doc_kind(info)
    w, h = _int(info.get("width")), _int(info.get("height"))
    max_w, max_h, max_a = _int(info.get("maxWidth")), _int(info.get("maxHeight")), _int(info.get("maxArea"))
    level = None
    prof = _l(info.get("profile"))
    for p in prof:
        if isinstance(p, str):
            for lv in ("level0", "level1", "level2"):
                if lv in p:
                    level = lv
        elif isinstance(p, dict):  # 2.x puts caps inside the profile description
            max_w = max_w or _int(p.get("maxWidth"))
            max_h = max_h or _int(p.get("maxHeight"))
            max_a = max_a or _int(p.get("maxArea"))
    tiles = [{"width": _int(_d(t).get("width")), "height": _int(_d(t).get("height")) or _int(_d(t).get("width")),
              "scale_factors": [s for s in _l(_d(t).get("scaleFactors")) if _int(s)]}
             for t in _l(info.get("tiles"))]
    sizes = [{"width": _int(_d(s).get("width")), "height": _int(_d(s).get("height"))} for s in _l(info.get("sizes"))]
    if max_w and not max_h:
        max_h = max_w  # Image API: maxHeight defaults to maxWidth when absent
    return {"image_api": "3" if kind == "image3" else "2" if kind == "image2" else None,
            "id": info.get("id") or info.get("@id"), "width": w, "height": h,
            "max_width": max_w, "max_height": max_h, "max_area": max_a,
            "tiles": tiles, "sizes": sizes, "level": level}


def delivery(caps: dict) -> dict:
    """Largest single request, and whether full resolution is reachable by tiles."""
    w, h = caps.get("width"), caps.get("height")
    if not (w and h):
        return {"single_request_max": None, "single_request_capped": None,
                "full_resolution_by_tiles": None, "tiles_at_full_resolution": None}
    scale = 1.0
    mw, mh, ma = caps.get("max_width"), caps.get("max_height"), caps.get("max_area")
    if mw:
        scale = min(scale, mw / w)
    if mh:
        scale = min(scale, mh / h)
    if ma:
        scale = min(scale, math.sqrt(ma / (w * h)))
    sw, sh = max(1, math.floor(w * scale)), max(1, math.floor(h * scale))
    by_tiles, count = False, None
    for t in caps.get("tiles") or []:
        tw, th = t.get("width"), t.get("height")
        if not (tw and th) or 1 not in (t.get("scale_factors") or []):
            continue
        fits = (not mw or tw <= mw) and (not mh or th <= mh) and (not ma or tw * th <= ma)
        if fits:
            by_tiles = True
            count = math.ceil(w / tw) * math.ceil(h / th)
            break
    return {"single_request_max": {"width": sw, "height": sh},
            "single_request_capped": scale < 1.0,
            "full_resolution_by_tiles": by_tiles,
            "tiles_at_full_resolution": count}


def info_url(service_id: str) -> str:
    return service_id.rstrip("/") + "/info.json"

# ==============================================================================
# Envelope
# ==============================================================================

try:
    mcp = _MCPServer("iiif", version=__version__)
except TypeError:  # mcp SDK 1.x
    mcp = _MCPServer("iiif")


class ProbeInput(BaseModel):
    """Probe a IIIF manifest or image service."""
    model_config = ConfigDict(extra="forbid")

    url: str = Field(..., min_length=10, description=(
        "A IIIF Presentation manifest URL (2.x or 3.0), or an Image API info.json URL "
        "or image-service base URL. From Japan Search, an item's iiif_manifest."))
    max_images: int = Field(DEFAULT_IMAGES, ge=0, le=MAX_IMAGES, description=(
        f"Image services to read, from the first canvas on (default {DEFAULT_IMAGES}, at "
        f"most {MAX_IMAGES}); 0 reads the manifest only."))
    first_canvas: int = Field(1, ge=1, description="1-based canvas to start probing from.")

    @field_validator("url")
    @classmethod
    def _http(cls, v: str) -> str:
        v = v.strip()
        if urlsplit(v).scheme not in ("http", "https"):
            raise ValueError("only http(s) URLs can be probed")
        return v


def _image_item(manifest_label: Optional[str], n: int, cv: dict, caps: Optional[dict],
                deliv: Optional[dict], info: Optional[str]) -> dict:
    label = f"{manifest_label or 'image'} [canvas {n}{': ' + cv['label'] if cv.get('label') else ''}]"
    extra = {"canvas_index": n, "canvas": cv, "info_json": info, "image_service": caps, "delivery": deliv}
    return M.make_item(title_ja=label, matched_in="identifier", record_type="iiif_image",
                       url_ja=info, fulltext_url=cv.get("image_id") if isinstance(cv.get("image_id"), str) else None,
                       extra=extra)


def _caps_diags(n: int, caps: dict, deliv: dict, cv: Optional[dict], diags: list[dict]) -> None:
    w, h = caps.get("width"), caps.get("height")
    if deliv.get("single_request_capped"):
        m = deliv["single_request_max"]
        tail = (f" The full {w:,} × {h:,} is reachable as {deliv['tiles_at_full_resolution']:,} tiles at "
                "scale factor 1." if deliv.get("full_resolution_by_tiles") else
                " No tile size at scale factor 1 fits the cap, so the full resolution is not served.")
        diags.append(M.diag(
            "info", "SINGLE_REQUEST_CAPPED",
            f"Canvas {n}: one request returns at most {m['width']:,} × {m['height']:,} of a "
            f"{w:,} × {h:,} master.{tail}",
            "Say which you mean when reporting resolution: the master, the single-request "
            "maximum or the tiled maximum."))
    if cv and cv.get("width") and w and (cv["width"], cv.get("height")) != (w, h):
        diags.append(M.diag(
            "info", "CANVAS_SIZE_DIFFERS",
            f"Canvas {n} is {cv['width']:,} × {cv.get('height') or 0:,} but its image service "
            f"declares {w:,} × {h:,}.", "The image service's figure is the pixel size."))


def probe_envelope(p: ProbeInput, doc: Any, fetched: list[tuple[int, dict, Optional[Any], Optional[str]]],
                   diagnostics: list[dict], kind: str) -> dict:
    """fetched: (canvas index, canvas, info.json or None, info URL) per image read."""
    items: list[dict] = []
    total = 0
    if doc is not None:
        if kind in ("image2", "image3"):
            caps = image_caps(doc)
            deliv = delivery(caps)
            items.append(_image_item(None, 1, {}, caps, deliv, p.url))
            _caps_diags(1, caps, deliv, None, diagnostics)
            total = 1
        elif kind in ("manifest2", "manifest3"):
            summ = manifest_summary(doc, kind)
            cvs = canvases(doc, kind)
            n_canvases = len(cvs)
            # result.total counts the records this probe can return: the manifest
            # itself plus one per canvas. Counting canvases alone (0.1.0) gave
            # total 1, returned 2 for a one-canvas manifest (9 Dec 2026).
            total = 1 + n_canvases
            summ["canvas_count"] = n_canvases
            summ["canvases_with_image_service"] = sum(1 for c in cvs if c.get("service_id"))
            items.append(M.make_item(
                title_ja=summ["label"], matched_in="identifier", record_type="iiif_manifest",
                url_ja=summ["id"] if isinstance(summ["id"], str) else p.url, extra=summ))
            for n, cv, info, iurl in fetched:
                caps = image_caps(info) if isinstance(info, dict) else None
                deliv = delivery(caps) if caps else None
                items.append(_image_item(summ["label"], n, cv, caps, deliv, iurl))
                if caps and deliv:
                    _caps_diags(n, caps, deliv, cv, diagnostics)
            unread = n_canvases - (p.first_canvas - 1) - len(fetched)
            if n_canvases and unread > 0 and p.max_images:
                diagnostics.append(M.diag(
                    "info", "IMAGES_NOT_PROBED",
                    f"{len(fetched)} of {n_canvases} canvases' image services were read; the rest were not.",
                    f"Probe further with first_canvas={p.first_canvas + len(fetched)}."))
            stated = summ["license"] or summ["rights"] or summ["required_statement"] or summ["attribution"]
            diagnostics.append(M.diag(
                "info" if stated else "warning", "RIGHTS_AS_STATED" if stated else "RIGHTS_NOT_STATED",
                ("The manifest's license, rights and attribution are reported as the holder states "
                 "them." if stated else "The manifest states no license, rights or attribution."),
                "Read the holder's own terms before reuse; a probe never establishes that an image is cleared."))
        elif kind == "collection":
            diagnostics.append(M.diag(
                "warning", "COLLECTION_NOT_PROBED", "The URL is a IIIF Collection, not a manifest.",
                "Probe one of the manifests it lists."))
        else:
            diagnostics.append(M.diag(
                "error", "NOT_IIIF", "The document is JSON but not a IIIF manifest or image service.",
                "Pass the manifest URL (often …/manifest.json) or an info.json URL."))
    env = M.build_envelope(
        server=SERVER_NAME, operation="probe_iiif", input_terms=p.url, normalized=p.url,
        params={"url": p.url, "max_images": p.max_images, "first_canvas": p.first_canvas},
        matching_mode="identifier_fetch", total=total, start=0, items=items,
        diagnostics=diagnostics, attribution=ATTRIBUTION, coverage_note=COVERAGE_NOTE)
    env["endpoint"] = p.url
    env["endpoint_provenance"] = "the holder's own IIIF document, read live"
    return env


def _local_id(it: dict) -> Optional[str]:
    ex = _rids.extra_of(it)
    if it.get("record_type") == "iiif_manifest":
        return _rids.prefixed("iiif-manifest:", ex.get("id"))
    return _rids.prefixed("iiif-image:", ex.get("info_json"))


def _emit(env: dict) -> str:
    return json.dumps(json.loads(M.emit(_rids.finish(env, _local_id))),
                      ensure_ascii=False, separators=(",", ":"))


@mcp.tool()
async def iiif_probe(params: ProbeInput) -> str:
    """Read a IIIF manifest (Presentation 2.x or 3.0) or an image service's
    info.json and report what the holder actually serves.

    For each probed canvas: the master's pixel size, the largest image a single
    request returns, whether full resolution is reachable as tiles and how many,
    and the image API level. For the manifest: label, metadata, license, rights,
    attribution or required statement, provider and reading direction, as the
    holder states them.

    Reads JSON only: no image or tile is downloaded. Use it on an iiif_manifest
    from jpsearch_search, or on any holder's manifest (Kyoto RMDA, Waseda, NDL,
    university archives) before deciding whether an image is good enough for a
    figure or a slide.
    """
    doc, _, diagnostics = await _get_json(params.url)
    kind = doc_kind(doc) if doc is not None else "unknown"
    if doc is None and not diagnostics:
        diagnostics.append(M.diag("error", "NOT_IIIF", "Nothing readable came back.", None))
    if doc is not None and kind == "unknown" and not params.url.rstrip("/").endswith("info.json"):
        # an image-service base URL: try its info.json once
        info, _, more = await _get_json(info_url(params.url))
        if info is not None and doc_kind(info) in ("image2", "image3"):
            doc, kind = info, doc_kind(info)
        diagnostics += [d for d in more if d["level"] != "error"]
    fetched: list[tuple[int, dict, Optional[Any], Optional[str]]] = []
    if kind in ("manifest2", "manifest3") and params.max_images:
        cvs = canvases(doc, kind)
        for n in range(params.first_canvas, min(len(cvs), params.first_canvas - 1 + params.max_images) + 1):
            cv = cvs[n - 1]
            if not cv.get("service_id"):
                fetched.append((n, cv, None, None))
                diagnostics.append(M.diag("info", "NO_IMAGE_SERVICE",
                                          f"Canvas {n} has no IIIF image service; only a static image.",
                                          "Its declared width and height are all there is."))
                continue
            iurl = info_url(cv["service_id"])
            info, _, more = await _get_json(iurl)
            diagnostics += more
            fetched.append((n, cv, info, iurl))
    return _emit(probe_envelope(params, doc, fetched, diagnostics, kind))


def main() -> None:  # pragma: no cover
    mcp.run()


if __name__ == "__main__":  # pragma: no cover
    main()

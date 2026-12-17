"""
warp-mcp — an MCP server for the NDL Web Archiving Project (WARP,
国立国会図書館インターネット資料収集保存事業).

WARP holds what the National Diet Library has captured of the Japanese web
since 2002, and since the 2010 amendment of the National Diet Library Law
it collects the sites of national and local government, public
corporations and national universities by statute, without asking. For
Japanese public-sector pages it is usually the archive that actually holds
the page, where the Internet Archive holds nothing or a thin sample.

WARP is a browser-first service: the NDL offers no API for bulk or programmatic
access, only ordinary browsing plus the Memento interface this server uses one
URL at a time, with requests serialised and spaced at least MIN_REQUEST_INTERVAL
seconds apart; heavy automated use may be blocked by the NDL. The intended path
through these tools is: to find archived sites by subject, use ndl_search_warp
(the NDL Search catalogue) to get a URL; with that URL, call warp_list_captures
or warp_nearest_capture to find a capture; then warp_read_capture to read it.
Archived content remains the copyright of its original publisher, not the NDL's
or this server's, and the viewer_url each tool returns is the citable form of a
capture, not a URL to redistribute the page's content under.

What this server uses, and why nothing else
-------------------------------------------
WARP supports the Memento protocol (RFC 7089) since July 2023. Its help
page (https://warp.ndl.go.jp/info/help, section 7) gives two entry points,
a TimeMap and a TimeGate, and says 「APIの利用に、必要な手続き等はありません」.
Its Q&A (https://warp.ndl.go.jp/info/qanda) says just as plainly that WARP
is meant to be browsed, that it has no bulk-download or data API, and that
heavy mechanical access will be blocked. This server therefore does three
things a reader in a browser does, one page at a time:

  * reads the TimeMap for one URL (the list of captures WARP holds);
  * picks the capture nearest a date from that TimeMap;
  * opens one capture and returns its text;
  * since 0.3.0, saves one archived file a capture links to, when asked for it by address.

It does not crawl, does not follow links, does not paginate through a site,
does not cache, and does not use WARP's full-text search, which has no API.

The undertakings, which are the specification
---------------------------------------------
  * Serial requests only, one at a time across all tools.
  * MIN_REQUEST_INTERVAL seconds between any two requests (3.0).
  * At most MAX_REDIRECT_HOPS archived redirects followed per read.
  * One TimeMap fetch per list or nearest-capture call; no pagination.
  * Nothing stored except the receipt line (only when MCP_RECEIPT_DIR is set)
    and, since 0.3.0, the one file a warp_fetch_file call names, with its
    provenance record, in BIBLIOGRAPH_DOWNLOAD_DIR. One file per call: no list of
    files is taken, no page's links are followed, and nothing over 100 MB is
    kept. Until 0.3.0 this server declined files altogether; saving them was
    added at the owner's instruction on 21 Nov 2026.

Two facts learned by probing on 18 Sep 2026 that shape the code
---------------------------------------------------------------
  1. /web/<timestamp>/<url> is a viewer page, not the capture. The capture
     is in an iframe whose src is /<collection>/<capture-timestamp>/<url>,
     and the capture timestamp there can differ from the one requested
     (a request for 20260801000537 opened 20260705001243). The capture
     timestamp reported is always the one from the iframe.
  2. Some captures are viewable only inside NDL buildings. WARP answers
     those with HTTP 403 and a page titled "Available only within the
     facilities of the National Diet Library, Japan." (seen on a 2010
     capture of www.mhlw.go.jp). That is reported as status
     "ndl_premises_only", never as an absence and never as an error.

Two more, learned on 16-21 Nov 2026
-----------------------------------
  3. WARP sheds load with HTTP 403 and a notice reading 「ただいまアクセスが集中して
     おり表示が出来ません」. The same addresses answered 200 four days later. It is
     reported as WARP_UNAVAILABLE, never as a refusal of the page.
  4. The iframe address serves a file's own bytes (a PDF arrived whole, with
     content-type application/pdf). /web/<ts>id_/<url> answers 500.

An empty TimeMap is also not evidence that WARP lacks the page: WARP keys
captures by exact URL, so http/https, a trailing slash or an explicit
index.html can each miss. The response says so and lists the variants to
try.
"""
from __future__ import annotations

import asyncio
import hashlib
import html as _html
import json
import logging
import re
import sys
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any, Optional
from urllib.parse import quote, urljoin, urlsplit

import httpx

try:  # mcp SDK 1.x
    from mcp.server.fastmcp import FastMCP as _MCPServer
except ModuleNotFoundError:  # mcp SDK 2.x removed mcp.server.fastmcp
    from mcp.server.mcpserver import MCPServer as _MCPServer

from ... import mediation as M
from ... import receipt_ids as _rids

__version__ = "0.3.1"

SERVER_NAME = "warp"
M.register_server(SERVER_NAME, __version__)
BASE = "https://warp.ndl.go.jp"
TIMEMAP_BASE = BASE + "/collections/timemap/"
VIEWER_BASE = BASE + "/web/"
USER_AGENT = (
    f"bibliograph-mcp warp/{__version__} (scholarly research, one page at a time; "
    "+https://github.com/ckgerteis/bibliograph-mcp)"
)

MIN_REQUEST_INTERVAL = 3.0
REQUEST_TIMEOUT = 40.0
MAX_REDIRECT_HOPS = 3
MAX_CAPTURES_RETURNED = 100
MAX_CHARS_RETURNED = 20000
MAX_LINKS_RETURNED = 60

PREMISES_ONLY_MARKER = "Available only within the facilities of the National Diet Library"
# The same page in Japanese, which is what WARP served on 21 Nov 2026 (title 「館内限定公開 |
# 国立国会図書館インターネット資料収集保存事業（WARP）」). With the English marker alone, every
# premises-only capture was being reported as CAPTURE_403.
PREMISES_ONLY_MARKERS = (PREMISES_ONLY_MARKER, "館内限定公開")
# WARP's own notice when it is shedding load, served with HTTP 403 (seen 16 Nov 2026 on the
# TimeMap and TimeGate, from a cloud host; the same addresses answered 200 on 20 Nov).
THROTTLE_MARKERS = ("アクセスが集中", "experiencing high traffic")
THROTTLE_MESSAGE = (
    "WARP answered HTTP 403 with its high-traffic notice (アクセスが集中). That is a throttle on "
    "the service, not a refusal of this address and not an absence. Wait several minutes "
    "before the next request, and do not retry in a loop."
)

ATTRIBUTION = (
    "Source: 国立国会図書館インターネット資料収集保存事業（WARP）, National Diet Library, "
    "https://warp.ndl.go.jp/. Archived pages remain the work of their original publishers; "
    "reuse is governed by WARP's terms of use (see https://warp.ndl.go.jp/)."
)

# stdout is the JSON-RPC channel. Nothing may log to it.
logging.basicConfig(stream=sys.stderr, level=logging.WARNING)
for _name in ("httpx", "httpcore"):
    logging.getLogger(_name).setLevel(logging.WARNING)
log = logging.getLogger("warp_mcp")

# Test seam: a transport to use instead of the network.
_TRANSPORT: Optional[httpx.AsyncBaseTransport] = None

_lock: Optional[asyncio.Lock] = None
_last_request_at = 0.0


# ------------------------------------------------------------------ http


class WarpUnavailable(Exception):
    """WARP did not answer, or answered in a way that means 'back off'."""


def is_premises_only(text: str) -> bool:
    return any(m in (text or "") for m in PREMISES_ONLY_MARKERS)


# CloudFront's own page when WARP's front end refuses a client outright. Measured 21 Nov 2026:
# the fetch source's request headers (its User-Agent and Accept header, which changed together
# in the test) got this page for a frame address, pinned to an IP or not, while this server's
# were served the file both ways. It is not the high-traffic notice.
REFUSED_MESSAGE = (
    "WARP's front end (CloudFront) refused this request outright: HTTP 403, \"Request blocked\". "
    "That is a refusal of this client, not a finding about the capture and not an absence. "
    "Do not retry in a loop; open the viewer URL in a browser."
)


def is_front_end_refusal(body: bytes) -> bool:
    head = (body or b"")[:4000].decode("utf-8", "ignore")
    return "Request blocked" in head and "could not be satisfied" in head


def is_throttle_notice(body: bytes) -> bool:
    head = (body or b"")[:4000].decode("utf-8", "ignore")
    return any(m in head for m in THROTTLE_MARKERS)


def _header_safe(url: str) -> str:
    """A URL as it can travel in a request header: percent-encoded ASCII. Archived Japanese
    addresses often carry a kanji file name, and httpx refuses a non-ASCII header value
    before the request is made (found by the stress run of 21 Nov 2026; until then such
    an address raised UnicodeEncodeError out of warp_read_capture)."""
    try:
        return str(httpx.URL(url)).encode("ascii").decode("ascii")
    except (httpx.InvalidURL, UnicodeError, ValueError, TypeError):
        return quote(url, safe=":/?&=%#@+,;~!$'()*[]")


def _get_lock() -> asyncio.Lock:
    global _lock
    if _lock is None:
        _lock = asyncio.Lock()
    return _lock


async def _get(url: str, headers: Optional[dict] = None) -> httpx.Response:
    """One request, serialised across the whole process and spaced by
    MIN_REQUEST_INTERVAL. Redirects are never followed automatically."""
    global _last_request_at
    async with _get_lock():
        wait = MIN_REQUEST_INTERVAL - (time.monotonic() - _last_request_at)
        if wait > 0:
            await asyncio.sleep(wait)
        try:
            async with httpx.AsyncClient(
                timeout=REQUEST_TIMEOUT,
                follow_redirects=False,
                headers={"User-Agent": USER_AGENT},
                transport=_TRANSPORT,
            ) as client:
                resp = await client.get(url, headers=headers or {})
        except httpx.TimeoutException as e:
            raise WarpUnavailable(
                f"WARP did not answer within {REQUEST_TIMEOUT:.0f} s. The NDL throttles "
                "without always sending 429, so treat this as throttling: wait several "
                "minutes before trying again, and do not retry in a loop."
            ) from e
        except httpx.HTTPError as e:
            raise WarpUnavailable(f"Network error reaching WARP: {type(e).__name__}") from e
        finally:
            _last_request_at = time.monotonic()
    if resp.status_code in (429, 503):
        raise WarpUnavailable(
            f"WARP answered HTTP {resp.status_code}: it is asking clients to slow down. "
            "Wait several minutes before the next request."
        )
    if resp.status_code == 403 and is_throttle_notice(resp.content):
        raise WarpUnavailable(THROTTLE_MESSAGE)
    if resp.status_code == 403 and is_front_end_refusal(resp.content):
        raise WarpUnavailable(REFUSED_MESSAGE)
    return resp


# ------------------------------------------------------------------ urls & dates


_NON_WEB_SCHEMES = {"javascript", "vbscript", "data", "file", "mailto", "tel", "sms", "about",
                    "blob", "ftp", "ws", "wss", "chrome", "view-source"}


def normalise_url(url: str) -> str:
    u = (url or "").strip()
    if not u:
        raise ValueError("url is empty")
    scheme = re.match(r"^([a-zA-Z][a-zA-Z0-9+.-]*):(?!//)", u)
    authority = u.split("/", 1)[0]
    name = scheme.group(1).lower() if scheme else None
    if name in _NON_WEB_SCHEMES or (name and "." not in name and "@" not in authority
                                    and name not in ("http", "https", "localhost")):
        # 7 Oct 2026: javascript:alert(1) became http://javascript:alert(1), went to WARP,
        # and its 403 was reported as WARP_UNAVAILABLE.
        raise ValueError(f"not an http(s) URL: {url!r}")
    if not re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*://", u):
        u = "http://" + u
    parts = urlsplit(u)
    try:
        port = parts.port
    except ValueError:
        raise ValueError(f"not a valid URL (bad port): {url!r}") from None
    if port == 0:
        raise ValueError(f"not a valid URL (port 0): {url!r}")
    if parts.scheme not in ("http", "https") or not parts.netloc:
        raise ValueError(f"not an http(s) URL: {url!r}")
    if parts.netloc.lower().endswith("warp.ndl.go.jp"):
        raise ValueError(
            "Pass the ORIGINAL page URL (e.g. https://www.mhlw.go.jp/), not a WARP URL. "
            "To open a capture you already have, pass its original URL and its 14-digit timestamp."
        )
    return u


def url_variants(url: str) -> list[str]:
    """Spellings WARP may hold a page under, other than the one given."""
    parts = urlsplit(url)
    other_scheme = "https" if parts.scheme == "http" else "http"
    path = parts.path or "/"
    out = []
    swap = f"{other_scheme}://{parts.netloc}{path}" + (f"?{parts.query}" if parts.query else "")
    out.append(swap)
    if path.endswith("/"):
        out.append(f"{parts.scheme}://{parts.netloc}{path}index.html")
    elif path.endswith(("/index.html", "/index.htm")):
        out.append(f"{parts.scheme}://{parts.netloc}{path.rsplit('/', 1)[0]}/")
    elif "." not in path.rsplit("/", 1)[-1]:
        out.append(f"{parts.scheme}://{parts.netloc}{path}/")
    if parts.netloc.startswith("www."):
        out.append(f"{parts.scheme}://{parts.netloc[4:]}{path}")
    else:
        out.append(f"{parts.scheme}://www.{parts.netloc}{path}")
    seen, res = {url}, []
    for v in out:
        if v not in seen:
            seen.add(v)
            res.append(v)
    return res


def parse_date_bound(s: Optional[str], *, end: bool = False) -> Optional[str]:
    """'2011', '2011-03', '2011-03-11', '20110311' -> 14-digit timestamp bound."""
    if s is None or str(s).strip() == "":
        return None
    digits = re.sub(r"[^0-9]", "", str(s))
    if len(digits) not in (4, 6, 8, 10, 12, 14):
        raise ValueError(f"date {s!r} must be YYYY, YYYY-MM, YYYY-MM-DD or a 14-digit timestamp")
    if end:
        pad = {4: "1231235959", 6: "31235959", 8: "235959", 10: "5959", 12: "59", 14: ""}
    else:
        pad = {4: "0101000000", 6: "01000000", 8: "000000", 10: "0000", 12: "00", 14: ""}
    ts = digits + pad[len(digits)]
    if end and len(digits) == 6:  # clamp day to month length
        y, m = int(ts[:4]), int(ts[4:6])
        import calendar
        ts = ts[:6] + f"{calendar.monthrange(y, m)[1]:02d}" + ts[8:]
    datetime.strptime(ts, "%Y%m%d%H%M%S")  # validates
    return ts


def ts_to_iso(ts: str) -> str:
    return datetime.strptime(ts, "%Y%m%d%H%M%S").replace(tzinfo=timezone.utc).isoformat().replace("+00:00", "Z")


def viewer_url(url: str, ts: str) -> str:
    return f"{VIEWER_BASE}{ts}/{url}"


# ------------------------------------------------------------------ timemap


_LINK_RE = re.compile(r'<([^>]*)>((?:\s*;\s*[A-Za-z_-]+\s*=\s*(?:"[^"]*"|[^;,<]*))*)')
_ATTR_RE = re.compile(r'([A-Za-z_-]+)\s*=\s*(?:"([^"]*)"|([^;,<]*))')
_TS_IN_URL = re.compile(r"/web/(\d{14})/")


def parse_timemap(text: str) -> dict:
    """Parse an application/link-format TimeMap into captures (sorted)."""
    captures, meta = [], {}
    for m in _LINK_RE.finditer(text or ""):
        target, attrs_s = m.group(1), m.group(2)
        attrs = {a.group(1).lower(): (a.group(2) if a.group(2) is not None else a.group(3).strip())
                 for a in _ATTR_RE.finditer(attrs_s)}
        rels = attrs.get("rel", "").split()
        if "memento" in rels:
            ts = None
            tm = _TS_IN_URL.search(target)
            if tm:
                ts = tm.group(1)
            elif attrs.get("datetime"):
                try:
                    ts = parsedate_to_datetime(attrs["datetime"]).strftime("%Y%m%d%H%M%S")
                except (TypeError, ValueError, IndexError, OverflowError):
                    meta["unparseable_mementos"] = meta.get("unparseable_mementos", 0) + 1
            if ts:
                captures.append({"timestamp": ts, "datetime_utc": ts_to_iso(ts), "viewer_url": target})
        elif "original" in rels:
            meta["original"] = target
        elif "self" in rels:
            meta["from"] = attrs.get("from")
            meta["until"] = attrs.get("until")
    captures.sort(key=lambda c: c["timestamp"])
    dedup, seen = [], set()
    for c in captures:
        if c["timestamp"] not in seen:
            seen.add(c["timestamp"])
            dedup.append(c)
    return {"captures": dedup, **meta}


async def _fetch_timemap(url: str) -> tuple[dict, int]:
    resp = await _get(TIMEMAP_BASE + url)
    if resp.status_code == 404:
        return {"captures": []}, 404
    if resp.status_code != 200:
        raise WarpUnavailable(f"WARP TimeMap answered HTTP {resp.status_code}")
    return parse_timemap(resp.text), 200


def _memento_diags(tm: dict) -> list[dict]:
    n = tm.get("unparseable_mementos") or 0
    if not n:
        return []
    return [M.diag("warning", "MEMENTO_DATE_UNPARSEABLE",
                   f"{n} TimeMap line(s) carried a date that could not be read and were left out.",
                   "The capture count excludes them; report the URL if this persists.")]


def _year_histogram(captures: list[dict]) -> dict:
    h: dict[str, int] = {}
    for c in captures:
        h[c["timestamp"][:4]] = h.get(c["timestamp"][:4], 0) + 1
    return h


# ------------------------------------------------------------------ html


_IFRAME_SRC = re.compile(r'<iframe[^>]*\bid="pywb-frame"[^>]*\bsrc="([^"]+)"', re.I)
_IFRAME_SRC_ANY = re.compile(r'<iframe[^>]*\bsrc="(/\d+/\d{14}[a-z_]*/[^"]+)"', re.I)
_INNER_PATH = re.compile(r"^/(\d+)/(\d{14})[a-z_]*/(.+)$")
_META_CHARSET = re.compile(rb'<meta[^>]+charset\s*=\s*["\']?\s*([A-Za-z0-9_.:-]+)', re.I)
_TITLE = re.compile(r"<title[^>]*>(.*?)</title>", re.S | re.I)
_HREF = re.compile(r'<a\b[^>]*\bhref\s*=\s*["\']([^"\']+)["\'][^>]*>(.*?)</a>', re.S | re.I)


def find_capture_frame(viewer_html: str) -> Optional[str]:
    m = _IFRAME_SRC.search(viewer_html) or _IFRAME_SRC_ANY.search(viewer_html)
    return _html.unescape(m.group(1)) if m else None


def split_inner_path(path: str) -> Optional[tuple[str, str, str]]:
    """'/20260723/20260705001243/https://x/' -> ('20260723','20260705001243','https://x/')"""
    m = _INNER_PATH.match(urlsplit(path).path + (("?" + urlsplit(path).query) if urlsplit(path).query else ""))
    return (m.group(1), m.group(2), m.group(3)) if m else None


def decode_body(content: bytes, header_ct: Optional[str]) -> tuple[str, str]:
    """Decode an archived page. Old Japanese sites are often Shift_JIS or
    EUC-JP and do not always say so in the header."""
    candidates = []
    if header_ct:
        m = re.search(r"charset\s*=\s*([A-Za-z0-9_.:-]+)", header_ct, re.I)
        if m and m.group(1).lower() not in ("iso-8859-1", "latin-1", "us-ascii"):
            candidates.append(m.group(1))
    mm = _META_CHARSET.search(content[:4096])
    if mm:
        candidates.append(mm.group(1).decode("ascii", "ignore"))
    candidates += ["utf-8", "cp932", "euc_jp", "iso2022_jp"]
    for enc in candidates:
        e = enc.lower().replace("shift_jis", "cp932").replace("shift-jis", "cp932").replace("x-sjis", "cp932")
        try:
            return content.decode(e), e
        except (LookupError, UnicodeDecodeError):
            continue
    return content.decode("utf-8", "replace"), "utf-8 (with replacement characters)"


def html_to_text(doc: str) -> str:
    s = re.sub(r"<!--.*?-->", " ", doc, flags=re.S)
    s = re.sub(r"<(script|style|noscript|template)\b.*?</\1\s*>", " ", s, flags=re.S | re.I)
    s = re.sub(r"<br\s*/?>", "\n", s, flags=re.I)
    s = re.sub(r"</?(p|div|li|tr|h[1-6]|table|ul|ol|dl|dt|dd|section|article|header|footer|nav|td|th)\b[^>]*>",
               "\n", s, flags=re.I)
    s = re.sub(r"<[^>]+>", " ", s)
    s = _html.unescape(s)
    s = s.replace("　", " ")
    s = re.sub(r"[ \t\r\f\v]+", " ", s)
    s = re.sub(r"\n\s*", "\n", s)
    s = re.sub(r"\n{2,}", "\n", s)
    return s.strip()


def extract_links(doc: str, page_url: str) -> list[dict]:
    """Links on an archived page, rewritten back to their ORIGINAL URLs."""
    out, seen = [], set()
    for m in _HREF.finditer(doc):
        href = _html.unescape(m.group(1).strip())
        if href.startswith(("#", "javascript:", "mailto:")):
            continue
        inner = split_inner_path(href) if href.startswith("/") else None
        if inner:
            target = inner[2]
        else:
            absu = urljoin(page_url, href)
            p = urlsplit(absu)
            if p.netloc.endswith("warp.ndl.go.jp"):
                inner = split_inner_path(p.path + (("?" + p.query) if p.query else ""))
                if not inner:
                    continue
                target = inner[2]
            else:
                target = absu
        if target in seen:
            continue
        seen.add(target)
        text = re.sub(r"\s+", " ", _html.unescape(re.sub(r"<[^>]+>", " ", m.group(2)))).strip()
        out.append({"text": text[:120], "original_url": target})
        if len(out) >= MAX_LINKS_RETURNED:
            break
    return out


# ------------------------------------------------------------------ envelope & receipts
#
# Diagnostic codes emitted here (documented in docs/sources/warp/README.md):
#   INVALID_INPUT, WARP_UNAVAILABLE, EMPTY_TIMEMAP, TRUNCATED_BY_LIMIT,
#   NO_CAPTURES_IN_RANGE, NDL_PREMISES_ONLY, CAPTURE_TIMESTAMP_DIFFERS_FROM_REQUEST,
#   REDIRECT_HOP_LIMIT, REDIRECT_TARGET_UNPARSEABLE, REDIRECT_TARGET_NOT_ARCHIVED,
#   NON_HTML, NO_CAPTURE_FRAME, ENCODING_UNCERTAIN, VIEWER_<http_status>,
#   ARCHIVED_REDIRECT_UNRESOLVED, CAPTURE_<http_status>, MEMENTO_DATE_UNPARSEABLE,
#   and from warp_fetch_file: SAVED, ALREADY_SAVED, NO_CAPTURE_AT_THIS_ADDRESS, FILE_TOO_LARGE,
#   FILE_INCOMPLETE, EMPTY_FILE, CONTENT_NOT_AS_NAMED, HTML_AS_REPLAYED, PDF_NOT_PROBED,
#   PROVENANCE_NOT_WRITTEN, PROBE_LIMITED, DOWNLOAD_DIR_NOT_SET, DOWNLOAD_DIR_UNUSABLE,
#   FILE_SUPPORT_UNAVAILABLE, plus the fetch source's text-layer codes for a PDF,
#   OK (mediation's default).

MATCHING_MODE = "exact_url"


def _url_field_kwargs(u: str, title: Optional[str] = None) -> dict:
    """Where to put the capture's URL: ids.url_ja by default, ids.url_en only
    when a page title is known and is not Japanese-scripted."""
    if title and M.detect_script(title) not in ("han", "kana", "han_kana", "hangul", "han_hangul", "mixed"):
        return {"url_en": u}
    return {"url_ja": u}


def _receipt_id(it: dict):
    """A capture is named by its viewer URL, which carries the timestamp; the
    original URL alone would not say which capture was read (see receipt_ids)."""
    ids, ex = it.get("ids") or {}, _rids.extra_of(it)
    if ex.get("viewer_url"):
        return ex["viewer_url"]
    orig = ids.get("url_ja") or ids.get("url_en")
    ts = ex.get("capture_timestamp") or ex.get("timestamp")
    return viewer_url(orig, ts) if orig and ts else orig


def _emit(op: str, input_terms: str, normalized: str, params: dict, items: list[dict],
         total: int, diagnostics: list[dict], suggestions: Optional[list[dict]] = None,
         extra_ids: Optional[list[str]] = None) -> dict:
    env = M.build_envelope(
        server=SERVER_NAME, operation=op, input_terms=input_terms, normalized=normalized,
        params={k: v for k, v in params.items() if v is not None}, matching_mode=MATCHING_MODE,
        total=total, start=1, items=items, diagnostics=diagnostics, attribution=ATTRIBUTION,
        suggestions=suggestions,
    )
    env = _rids.finish(env, _receipt_id)
    # A saved file is named in the receipt by its SHA-256 as well as by its capture: the hash
    # is what lets a file on disk be matched, years later, to the call that brought it in.
    if extra_ids:
        env["receipt"]["result_ids"].extend(x for x in extra_ids if x not in env["receipt"]["result_ids"])
    M.emit(env)  # deposits the receipt (when configured) and serialises; we keep the dict
    return env


def _invalid_input(op: str, url: str, params: dict, message: str) -> dict:
    return _emit(op, url, url, params, [], 0,
                [M.diag("error", "INVALID_INPUT", message, "Fix the argument and retry.")])


def _warp_unavailable(op: str, url: str, u: str, params: dict, message: str) -> dict:
    return _emit(op, url, u, params, [], 0,
                [M.diag("error", "WARP_UNAVAILABLE", message,
                        "WARP may be throttling without a 429; wait several minutes before retrying.")])


def _empty_timemap(op: str, url: str, u: str, params: dict, extra: Optional[list] = None) -> dict:
    variants = url_variants(u)
    diags = [M.diag(
        "info", "EMPTY_TIMEMAP",
        "WARP returned an empty TimeMap for this exact URL. That is not evidence that WARP lacks "
        "the page: captures are keyed by exact URL, so scheme, www., a trailing slash or an explicit "
        "index.html can each be held separately.",
        "Try a variant spelling from `suggestions`, or the site's top page. WARP's full-text search "
        "has no API and must be used in a browser.",
    )]
    suggestions = [{"url": v, "reason": "alternate spelling WARP may hold this capture under"} for v in variants]
    return _emit(op, url, u, params, [], 0, diags + list(extra or []), suggestions=suggestions)


# ------------------------------------------------------------------ tools (plain async functions, testable)


async def list_captures(url: str, from_date: Optional[str] = None, to_date: Optional[str] = None,
                        limit: int = 50, newest_first: bool = False) -> dict:
    op = "warp_list_captures"
    params = {"from_date": from_date, "to_date": to_date, "limit": limit, "newest_first": newest_first}
    try:
        u = normalise_url(url)
        lo, hi = parse_date_bound(from_date), parse_date_bound(to_date, end=True)
        limit = max(1, min(int(limit), MAX_CAPTURES_RETURNED))
    except (ValueError, TypeError) as e:
        return _invalid_input(op, url, params, str(e))
    q = {**params, "from": lo, "to": hi, "limit": limit}
    try:
        tm, _ = await _fetch_timemap(u)
    except WarpUnavailable as e:
        return _warp_unavailable(op, url, u, q, str(e))
    caps = tm["captures"]
    if not caps:
        return _empty_timemap(op, url, u, q, _memento_diags(tm))
    inrange = [c for c in caps if (lo is None or c["timestamp"] >= lo) and (hi is None or c["timestamp"] <= hi)]
    ordered = list(reversed(inrange)) if newest_first else inrange
    shown = ordered[:limit]
    diags = _memento_diags(tm)
    if len(inrange) > len(shown):
        diags.append(M.diag("info", "TRUNCATED_BY_LIMIT",
                            f"{len(inrange)} capture(s) in range; {len(shown)} returned (limit={limit}).",
                            "Raise `limit` (max 100), or narrow from_date/to_date, to see the rest."))
    if (lo or hi) and not inrange:
        diags.append(M.diag("info", "NO_CAPTURES_IN_RANGE",
                            f"WARP holds {len(caps)} capture(s) of this URL, none in the requested date range.",
                            "Widen or drop from_date/to_date."))
    year_hist = _year_histogram(caps)
    first_dt, last_dt = caps[0]["datetime_utc"], caps[-1]["datetime_utc"]
    items = [
        M.make_item(
            **_url_field_kwargs(u), year=int(c["timestamp"][:4]),
            matched_in="capture_list", record_type="web_capture",
            extra={
                "timestamp": c["timestamp"], "datetime_utc": c["datetime_utc"], "viewer_url": c["viewer_url"],
                "captures_by_year": year_hist, "first_capture": first_dt, "last_capture": last_dt,
            },
        )
        for c in shown
    ]
    return _emit(op, url, u, q, items, len(caps), diags)


async def nearest_capture(url: str, date: str) -> dict:
    op = "warp_nearest_capture"
    params = {"date": date}
    try:
        u = normalise_url(url)
        target = parse_date_bound(date)
    except (ValueError, TypeError) as e:
        return _invalid_input(op, url, params, str(e))
    q = {"date": target}
    try:
        tm, _ = await _fetch_timemap(u)
    except WarpUnavailable as e:
        return _warp_unavailable(op, url, u, q, str(e))
    caps = tm["captures"]
    if not caps:
        return _empty_timemap(op, url, u, q, _memento_diags(tm))
    tdt = datetime.strptime(target, "%Y%m%d%H%M%S")
    before = [c for c in caps if c["timestamp"] <= target]
    after = [c for c in caps if c["timestamp"] > target]
    b = before[-1] if before else None
    a = after[0] if after else None

    def gap(c):
        return abs((datetime.strptime(c["timestamp"], "%Y%m%d%H%M%S") - tdt).total_seconds())

    nearest = min([c for c in (b, a) if c], key=gap)
    item = M.make_item(
        **_url_field_kwargs(u), year=int(nearest["timestamp"][:4]),
        matched_in="nearest_capture", record_type="web_capture",
        extra={
            "timestamp": nearest["timestamp"], "datetime_utc": nearest["datetime_utc"],
            "viewer_url": nearest["viewer_url"], "days_from_requested": round(gap(nearest) / 86400, 1),
            "requested": ts_to_iso(target), "at_or_before": b, "after": a,
            "total_captures": len(caps), "captures_by_year": _year_histogram(caps),
            "first_capture": caps[0]["datetime_utc"], "last_capture": caps[-1]["datetime_utc"],
            "note": ("Chosen from WARP's TimeMap, not its TimeGate: the TimeGate redirects to the "
                     "requested timestamp rather than to a capture. When the before and after "
                     "captures straddle an event, say which one you read."),
        },
    )
    return _emit(op, url, u, q, [item], len(caps), _memento_diags(tm))


def _title_field_kwargs(title: Optional[str]) -> dict:
    if not title:
        return {}
    if M.detect_script(title) in ("han", "kana", "han_kana", "hangul", "han_hangul", "mixed"):
        return {"title_ja": title}
    return {"title_en": title}


async def read_capture(url: str, timestamp: str, max_chars: int = 6000, offset: int = 0,
                       include_links: bool = False) -> dict:
    op = "warp_read_capture"
    params = {"timestamp": timestamp, "max_chars": max_chars, "offset": offset, "include_links": include_links}
    try:
        u = normalise_url(url)
        ts = re.sub(r"[^0-9]", "", str(timestamp))
        if len(ts) != 14:
            raise ValueError("timestamp must be the 14-digit YYYYMMDDhhmmss of a capture "
                             "(from warp_list_captures or warp_nearest_capture)")
        datetime.strptime(ts, "%Y%m%d%H%M%S")
        max_chars = max(200, min(int(max_chars), MAX_CHARS_RETURNED))
        offset = max(0, int(offset))
    except (ValueError, TypeError) as e:
        return _invalid_input(op, url, params, str(e))
    q = {**params, "timestamp": ts}
    diags: list[dict] = []
    hops: list[dict] = []
    try:
        viewer = viewer_url(u, ts)
        vresp = await _get(viewer)
        if vresp.status_code != 200:
            code = "VIEWER_" + str(vresp.status_code)
            diags = [M.diag("error", code,
                            f"WARP's viewer page answered HTTP {vresp.status_code} for this URL/timestamp.",
                            "Check the URL and timestamp, or use warp_list_captures / warp_nearest_capture "
                            "to find a valid one.")]
            suggestions = None
            if vresp.status_code == 404:
                suggestions = [{"url": v, "reason": "alternate spelling WARP may hold this capture under"}
                               for v in url_variants(u)]
            return _emit(op, url, u, q, [], 0, diags, suggestions=suggestions)
        frame = find_capture_frame(vresp.text)
        if not frame:
            diags = [M.diag("error", "NO_CAPTURE_FRAME",
                            "WARP's viewer page carried no capture frame. WARP may have changed its page layout.",
                            "Open the viewer URL in a browser.")]
            return _emit(op, url, u, q, [], 0, diags)
        frame_url = urljoin(BASE, frame)
        resp = await _get(frame_url, headers={"Referer": _header_safe(viewer)})
        for _ in range(MAX_REDIRECT_HOPS + 1):
            if resp.status_code in (301, 302, 303, 307, 308) and resp.headers.get("location"):
                if len(hops) >= MAX_REDIRECT_HOPS:
                    diags.append(M.diag("warning", "REDIRECT_HOP_LIMIT",
                                        f"Stopped after {MAX_REDIRECT_HOPS} archived redirect(s).",
                                        "Open the viewer URL in a browser to follow further redirects."))
                    break
                loc = urljoin(frame_url, resp.headers["location"])
                # The redirect target is rarely captured at the same instant or in the same
                # collection, and WARP's inner frame path does not do closest-match (measured
                # 18 Sep 2026: /20260723/20260705001243/.../index.html -> 404). So every hop
                # goes back through the viewer, which resolves the nearest capture.
                lp = urlsplit(loc)
                if lp.netloc.endswith("warp.ndl.go.jp"):
                    inner = split_inner_path(lp.path + (("?" + lp.query) if lp.query else ""))
                    target, hop_ts = (inner[2], inner[1]) if inner else (None, ts)
                else:
                    target, hop_ts = loc, (split_inner_path(urlsplit(frame_url).path) or (None, ts))[1]
                hops.append({"archived_status": resp.status_code, "to_original_url": target})
                if not target:
                    diags.append(M.diag("warning", "REDIRECT_TARGET_UNPARSEABLE",
                                        "The archived redirect's target could not be parsed.", None))
                    break
                viewer = viewer_url(target, hop_ts)
                v2 = await _get(viewer)
                f2 = find_capture_frame(v2.text) if v2.status_code == 200 else None
                if not f2:
                    diags.append(M.diag("warning", "REDIRECT_TARGET_NOT_ARCHIVED",
                                        "The redirect target is not itself archived by WARP.", None))
                    break
                frame_url = urljoin(BASE, f2)
                resp = await _get(frame_url, headers={"Referer": _header_safe(viewer)})
            else:
                break
    except WarpUnavailable as e:
        diags = [M.diag("error", "WARP_UNAVAILABLE", str(e),
                        "WARP may be throttling without a 429; wait several minutes before retrying.")]
        items = []
        if hops:
            items = [M.make_item(**_url_field_kwargs(u), matched_in="capture_read", record_type="web_capture",
                                 extra={"status": "warp_unavailable", "redirects": hops})]
        return _emit(op, url, u, q, items, 0, diags)

    parts = split_inner_path(urlsplit(frame_url).path + (("?" + urlsplit(frame_url).query) if urlsplit(frame_url).query else ""))
    collection, cap_ts, cap_url = parts if parts else (None, None, u)
    base_extra = {
        "original_url": cap_url,
        "requested_timestamp": ts,
        "capture_timestamp": cap_ts,
        "capture_datetime_utc": ts_to_iso(cap_ts) if cap_ts else None,
        "collection": collection,
        "viewer_url": viewer_url(cap_url, cap_ts) if cap_ts else viewer,
        "redirects": hops,
    }
    cap_year = int(cap_ts[:4]) if cap_ts else None
    if cap_ts and cap_ts != ts:
        diags.append(M.diag("info", "CAPTURE_TIMESTAMP_DIFFERS_FROM_REQUEST",
                            f"WARP served capture {cap_ts}, not the requested {ts}.",
                            "This is normal: /web/<ts>/<url> is a viewer page whose iframe can point to a "
                            "nearby capture, not necessarily the one requested."))

    body_head = resp.text[:4000] if resp.content else ""
    if resp.status_code == 403 and is_premises_only(body_head):
        diags.append(M.diag(
            "info", "NDL_PREMISES_ONLY",
            "WARP holds this capture but makes it viewable only on NDL premises (Tokyo Main Library, "
            "Kansai-kan, International Library of Children's Literature). This is a finding about "
            "access, not an absence.",
            "A later capture of the same URL may be public: check warp_list_captures.",
        ))
        item = M.make_item(**_url_field_kwargs(cap_url), year=cap_year, matched_in="capture_read",
                           record_type="web_capture", extra={**base_extra, "status": "ndl_premises_only"})
        return _emit(op, url, u, q, [item], 1, diags)
    if resp.status_code in (301, 302, 303, 307, 308):
        item = M.make_item(**_url_field_kwargs(cap_url), year=cap_year, matched_in="capture_read",
                           record_type="web_capture",
                           extra={**base_extra, "status": "archived_redirect_unresolved",
                                  "archived_http_status": resp.status_code, "location": resp.headers.get("location")})
        return _emit(op, url, u, q, [item], 1, diags)
    if resp.status_code >= 400:
        diags.append(M.diag("warning", "CAPTURE_" + str(resp.status_code),
                            "WARP returned an error status for the capture itself.",
                            "Open the viewer URL in a browser."))
        item = M.make_item(**_url_field_kwargs(cap_url), year=cap_year, matched_in="capture_read",
                           record_type="web_capture",
                           extra={**base_extra, "status": "archived_error_status",
                                  "archived_http_status": resp.status_code})
        return _emit(op, url, u, q, [item], 1, diags)

    ctype = (resp.headers.get("content-type") or "").lower()
    if "html" not in ctype and "xml" not in ctype and not ctype.startswith("text/"):
        diags.append(M.diag("info", "NON_HTML",
                            "The capture is not a web page (e.g. a PDF); this tool returns text only.",
                            "Use warp_fetch_file with the same url and timestamp to save the file."))
        item = M.make_item(**_url_field_kwargs(cap_url), year=cap_year, matched_in="capture_read",
                           record_type="web_capture",
                           extra={**base_extra, "status": "non_html", "content_type": ctype,
                                  "bytes": len(resp.content)})
        return _emit(op, url, u, q, [item], 1, diags)

    text_doc, encoding = decode_body(resp.content, resp.headers.get("content-type"))
    tm = _TITLE.search(text_doc)
    title = re.sub(r"\s+", " ", _html.unescape(tm.group(1))).strip() if tm else None
    full = html_to_text(text_doc) if "html" in ctype or "<html" in text_doc[:2000].lower() else text_doc
    chunk = full[offset:offset + max_chars]
    extra = {
        **base_extra,
        "status": "ok",
        "archived_http_status": resp.status_code,
        "content_type": ctype,
        "decoded_as": encoding,
        "total_chars": len(full),
        "offset": offset,
        "returned_chars": len(chunk),
        "truncated": offset + len(chunk) < len(full),
        "text": chunk,
    }
    if include_links:
        extra["links"] = extract_links(text_doc, cap_url)
    if "replacement" in encoding:
        diags.append(M.diag("warning", "ENCODING_UNCERTAIN",
                            f"Decoded with replacement characters ({encoding}).",
                            "The archived page's declared encoding may be wrong; check the text for mojibake."))
    item = M.make_item(**_url_field_kwargs(cap_url, title), **_title_field_kwargs(title), year=cap_year,
                       matched_in="capture_read", record_type="web_capture", extra=extra)
    return _emit(op, url, u, q, [item], 1, diags)


# ------------------------------------------------------------------ files
#
# One archived file, saved. Added in 0.3.0 (21 Nov 2026). Until then this server opened
# pages and declined files; the module docstring's undertakings say what changed.
#
# The bytes come through this server's own client, under the same lock and spacing as
# every other request. The fetch source's client is refused by WARP's front end (HTTP 403
# "Request blocked", measured 21 Nov 2026 on a frame address this client was served; its
# User-Agent and Accept header differ from this client's, and which of them decides was not
# isolated), so its download path is not used; its file routines are.

MAX_FILE_BYTES = 100 * 1024 * 1024
FILE_DEADLINE = 300.0
ERROR_BODY_BYTES = 65536

_EXT_BY_TYPE = {
    "application/pdf": ".pdf",
    "text/html": ".html",
    "application/xhtml+xml": ".html",
    "text/plain": ".txt",
    "text/csv": ".csv",
    "application/vnd.ms-excel": ".xls",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": ".xlsx",
    "application/msword": ".doc",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": ".docx",
    "application/vnd.ms-powerpoint": ".ppt",
    "application/vnd.openxmlformats-officedocument.presentationml.presentation": ".pptx",
    "application/zip": ".zip",
    "application/xml": ".xml",
    "text/xml": ".xml",
    "application/json": ".json",
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/gif": ".gif",
    "image/tiff": ".tif",
}
_KNOWN_EXTS = set(_EXT_BY_TYPE.values()) | {".htm", ".jpeg", ".tiff"}
_SAME_EXT = {".htm": ".html", ".jpeg": ".jpg", ".tiff": ".tif"}
_URL_EXT = re.compile(r"\.([A-Za-z0-9]{1,5})$")
_HOST_SLUG = re.compile(r"[^A-Za-z0-9._-]+")
_NOT_FOUND_MARKERS = ("ページが見つかりません", "Page not found")


def _host_slug(original_url: str) -> str:
    """The host of an archived address, as it appears in a saved file's name."""
    try:
        host = urlsplit(original_url).hostname or "site"
    except ValueError:
        host = "site"
    return _HOST_SLUG.sub("_", host).strip("._-")[:60] or "site"


async def _get_file(url: str, headers: Optional[dict] = None) -> dict:
    """One streamed request, under the same lock and spacing as _get. Returns
    {status, headers, declared, too_large, body}. A 200 body is read up to
    MAX_FILE_BYTES; any other body only far enough to recognise WARP's own notices."""
    global _last_request_at

    async def run() -> dict:
        async with httpx.AsyncClient(
            timeout=REQUEST_TIMEOUT,
            follow_redirects=False,
            headers={"User-Agent": USER_AGENT},
            transport=_TRANSPORT,
        ) as client:
            async with client.stream("GET", url, headers=headers or {}) as resp:
                raw = resp.headers.get("content-length", "")
                declared = int(raw) if raw.isdigit() else None
                ok = resp.status_code == 200
                out = {"status": resp.status_code, "headers": resp.headers, "declared": declared,
                       "too_large": False, "body": b""}
                if ok and declared is not None and declared > MAX_FILE_BYTES:
                    out["too_large"] = True
                    return out
                limit = MAX_FILE_BYTES if ok else ERROR_BODY_BYTES
                buf = bytearray()
                async for chunk in resp.aiter_bytes():
                    buf.extend(chunk)
                    if len(buf) > limit:
                        if ok:
                            out["too_large"] = True
                            return out
                        del buf[limit:]
                        break
                out["body"] = bytes(buf)
                return out

    async with _get_lock():
        wait = MIN_REQUEST_INTERVAL - (time.monotonic() - _last_request_at)
        if wait > 0:
            await asyncio.sleep(wait)
        try:
            out = await asyncio.wait_for(run(), FILE_DEADLINE)
        except asyncio.TimeoutError as e:
            raise WarpUnavailable(
                f"The file did not finish arriving within {FILE_DEADLINE:.0f} s; nothing was saved. "
                "Wait several minutes before trying again, and do not retry in a loop."
            ) from e
        except httpx.TimeoutException as e:
            raise WarpUnavailable(
                f"WARP did not answer within {REQUEST_TIMEOUT:.0f} s. The NDL throttles "
                "without always sending 429, so treat this as throttling: wait several "
                "minutes before trying again, and do not retry in a loop."
            ) from e
        except httpx.HTTPError as e:
            raise WarpUnavailable(
                f"Network error reaching WARP: {type(e).__name__}; nothing was saved."
            ) from e
        finally:
            _last_request_at = time.monotonic()
    if out["status"] in (429, 503):
        raise WarpUnavailable(
            f"WARP answered HTTP {out['status']}: it is asking clients to slow down. "
            "Wait several minutes before the next request."
        )
    if out["status"] == 403 and is_throttle_notice(out["body"]):
        raise WarpUnavailable(THROTTLE_MESSAGE)
    if out["status"] == 403 and is_front_end_refusal(out["body"]):
        raise WarpUnavailable(REFUSED_MESSAGE)
    return out


def _file_helpers():
    """The fetch source's file routines (folder, atomic write, hashing, PDF probe).
    Imported late, so this module still loads where that source is absent."""
    from ..fetch import server as F
    return F


def choose_ext(cap_url: str, ctype: str, body: bytes) -> tuple[str, bool]:
    """(extension to save under, whether the address's own extension disagrees with it).
    The bytes decide before the header, and the header before the address."""
    um = _URL_EXT.search(urlsplit(cap_url).path)
    url_ext = "." + um.group(1).lower() if um else None
    if b"%PDF-" in body[:1024]:
        ext = ".pdf"
    else:
        ext = _EXT_BY_TYPE.get((ctype or "").split(";")[0].strip().lower())
        if ext is None:
            ext = url_ext or ".bin"
    disagree = (url_ext in _KNOWN_EXTS) and _SAME_EXT.get(url_ext, url_ext) != _SAME_EXT.get(ext, ext)
    return ext, bool(disagree)


def find_saved_file(F, d, sha: str, ext: str):
    """A file already in the folder with exactly this SHA-256 (the name carries only
    its first 12 hex digits, so the whole hash is checked)."""
    try:
        candidates = sorted(d.glob(f"warp-*-{sha[:12]}*{ext}"))
    except OSError:
        return None
    return next((c for c in candidates if F._sha_file(c) == sha), None)


def find_by_capture(F, d, frame_url: str):
    """(path, provenance) of a file already saved from exactly this capture address, or None.
    A capture at a timestamp does not change, so its bytes need not be asked for twice; the
    file on disk is believed only if it still has the hash its provenance records."""
    fs = urlsplit(frame_url)
    inner = split_inner_path(fs.path + (("?" + fs.query) if fs.query else ""))
    if not inner:
        return None
    # Only the records whose file name carries this capture's host and timestamp are read:
    # the folder may hold thousands, and the name is how a file from this capture was saved.
    # (The same bytes first saved from another capture are found after the fetch, by hash.)
    try:
        records = sorted(d.glob(f"warp-{_host_slug(inner[2])}-{inner[1]}-*.provenance.json"))
    except (OSError, ValueError):
        return None
    for pp in records:
        prov = F.read_provenance(pp, d)
        fetches = prov.get("fetches") if isinstance(prov.get("fetches"), list) else []
        if not any(isinstance(f, dict) and f.get("source_url") == frame_url for f in fetches):
            continue
        name, sha = prov.get("file"), prov.get("sha256")
        if not isinstance(name, str) or not isinstance(sha, str):
            continue
        p = d / name
        if p.parent == d and p.is_file() and F._sha_file(p) == sha:
            return p, prov
    return None


def _no_capture_diag() -> dict:
    return M.diag(
        "info", "NO_CAPTURE_AT_THIS_ADDRESS",
        "WARP served no capture for this exact address and timestamp. That is not evidence the "
        "file never existed: WARP keys captures by exact URL, and it does not collect files held "
        "in a database, streamed media, files behind robot exclusion, links generated by "
        "JavaScript, or files of roughly 500 MB or more.",
        "Check warp_list_captures for this address, and the page that linked to it with "
        "warp_read_capture(include_links=True).",
    )


async def fetch_file(url: str, timestamp: str) -> dict:
    op = "warp_fetch_file"
    params = {"timestamp": timestamp}
    try:
        u = normalise_url(url)
        ts = re.sub(r"[^0-9]", "", str(timestamp))
        if len(ts) != 14:
            raise ValueError("timestamp must be the 14-digit YYYYMMDDhhmmss of a capture "
                             "(from warp_list_captures or warp_nearest_capture)")
        datetime.strptime(ts, "%Y%m%d%H%M%S")
    except (ValueError, TypeError) as e:
        return _invalid_input(op, url, params, str(e))
    q = {"timestamp": ts}

    # Nothing is asked of WARP until there is somewhere to put the answer.
    try:
        F = _file_helpers()
    except Exception as e:  # the fetch source, or something it imports, is absent
        return _emit(op, url, u, q, [], 0, [M.diag(
            "error", "FILE_SUPPORT_UNAVAILABLE",
            f"This build cannot save files ({type(e).__name__}); nothing was requested from WARP.",
            "Open the viewer URL in a browser.")])
    d = F.download_dir()
    if d is None:
        return _emit(op, url, u, q, [], 0, [M.diag(
            "error", "DOWNLOAD_DIR_NOT_SET",
            f"No download folder is configured ({F.DOWNLOAD_ENV}), so nothing was requested or saved.",
            f"Set {F.DOWNLOAD_ENV} to the folder fetched files should go to.")])
    try:
        d.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        return _emit(op, url, u, q, [], 0, [M.diag(
            "error", "DOWNLOAD_DIR_UNUSABLE",
            f"The download folder could not be created or opened ({type(exc).__name__}); "
            "nothing was requested from WARP.",
            f"Check that the folder named in {F.DOWNLOAD_ENV} exists and can be written to.")])

    diags: list[dict] = []
    hops: list[dict] = []
    try:
        viewer = viewer_url(u, ts)
        vresp = await _get(viewer)
        if vresp.status_code != 200:
            diags = [M.diag("error", "VIEWER_" + str(vresp.status_code),
                            f"WARP's viewer page answered HTTP {vresp.status_code} for this URL/timestamp.",
                            "Check the URL and timestamp, or use warp_list_captures / warp_nearest_capture "
                            "to find a valid one.")]
            suggestions = None
            if vresp.status_code == 404 or any(m in vresp.text[:20000] for m in _NOT_FOUND_MARKERS):
                diags.append(_no_capture_diag())
                suggestions = [{"url": v, "reason": "alternate spelling WARP may hold this capture under"}
                               for v in url_variants(u)]
            return _emit(op, url, u, q, [], 0, diags, suggestions=suggestions)
        frame = find_capture_frame(vresp.text)
        if not frame:
            diags = [M.diag("error", "NO_CAPTURE_FRAME",
                            "WARP's viewer page carried no capture frame. WARP may have changed its page layout.",
                            "Open the viewer URL in a browser.")]
            return _emit(op, url, u, q, [], 0, diags)
        frame_url = urljoin(BASE, frame)
        held = await asyncio.to_thread(find_by_capture, F, d, frame_url)
        if held:
            hp, hprov = held
            inner = split_inner_path(urlsplit(frame_url).path + (("?" + urlsplit(frame_url).query)
                                                              if urlsplit(frame_url).query else ""))
            hcoll, hts, hurl = inner if inner else (None, None, u)
            item = M.make_item(
                **_url_field_kwargs(hurl), fulltext_url=frame_url, year=int(hts[:4]) if hts else None,
                matched_in="capture_file", record_type="web_capture",
                extra={"original_url": hurl, "requested_timestamp": ts, "capture_timestamp": hts,
                       "capture_datetime_utc": ts_to_iso(hts) if hts else None, "collection": hcoll,
                       "viewer_url": viewer_url(hurl, hts) if hts else viewer, "redirects": [],
                       "status": "already_saved", "saved": True, "already_saved": True, "refetched": False,
                       "saved_path": str(hp), "file": hp.name, "sha256": hprov["sha256"],
                       "bytes": hp.stat().st_size, "provenance_file": f"{hp.stem}.provenance.json"})
            return _emit(op, url, u, q, [item], 1, [M.diag(
                "info", "ALREADY_SAVED",
                f"This capture was saved before as {hp.name}. The file on disk still has the hash its "
                "provenance records, so WARP was not asked for it again.", None)],
                extra_ids=[f"sha256:{hprov['sha256']}"])
        got = await _get_file(frame_url, headers={"Referer": _header_safe(viewer)})
        for _ in range(MAX_REDIRECT_HOPS + 1):
            if got["status"] in (301, 302, 303, 307, 308) and got["headers"].get("location"):
                if len(hops) >= MAX_REDIRECT_HOPS:
                    diags.append(M.diag("warning", "REDIRECT_HOP_LIMIT",
                                        f"Stopped after {MAX_REDIRECT_HOPS} archived redirect(s).",
                                        "Open the viewer URL in a browser to follow further redirects."))
                    break
                loc = urljoin(frame_url, got["headers"]["location"])
                lp = urlsplit(loc)
                if lp.netloc.endswith("warp.ndl.go.jp"):
                    inner = split_inner_path(lp.path + (("?" + lp.query) if lp.query else ""))
                    target, hop_ts = (inner[2], inner[1]) if inner else (None, ts)
                else:
                    target, hop_ts = loc, (split_inner_path(urlsplit(frame_url).path) or (None, ts))[1]
                hops.append({"archived_status": got["status"], "to_original_url": target})
                if not target:
                    diags.append(M.diag("warning", "REDIRECT_TARGET_UNPARSEABLE",
                                        "The archived redirect's target could not be parsed.", None))
                    break
                # As in read_capture: every hop goes back through the viewer, which
                # resolves the nearest capture; the inner frame path does not.
                viewer = viewer_url(target, hop_ts)
                v2 = await _get(viewer)
                f2 = find_capture_frame(v2.text) if v2.status_code == 200 else None
                if not f2:
                    diags.append(M.diag("warning", "REDIRECT_TARGET_NOT_ARCHIVED",
                                        "The redirect target is not itself archived by WARP.", None))
                    break
                frame_url = urljoin(BASE, f2)
                got = await _get_file(frame_url, headers={"Referer": _header_safe(viewer)})
            else:
                break
    except WarpUnavailable as e:
        diags = [M.diag("error", "WARP_UNAVAILABLE", str(e),
                        "WARP may be throttling without a 429; wait several minutes before retrying.")]
        items = []
        if hops:
            items = [M.make_item(**_url_field_kwargs(u), matched_in="capture_file", record_type="web_capture",
                                 extra={"status": "warp_unavailable", "redirects": hops})]
        return _emit(op, url, u, q, items, 0, diags)

    fsplit = urlsplit(frame_url)
    parts = split_inner_path(fsplit.path + (("?" + fsplit.query) if fsplit.query else ""))
    collection, cap_ts, cap_url = parts if parts else (None, None, u)
    base_extra = {
        "original_url": cap_url,
        "requested_timestamp": ts,
        "capture_timestamp": cap_ts,
        "capture_datetime_utc": ts_to_iso(cap_ts) if cap_ts else None,
        "collection": collection,
        "viewer_url": viewer_url(cap_url, cap_ts) if cap_ts else viewer,
        "redirects": hops,
    }
    cap_year = int(cap_ts[:4]) if cap_ts else None
    if cap_ts and cap_ts != ts:
        diags.append(M.diag("info", "CAPTURE_TIMESTAMP_DIFFERS_FROM_REQUEST",
                            f"WARP served capture {cap_ts}, not the requested {ts}.",
                            "This is normal: /web/<ts>/<url> is a viewer page whose iframe can point to a "
                            "nearby capture, not necessarily the one requested."))

    def unsaved(status: str, **more) -> dict:
        item = M.make_item(**_url_field_kwargs(cap_url), year=cap_year, matched_in="capture_file",
                           record_type="web_capture", extra={**base_extra, "status": status, "saved": False, **more})
        return _emit(op, url, u, q, [item], 1, diags)

    status, body = got["status"], got["body"]
    ctype = (got["headers"].get("content-type") or "").lower()
    head = body[:4000].decode("utf-8", "ignore")
    if status == 403 and is_premises_only(head):
        diags.append(M.diag(
            "info", "NDL_PREMISES_ONLY",
            "WARP holds this capture but makes it viewable only on NDL premises (Tokyo Main Library, "
            "Kansai-kan, International Library of Children's Literature). This is a finding about "
            "access, not an absence. Nothing was saved.",
            "A later capture of the same URL may be public: check warp_list_captures.",
        ))
        return unsaved("ndl_premises_only")
    if status in (301, 302, 303, 307, 308):
        return unsaved("archived_redirect_unresolved", archived_http_status=status,
                       location=got["headers"].get("location"))
    if status != 200:
        # Only a whole, ordinary answer is a file: a 206 is part of one and a 204 is none.
        diags.append(M.diag("warning", "CAPTURE_" + str(status),
                            "WARP did not answer the capture itself with HTTP 200. Nothing was saved.",
                            "Open the viewer URL in a browser."))
        if status == 404 or any(m in head for m in _NOT_FOUND_MARKERS):
            diags.append(_no_capture_diag())
        return unsaved("archived_error_status", archived_http_status=status)
    if got["too_large"]:
        diags.append(M.diag(
            "warning", "FILE_TOO_LARGE",
            ("The file declares " + format(got["declared"], ",") + " bytes" if got["declared"]
             else "The file passed the limit while arriving")
            + f"; the limit is {MAX_FILE_BYTES:,}. Nothing was saved.",
            "Open the viewer URL in a browser."))
        return unsaved("too_large", archived_http_status=status, declared_bytes=got["declared"], content_type=ctype)
    if (got["declared"] is not None and not got["headers"].get("content-encoding")
            and len(body) != got["declared"]):
        diags.append(M.diag(
            "error", "FILE_INCOMPLETE",
            f"WARP declared {got['declared']:,} bytes and {len(body):,} arrived. Nothing was saved.",
            "Wait a few minutes and try once more."))
        return unsaved("incomplete", archived_http_status=status, declared_bytes=got["declared"],
                       received_bytes=len(body), content_type=ctype)
    if not body:
        diags.append(M.diag("warning", "EMPTY_FILE", "The capture is zero bytes long. Nothing was saved.",
                            "Check another capture of the same address with warp_list_captures."))
        return unsaved("empty", archived_http_status=status, content_type=ctype)

    ext, disagree = choose_ext(cap_url, ctype, body)
    sha = hashlib.sha256(body).hexdigest()
    existing = await asyncio.to_thread(find_saved_file, F, d, sha, ext)
    already = existing is not None
    if already:
        path = existing
    else:
        host = _host_slug(cap_url)
        stem = f"warp-{host}-{cap_ts or ts}-{sha[:12]}"
        path = d / f"{stem}{ext}"
        # A file already under this name holds other bytes (find_saved_file checked the
        # whole hash). It is left alone and this one takes a numbered name beside it.
        n = 2
        while path.exists() and n < 100:
            path = d / f"{stem}-{n}{ext}"
            n += 1
        if path.exists() or not F.inside(d, path):
            diags.append(M.diag("error", "DOWNLOAD_DIR_UNUSABLE",
                                "The file could not be given a free name inside the download folder. "
                                "Nothing was saved.", None))
            return unsaved("not_saved", archived_http_status=status, content_type=ctype)
        try:
            await asyncio.to_thread(F.write_atomic, path, body)
        except OSError as exc:
            diags.append(M.diag(
                "error", "DOWNLOAD_DIR_UNUSABLE",
                f"The file arrived but could not be written ({type(exc).__name__}).",
                f"Check that the folder named in {F.DOWNLOAD_ENV} can be written to, and that the "
                "file is not open in another program."))
            return unsaved("not_saved", archived_http_status=status, content_type=ctype)

    fetch_record = {
        "resolved_via": "warp",
        "original_url": cap_url,
        "viewer_url": base_extra["viewer_url"],
        "requested_timestamp": ts,
        "capture_timestamp": cap_ts,
        "capture_datetime_utc": base_extra["capture_datetime_utc"],
        "collection": collection,
        "source_url": frame_url,
        "redirects": hops,
        "content_type": ctype or None,
        "archived_http_status": status,
        "licence": None,
        "rights_note": "Copyright remains with the original publisher. Cite the viewer_url; "
                       "do not redistribute the file.",
        "fetched_at": datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds"),
        "fetched_by": f"bibliograph-mcp {F._bibliograph_version()} warp {__version__}",
    }
    # One provenance file per saved file, in the fetch source's shape; a second fetch
    # of the same bytes (a later capture, unchanged) is added to it, not discarded.
    prov_path = d / f"{path.stem}.provenance.json"
    prov = await asyncio.to_thread(F.read_provenance, prov_path, d)
    fetches = prov.get("fetches") if isinstance(prov.get("fetches"), list) else []
    prov = {"file": path.name, "sha256": sha, "bytes": len(body), "fetches": fetches + [fetch_record]}
    prov_written = True
    try:
        await asyncio.to_thread(F.write_atomic, prov_path,
                                json.dumps(prov, ensure_ascii=False, indent=1).encode("utf-8"))
    except OSError:
        prov_written = False

    extra = {
        **base_extra,
        "status": "already_saved" if already else "saved",
        "saved": True,
        "archived_http_status": status,
        "content_type": ctype or None,
        "saved_path": str(path),
        "file": path.name,
        "sha256": sha,
        "bytes": len(body),
        "provenance_file": prov_path.name if prov_written else None,
        "already_saved": already,
    }
    diags.append(M.diag(
        "info", "ALREADY_SAVED" if already else "SAVED",
        (f"This file (SHA-256 {sha[:12]}…) was already in the download folder as {path.name}; "
         "it was not written again." if already else
         f"Saved as {path.name} ({len(body):,} bytes, SHA-256 {sha[:12]}…)."), None))
    if disagree:
        diags.append(M.diag(
            "warning", "CONTENT_NOT_AS_NAMED",
            f"The address ends in a different file type from what WARP served ({ctype or 'no type stated'}); "
            f"the file was saved as {ext} by what it contains.",
            "This is often an error or notice page captured in place of the file. Open it before citing it."))
    if ext == ".html":
        diags.append(M.diag(
            "info", "HTML_AS_REPLAYED",
            "This is a web page as WARP's replay serves it, with its links rewritten to the archive; "
            "the hash identifies this replay, not the publisher's original bytes.",
            "To read the page, use warp_read_capture."))
    if ext == ".pdf":
        try:
            probe = await F.probe_text(body, None, F.FETCH_PROBE_PAGES)
            read = sorted(probe["texts"])
            layer, empty, tdiags = F.text_layer_diags(probe, read)
            extra.update({"page_count": probe["page_count"], "text_layer": layer,
                          "pages_without_text": F.page_ranges(empty) or None})
            diags += tdiags
            if probe["page_count"] and probe["page_count"] > F.FETCH_PROBE_PAGES and not probe["error"]:
                diags.append(M.diag("info", "PROBE_LIMITED",
                                    f"The text layer was checked on the first {F.FETCH_PROBE_PAGES} of "
                                    f"{probe['page_count']} pages only.",
                                    "Use fetch_pdf_text with a page range for the rest."))
        except Exception as exc:  # the file is saved; a failed look inside must not unsay that
            diags.append(M.diag("warning", "PDF_NOT_PROBED",
                                f"The PDF was saved but its text layer was not checked ({type(exc).__name__}).",
                                "Use fetch_pdf_text on the saved file."))
    if not prov_written:
        diags.append(M.diag("warning", "PROVENANCE_NOT_WRITTEN",
                            "The file was saved but its provenance file could not be written.",
                            "The receipt still records the capture and the SHA-256; re-run to write it."))
    item = M.make_item(**_url_field_kwargs(cap_url), fulltext_url=frame_url, year=cap_year,
                       matched_in="capture_file", record_type="web_capture", extra=extra)
    return _emit(op, url, u, q, [item], 1, diags, extra_ids=[f"sha256:{sha}"])


# ------------------------------------------------------------------ MCP wiring


mcp = _MCPServer("warp")


@mcp.tool()
async def warp_list_captures(url: str, from_date: Optional[str] = None, to_date: Optional[str] = None,
                             limit: int = 50, newest_first: bool = False) -> dict:
    """List the captures the NDL Web Archiving Project (WARP) holds for ONE exact URL.

    WARP is browser-first: the NDL offers no API for bulk use, only Memento access one URL
    at a time, spaced at least MIN_REQUEST_INTERVAL seconds apart; heavy automated use may
    be blocked. Don't know the URL yet? Use ndl_search_warp first to find the site by
    subject in the NDL catalogue, then pass its URL here.

    Returns the total number of captures, first and last capture, a count per year, and up
    to `limit` captures (max 100) inside the optional date range, each with its 14-digit
    timestamp and citable viewer URL. One request to WARP. Pass a timestamp to
    warp_read_capture to read one. Archived content remains the copyright of its original
    publisher; the viewer_url is the citable form of a capture.

    Args:
        url: the ORIGINAL page URL, e.g. "https://www.mhlw.go.jp/". Exact spelling matters.
        from_date: optional lower bound, "YYYY", "YYYY-MM" or "YYYY-MM-DD".
        to_date: optional upper bound, same formats (inclusive).
        limit: captures to list, 1-100 (default 50).
        newest_first: list the newest captures first.

    An empty result is NOT proof that WARP lacks the page; the response lists URL
    variants to try.
    """
    return await list_captures(url, from_date, to_date, limit, newest_first)


@mcp.tool()
async def warp_nearest_capture(url: str, date: str) -> dict:
    """Find the WARP capture of ONE exact URL nearest to a date, plus the captures just
    before and just after it.

    WARP is browser-first: the NDL offers no API for bulk use, only Memento access one URL
    at a time, spaced at least MIN_REQUEST_INTERVAL seconds apart; heavy automated use may
    be blocked. Don't know the URL yet? Use ndl_search_warp first to find the site by
    subject, then pass its URL here.

    Args:
        url: the ORIGINAL page URL.
        date: "YYYY", "YYYY-MM", "YYYY-MM-DD" or a 14-digit timestamp.

    One request to WARP. Use the returned timestamp with warp_read_capture. Archived
    content remains the copyright of its original publisher; the viewer_url is the
    citable form of a capture.
    """
    return await nearest_capture(url, date)


@mcp.tool()
async def warp_read_capture(url: str, timestamp: str, max_chars: int = 6000, offset: int = 0,
                            include_links: bool = False) -> dict:
    """Open one WARP capture and return its text.

    WARP is browser-first: the NDL offers no API for bulk use, only Memento access one URL
    at a time, spaced at least MIN_REQUEST_INTERVAL seconds apart; heavy automated use may
    be blocked. This tool reads one capture, found beforehand with warp_list_captures or
    warp_nearest_capture (and those, in turn, from a URL found by subject with
    ndl_search_warp if you did not already have one).

    Args:
        url: the ORIGINAL page URL.
        timestamp: the 14-digit capture timestamp from warp_list_captures or
            warp_nearest_capture.
        max_chars: characters of text to return (200-20000, default 6000).
        offset: character offset for reading a long page in pieces.
        include_links: also return up to 60 links on the page, rewritten to their original
            URLs (useful for finding PDFs and sub-pages; warp_fetch_file saves one file).

    Two requests to WARP (viewer page, then capture), plus one per archived redirect, up to
    three. Reports status "ndl_premises_only" when WARP holds the capture but limits it to
    NDL buildings — a finding about access, not an absence. The capture timestamp returned
    may differ from the one requested. Archived content remains the copyright of its
    original publisher, not the NDL's or this server's; cite the returned viewer_url, the
    citable form of the capture, not a URL to redistribute the page's content under.
    """
    return await read_capture(url, timestamp, max_chars, offset, include_links)


@mcp.tool()
async def warp_fetch_file(url: str, timestamp: str) -> dict:
    """Save ONE archived file from a WARP capture (a PDF, a spreadsheet) into the download
    folder, with its provenance.

    WARP is browser-first: the NDL offers no API for bulk use and asks users to refrain from
    large-scale automated access. This tool saves one file per call, the file a person would
    open from the capture in a browser; it takes no list and follows no links. Find the file's
    address first with warp_read_capture(include_links=True) on the page that links to it, or
    ask warp_nearest_capture about the file's own address.

    Args:
        url: the ORIGINAL address of the file, e.g. "https://www.bunka.go.jp/.../x.pdf".
        timestamp: the 14-digit capture timestamp from warp_list_captures,
            warp_nearest_capture or warp_read_capture.

    Two requests to WARP (viewer page, then the file), plus two per archived redirect, up to
    three redirects; one request when the same capture is already in the folder with its
    recorded hash intact. Files over 100 MB are not saved. Reports the saved file's name, SHA-256
    and size, and for a PDF its page count and which pages carry a text layer; the file can
    then be read with fetch_pdf_text. A provenance file beside it records the original
    address, the capture timestamp, the collection and the citable viewer_url.

    Three outcomes are told apart and none is an error: saved; "ndl_premises_only", where
    WARP holds the capture but limits it to NDL buildings; and NO_CAPTURE_AT_THIS_ADDRESS,
    which is not evidence the file never existed. The capture timestamp returned may differ
    from the one requested. Archived content remains the copyright of its original publisher,
    not the NDL's or this server's: cite the viewer_url and do not redistribute the file.
    """
    return await fetch_file(url, timestamp)


def main() -> None:
    mcp.run()


if __name__ == "__main__":
    main()

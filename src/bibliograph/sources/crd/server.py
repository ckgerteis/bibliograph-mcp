"""
CRD source (v0.1.0)
===================
Search and record reads over the Reference Kyōdō Database (レファレンス協同
データベース, CRD), the National Diet Library's shared database of the
reference questions Japanese libraries have answered, their research guides
(調べ方マニュアル), special collections and library profiles.

  search and records   https://crd.ndl.go.jp/api/refsearch   API 2.0, CQL query, XML

## Provenance of this interface

Documented by the NDL: help page 7 (https://crd.ndl.go.jp/jp/help/general/help_07.html)
and the API 2.0 specification
(https://crd.ndl.go.jp/jp/help/general/help_07_api_2.html), both read
13 Dec 2026. Endpoint knowledge was first read from jp-lit-mcp 0.19.2
(src/sources/crd, Copyright (c) 2026 itarun, MIT licence; see NOTICE). This
module is a rewrite to bibliograph's contract, not a translation of that code: it
reads the XML format, where jp-lit read RSS and split its description text.

Behaviour probed live on 13 Dec 2026 (fixtures in tests/crd/fixtures):
  - every answer is HTTP 200; a refused request says results_cd 1 with
    err_code, err_fld and err_msg (0101 no condition, 0309 a field other
    than anywhere under type=all, 0502 an unknown field).
  - results_num is honoured as sent (5, 20); results_get_position is
    echoed; a position past the end answers no <result> with the true
    hit_num.
  - a sys-id query for an unknown record answers hit_num 0.
  - library profiles carry no sys-id and cannot be queried by one; lib-id
    alone is refused (0101), lib-id with reg-date_from=19000101 answers the
    one profile.
  - one research guide's text runs to 211,287 characters; text fields are
    cut here and read in windows by crd_get_record.

## Access position

Use is permitted only where no economic return is received (利用条件).
Displays must say the CRD API is used and name the contributing library of
each record, which holds its copyright. The NDL asks continuous users to
tell its secretariat who they are. This source sends serial requests at
least MIN_REQUEST_INTERVAL seconds apart, one page per call, and never pages
by itself.
"""
from __future__ import annotations

import asyncio
import datetime as _dt
import json
import logging
import re
import time
import xml.etree.ElementTree as ET
from typing import Any, Literal, Optional
from urllib.parse import parse_qs, urlparse

import httpx
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
try:  # mcp SDK 1.x
    from mcp.server.fastmcp import FastMCP as _MCPServer
except ModuleNotFoundError:  # mcp SDK 2.x removed mcp.server.fastmcp
    from mcp.server.mcpserver import MCPServer as _MCPServer

from ... import mediation as M
from ... import receipt_ids as _rids

__version__ = "0.1.0"

logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)

# ==============================================================================
# Configuration
# ==============================================================================

SERVER_NAME = "crd"
M.register_server(SERVER_NAME, __version__)
SEARCH_URL = "https://crd.ndl.go.jp/api/refsearch"
DETAIL_URL = "https://crd.ndl.go.jp/reference/detail"
TIMEOUT = 45.0
USER_AGENT = (f"bibliograph-mcp crd/{__version__} (interactive scholarly use, non-commercial; "
              "serial requests, no harvesting)")

MIN_REQUEST_INTERVAL = 2.0
DEFAULT_SIZE = 10
MAX_SIZE = 50
MAX_RESPONSE_CHARS = 20_000       # of compact JSON, as the other sources
FIT_HEADROOM = 1_500             # room for the receipt and diagnostics emit() adds after fitting
SEARCH_TEXT_CHARS = 300           # the main text of a search hit
SEARCH_OTHER_CHARS = 150          # each other text field, and each cited source, of a search hit
SEARCH_BIBL = 3                   # cited sources listed in a search hit (bibl_count gives them all)
RECORD_TEXT_CHARS = 12_000        # the window of a record's main text
RECORD_OTHER_CHARS = 3_000        # each other text field of a record

PROVENANCE = {
    "search": "documented API 2.0 (crd.ndl.go.jp/jp/help/general/help_07_api_2.html, read "
              "2026-12-13); behaviour probed 2026-12-13",
    "record": "documented API 2.0, sys-id query (lib-id for library profiles); probed 2026-12-13",
}

ATTRIBUTION = (
    "Data from the Reference Kyōdō Database (レファレンス協同データベース), National Diet "
    "Library, through its API 2.0 (crd.ndl.go.jp). Each record's copyright belongs to the "
    "library that contributed it, named in source.holding_org; name that library when you "
    "show or cite the record."
)

COVERAGE_NOTE = (
    "CRD holds what participating libraries chose to publish: reference questions and "
    "their answers (type=reference), research guides (manual), special collections "
    "(collection) and library profiles (profile). Answers record one library's search on "
    "one day; they are leads to sources, not findings. Absence here says only that no "
    "library published such a case. Terms: the API may be used only where no economic "
    "return is received; do not use these records in paid work. Long texts are cut; "
    "crd_get_record reads them in windows. This source never pages by itself."
)

TYPES = ("reference", "manual", "collection", "profile")

# query fields per type (API 2.0 specification, クエリー対象項目)
FIELDS: dict[str, tuple[str, ...]] = {
    "reference": ("anywhere", "question", "reg-id", "answer", "solution", "keyword", "ndc",
                  "res-type", "con-type", "bibl-desc", "bibl-isbn", "ans-proc", "referral",
                  "pre-res", "note", "ptn-type", "contri", "sys-id", "lib-name"),
    "manual": ("anywhere", "theme", "reg-id", "guide", "completion", "keyword", "ndc",
               "bibl-desc", "bibl-isbn", "note", "sys-id", "lib-name"),
    "collection": ("anywhere", "col-name", "reg-id", "outline", "origin", "restriction",
                   "catalog", "literature", "number", "continue", "keyword", "ndc", "note",
                   "sys-id", "lib-name"),
    "profile": ("anywhere", "lib-type", "lib-name", "address", "open-info", "restriction",
                "outline", "feature", "notes", "access", "isil"),
}

SORTS: dict[str, tuple[str, ...]] = {
    "reference": ("fit", "reg-id", "crt-date", "reg-date", "lst-date", "access-num", "applause-num"),
    "manual": ("fit", "reg-id", "crt-date", "reg-date", "lst-date", "access-num", "applause-num"),
    "collection": ("fit", "reg-id", "reg-date", "lst-date", "access-num", "applause-num"),
    "profile": ("fit", "pro-key", "reg-date", "lst-date", "access-num", "applause-num"),
}

TITLE_TAG = {"reference": "question", "manual": "theme", "collection": "col-name",
             "profile": "lib-name"}
MAIN_TEXT = {"reference": "answer", "manual": "guide", "collection": "outline",
             "profile": "feature"}
RECORD_TYPE = {"reference": "reference_case", "manual": "research_guide",
               "collection": "special_collection", "profile": "library_profile"}
VIEW_PAGE = {"ref_view": "reference", "man_view": "manual", "col_view": "collection",
             "pro_view": "profile"}
SYS_ID_TYPE = {"1": "reference", "2": "manual", "3": "collection"}   # probed 13 Dec 2026

_SYS_ID = re.compile(r"^\d{10}$", re.ASCII)
_LIB_ID = re.compile(r"^\d{7}$", re.ASCII)

# ==============================================================================
# Transport - serial, interval-held, no auto-pagination
# ==============================================================================

_lock = asyncio.Lock()
_last_request_at = 0.0


async def _get(params: dict) -> tuple[Optional[httpx.Response], list[dict]]:
    """One serial GET with the interval held. Returns (response, diagnostics)."""
    global _last_request_at
    diagnostics: list[dict] = []
    async with _lock:
        wait = MIN_REQUEST_INTERVAL - (time.monotonic() - _last_request_at)
        if wait > 0:
            await asyncio.sleep(wait)
        try:
            async with httpx.AsyncClient(timeout=TIMEOUT, follow_redirects=True,
                                         headers={"User-Agent": USER_AGENT}) as client:
                resp = await client.get(SEARCH_URL, params=params)
        except httpx.TimeoutException:
            diagnostics.append(M.diag(
                "error", "READ_TIMEOUT",
                f"{SEARCH_URL} did not answer within {TIMEOUT:.0f}s. A timeout is not a zero result.",
                "Wait, then issue one request; do not report the query as empty."))
            return None, diagnostics
        except httpx.HTTPError as exc:
            diagnostics.append(M.diag(
                "error", "TRANSPORT_ERROR", f"{SEARCH_URL}: {type(exc).__name__}: {exc}",
                "Check that this machine can reach crd.ndl.go.jp."))
            return None, diagnostics
        finally:
            _last_request_at = time.monotonic()
    if resp.status_code == 429:
        diagnostics.append(M.diag(
            "error", "RATE_LIMITED", "CRD answered 429 (too many requests).",
            "Pause CRD queries for some minutes; the query was not run, so this is not a zero result."))
        return None, diagnostics
    return resp, diagnostics

# ==============================================================================
# Inputs
# ==============================================================================

try:
    mcp = _MCPServer("crd", version=__version__)
except TypeError:  # mcp SDK 1.x
    mcp = _MCPServer("crd")


def _date8(v: Optional[str]) -> Optional[str]:
    """'20200101' from YYYY, YYYY-MM-DD, YYYYMMDD; None for None."""
    if v is None:
        return None
    s = v.strip().replace("-", "")
    if re.fullmatch(r"\d{4}", s, re.ASCII):
        s += "0101"
    if not re.fullmatch(r"\d{8}", s, re.ASCII):
        raise ValueError(f"{v!r}: give a date as YYYY, YYYY-MM-DD or YYYYMMDD")
    try:
        _dt.date(int(s[:4]), int(s[4:6]), int(s[6:]))
    except ValueError:
        raise ValueError(f"{v!r} is not a calendar date") from None
    return s


class SearchInput(BaseModel):
    """Search CRD."""
    model_config = ConfigDict(extra="forbid")

    query: str = Field(..., min_length=1, description=(
        "Words to search for. Several words are ANDed with match='all' (the default), ORed "
        "with 'any'; 'exact' matches the words as one phrase. Search in Japanese."))
    type: Literal["reference", "manual", "collection", "profile"] = Field("reference", description=(
        "reference: reference questions and answers (レファレンス事例); manual: research "
        "guides (調べ方マニュアル); collection: special collections (特別コレクション); "
        "profile: participating libraries (参加館プロファイル)."))
    field: str = Field("anywhere", description=(
        "Where to look: 'anywhere' (all fields, as the site's simple search) or one field of "
        "the type, e.g. for reference question, answer, keyword, ndc, bibl-desc (the sources "
        "cited), ans-proc (the answering process), lib-name (the answering library); for "
        "manual theme, guide; for collection col-name, outline, origin; for profile "
        "lib-name, address, feature."))
    match: Literal["all", "any", "exact"] = Field("all", description=(
        "all: every word (CQL all); any: at least one (any); exact: the words as a phrase (=)."))
    library_group: Optional[Literal["ndl", "public", "academic", "special", "school", "archives"]] = Field(
        None, description="Only records from one kind of library (lib-group).")
    library_id: Optional[str] = Field(None, description=(
        "Only records from one library, by its 7-digit CRD library code (lib-id), as a hit's "
        "extra.lib_id gives it."))
    created_from: Optional[str] = Field(None, description=(
        "reference and manual only: created on or after (crt-date), YYYY, YYYY-MM-DD or YYYYMMDD."))
    created_to: Optional[str] = Field(None, description="reference and manual only: created on or before.")
    sort: str = Field("fit", description=(
        "fit (relevance, the default), reg-id, crt-date (reference, manual), reg-date, "
        "lst-date, access-num, applause-num, pro-key (profile)."))
    sort_order: Literal["desc", "asc"] = Field("desc", description="desc (fit desc is most relevant first) or asc.")
    size: int = Field(DEFAULT_SIZE, ge=1, le=MAX_SIZE, description=(
        f"Records to return, default {DEFAULT_SIZE}, at most {MAX_SIZE}."))
    start: int = Field(0, ge=0, le=100_000, description="Offset of the first record (0 is the first).")

    @field_validator("library_id")
    @classmethod
    def _lib(cls, v):
        if v is not None and not _LIB_ID.match(v.strip()):
            raise ValueError("library_id is CRD's 7-digit library code, e.g. 1110001")
        return v.strip() if v else v

    @model_validator(mode="after")
    def _check(self):
        if self.field not in FIELDS[self.type]:
            raise ValueError(f"field {self.field!r} is not a {self.type} field; use one of: "
                             + ", ".join(FIELDS[self.type]))
        if self.sort not in SORTS[self.type]:
            raise ValueError(f"sort {self.sort!r} is not offered for {self.type}; use one of: "
                             + ", ".join(SORTS[self.type]))
        if (self.created_from or self.created_to) and self.type not in ("reference", "manual"):
            raise ValueError("created_from and created_to apply to reference and manual only")
        a, b = _date8(self.created_from), _date8(self.created_to)
        if a and b and a > b:
            raise ValueError("created_from is later than created_to")
        if not _words(self.query):
            raise ValueError("query has no searchable words")
        return self


class RecordInput(BaseModel):
    """Read one CRD record."""
    model_config = ConfigDict(extra="forbid")

    record: str = Field(..., min_length=7, description=(
        "A CRD record: its URL (https://crd.ndl.go.jp/reference/detail?page=ref_view&id=1000364268), "
        "as a crd_search hit gives it in url, its 10-digit registration number (sys-id), or a "
        "library profile's 7-digit library code."))
    text_offset: int = Field(0, ge=0, description=(
        f"Where to start reading the record's main text (answer, guide, outline or feature), "
        f"in characters; {RECORD_TEXT_CHARS:,} are returned a call. A record's text_window "
        "gives the next offset."))


def _words(q: str) -> str:
    """The query's words with CQL's quote and backslash removed, control characters
    dropped and whitespace collapsed, so nothing can end the quoted term early."""
    q = "".join(c for c in q if c.isprintable() or c.isspace())
    return " ".join(q.replace('"', " ").replace("\\", " ").split())


def cql(p: SearchInput) -> str:
    rel = {"all": "all", "any": "any", "exact": "="}[p.match]
    return f'{p.field} {rel} "{_words(p.query)}"'


def api_params(p: SearchInput) -> dict[str, Any]:
    out: dict[str, Any] = {"type": p.type, "query": cql(p)}
    if p.library_group:
        out["lib-group"] = p.library_group
    if p.library_id:
        out["lib-id"] = p.library_id
    if p.created_from:
        out["crt-date_from"] = _date8(p.created_from)
    if p.created_to:
        out["crt-date_to"] = _date8(p.created_to)
    out["sort"] = p.sort
    out["sort_order"] = p.sort_order
    out["results_num"] = p.size
    out["results_get_position"] = p.start + 1
    return out


def parse_record_ref(s: str) -> Optional[tuple[str, str]]:
    """(type, id) from a record URL, sys-id or library code, else None."""
    s = s.strip()
    if _SYS_ID.match(s):
        t = SYS_ID_TYPE.get(s[0])
        return (t, s) if t else None
    if _LIB_ID.match(s):
        return ("profile", s)
    u = urlparse(s)
    if u.scheme in ("http", "https") and u.netloc == "crd.ndl.go.jp" and u.path == "/reference/detail":
        q = parse_qs(u.query)
        t = VIEW_PAGE.get((q.get("page") or [""])[0])
        rid = (q.get("id") or [""])[0]
        if t == "profile" and _LIB_ID.match(rid):
            return (t, rid)
        # the page type must agree with the number's own type, or the sys-id query finds nothing
        if t and t != "profile" and _SYS_ID.match(rid) and SYS_ID_TYPE.get(rid[0]) == t:
            return (t, rid)
    return None


def record_params(rtype: str, rid: str) -> dict[str, Any]:
    if rtype == "profile":
        # lib-id alone is refused (0101); a registration date from 1900 is the condition
        return {"type": "profile", "lib-id": rid, "reg-date_from": "19000101"}
    return {"type": rtype, "query": f'sys-id = "{rid}"'}

# ==============================================================================
# Shaping records
# ==============================================================================


def _t(el: Optional[ET.Element]) -> Optional[str]:
    if el is None:
        return None
    s = "".join(el.itertext()).replace("\r\n", "\n").replace(" ", " ").strip()
    return s or None


def read_result_set(resp: Optional[httpx.Response], diagnostics: list[dict]) -> Optional[ET.Element]:
    """The <result_set> of an answered request, or None with the reason recorded."""
    if resp is None:
        return None
    if resp.status_code != 200:
        diagnostics.append(M.diag(
            "error", "HTTP_STATUS", f"CRD answered {resp.status_code}.",
            "The query was not run; this is not a zero result."))
        return None
    try:
        root = ET.fromstring(resp.content)
    except ET.ParseError as exc:
        diagnostics.append(M.diag(
            "error", "UPSTREAM_LAYOUT_CHANGED", f"CRD's answer is not XML ({exc}).",
            "CRD may have changed its API; this is not a zero result. Report it."))
        return None
    if root.tag != "result_set":
        diagnostics.append(M.diag(
            "error", "UPSTREAM_LAYOUT_CHANGED", f"CRD's answer has root <{root.tag}>, not <result_set>.",
            "CRD may have changed its API; this is not a zero result. Report it."))
        return None
    if (root.findtext("results_cd") or "").strip() != "0":
        errs = [" ".join(x for x in (_t(e.find("err_code")), _t(e.find("err_fld")), _t(e.find("err_msg"))) if x)
                for e in root.iter("err_item")]
        diagnostics.append(M.diag(
            "error", "QUERY_REJECTED",
            "CRD refused the request: " + ("; ".join(errs) or "results_cd is not 0, with no error given") + ".",
            "This source checks fields and sorts before sending, so the API may have changed. "
            "The query was not run; this is not a zero result."))
        return None
    return root


def _cut(text: Optional[str], limit: int, name: str, cut: list[str]) -> Optional[str]:
    if text and len(text) > limit:
        cut.append(name)
        return text[:limit]
    return text


def record_fields(rec: ET.Element) -> dict[str, Any]:
    """Every child of a record element: repeated tags as lists, bibl and class structured."""
    out: dict[str, Any] = {}
    for ch in rec:
        tag = ch.tag
        if tag == "system":
            for g in ch:
                out[g.tag] = _t(g)
        elif tag == "bibl":
            out.setdefault("bibl", []).append({
                "description": _t(ch.find("bibl-desc")), "isbn": _t(ch.find("bibl-isbn")),
                "note": _t(ch.find("bibl-note"))})
        elif tag == "class":
            v = _t(ch)
            if v:
                out.setdefault("class", []).append(
                    {"scheme": ch.get("type"), "version": ch.get("version"), "value": v})
        elif tag in ("keyword", "contri", "referral"):
            v = _t(ch)
            if v:
                out.setdefault(tag, []).append(v)
        else:
            v = _t(ch)
            if v is not None or tag not in out:
                out[tag] = v
    return out


def _year(d: Optional[str]) -> Optional[int]:
    m = re.match(r"(\d{4})", d or "")
    return int(m.group(1)) if m else None


# promoted into extra or the item itself, so not repeated in extra.fields
_PROMOTED = {"sys-id", "lib-id", "reg-id", "url", "keyword", "class", "crt-date", "reg-date",
             "lst-date", "lib-name", "file-num"}


def make_record(rtype: str, rec: ET.Element, matched_in: str, *,
                text_limit: int, other_limit: int, text_offset: int = 0,
                bibl_limit: Optional[int] = None, compact: bool = False) -> tuple[dict, Optional[dict]]:
    """(item, text window or None) from one record element.

    compact (search hits): empty fields are left out of extra."""
    f = record_fields(rec)
    cut: list[str] = []
    bibl_count = len(f.get("bibl") or [])
    if bibl_limit is not None and bibl_count > bibl_limit:
        f["bibl"] = f["bibl"][:bibl_limit]
        cut.append("bibl")
    main = MAIN_TEXT[rtype]
    window = None
    full = f.get(main)
    if full is not None:
        piece = full[text_offset:text_offset + text_limit]
        window = {"field": main, "offset": text_offset, "returned": len(piece),
                  "total_chars": len(full),
                  "next_offset": text_offset + len(piece) if text_offset + len(piece) < len(full) else None}
        f[main] = piece
    for k, v in list(f.items()):
        if k != main and isinstance(v, str):
            f[k] = _cut(v, other_limit, k, cut)
        elif k == "bibl":
            for b in v:
                for bk in ("description", "note"):
                    b[bk] = _cut(b[bk], other_limit, "bibl", cut)
    if window and (window["next_offset"] is not None or text_offset):
        cut.append(main)
    title = f.get(TITLE_TAG[rtype])
    sys_id = f.get("sys-id")
    lib_id = f.get("lib-id")
    library = f.get("lib-name")
    extra = {
        "crd_type": rtype,
        "sys_id": sys_id if rtype != "profile" else None,
        "lib_id": lib_id,
        "reg_id": f.get("reg-id"),
        "record_url": f.get("url"),
        "keywords": f.get("keyword") or [],
        "ndc": [{"value": c["value"], "edition": c.get("version")}
                for c in f.get("class") or [] if (c.get("scheme") or "").upper() == "NDC"],
        "other_classification": [c for c in f.get("class") or []
                                 if (c.get("scheme") or "").upper() != "NDC"],
        "created": f.get("crt-date"),
        "registered": f.get("reg-date"),
        "last_updated": f.get("lst-date"),
        "main_text_field": main,
        "bibl_count": bibl_count,
        "truncated_fields": sorted(set(cut)),
        "fields": {k: v for k, v in f.items() if k not in _PROMOTED and k != TITLE_TAG[rtype]},
    }
    if rtype == "reference":
        extra["solved"] = {"0": True, "1": False}.get(f.get("solution") or "")
    if rtype == "manual":
        extra["complete"] = {"0": True, "1": False}.get(f.get("completion") or "")
    if compact:
        keep = {"crd_type", "sys_id", "lib_id", "record_url", "truncated_fields", "bibl_count"}
        extra = {k: v for k, v in extra.items() if k in keep or v not in (None, [], "", {})}
    item = M.make_item(
        title_ja=title, title_en=None, authors=[],
        year=_year(f.get("crt-date")) if rtype in ("reference", "manual") else None,
        url_ja=f.get("url"), matched_in=matched_in,
        record_type=RECORD_TYPE[rtype], holding_org=library, extra=extra)
    return item, window


def _records(root: ET.Element, rtype: str) -> list[ET.Element]:
    return [r.find(rtype) for r in root.findall("result") if r.find(rtype) is not None]

# ==============================================================================
# Envelopes
# ==============================================================================


def _local_id(it: dict) -> Optional[str]:
    e = _rids.extra_of(it)
    if e.get("sys_id"):
        return _rids.prefixed("crd:", e["sys_id"])
    return _rids.prefixed("crd:lib/", e.get("lib_id"))


def _emit(env: dict) -> str:
    return json.dumps(json.loads(M.emit(_rids.finish(env, _local_id))),
                      ensure_ascii=False, separators=(",", ":"))


def _size(env: dict) -> int:
    return len(json.dumps(env, ensure_ascii=False, separators=(",", ":"), default=str))


def _fit(env: dict, next_hint) -> None:
    """Drop trailing items until the envelope fits one tool call, and say so."""
    items = env.get("items") or []
    asked = len(items)
    while len(items) > 1 and _size(env) > MAX_RESPONSE_CHARS - FIT_HEADROOM:
        items.pop()
    if len(items) < asked:
        kept = len(items)
        env["result"]["returned"] = kept
        env["diagnostics"].append(M.diag(
            "warning", "RECORDS_TRIMMED",
            f"Returned {kept} of the {asked} records this call fetched: the rest would not fit in "
            f"one tool call (limit {MAX_RESPONSE_CHARS:,} characters). They were left out, not missing.",
            next_hint(kept)))


def search_envelope(p: SearchInput, root: Optional[ET.Element], diagnostics: list[dict]) -> dict:
    params = api_params(p)
    items: list[dict] = []
    total = 0
    if root is not None:
        matched = "metadata_any_field" if p.field == "anywhere" else p.field
        recs = _records(root, p.type)[:p.size]
        bad = 0
        for r in recs:
            try:
                items.append(make_record(p.type, r, matched, text_limit=SEARCH_TEXT_CHARS,
                                         other_limit=SEARCH_OTHER_CHARS, bibl_limit=SEARCH_BIBL,
                                         compact=True)[0])
            except Exception:  # noqa: BLE001 - one bad record must not cost the page
                bad += 1
        if bad:
            diagnostics.append(M.diag(
                "warning", "RECORD_UNREADABLE",
                f"{bad} record(s) on this page had an unexpected shape and were left out.",
                "Read them with crd_get_record if they matter."))
        raw_total = (root.findtext("hit_num") or "").strip()
        reported = raw_total.isascii() and raw_total.isdigit()
        if reported:
            total = int(raw_total)
        else:
            total = len(items)
            diagnostics.append(M.diag(
                "warning", "TOTAL_UNREPORTED",
                "CRD's answer carried no hit_num; the total given is the number of records on "
                "this page.", "Do not cite this total."))
        pos = (root.findtext("results_get_position") or "").strip()
        if pos.isdigit() and int(pos) != p.start + 1:
            diagnostics.append(M.diag(
                "warning", "PAGING_MISMATCH",
                f"Asked for records from {p.start + 1}; CRD says this page starts at {pos}.",
                "Check result.start before citing positions."))
        if not items and not bad:
            if total and p.start >= total:
                diagnostics.append(M.diag(
                    "warning", "START_BEYOND_TOTAL",
                    f"start={p.start} is past the last of CRD's {total:,} records.",
                    f"Ask again with a start below {total}."))
            elif not total and reported:
                diagnostics.append(M.diag(
                    "info", "ZERO_RESULTS", "CRD returned no records for these conditions.",
                    "A zero here means no participating library published such a "
                    f"{p.type} record. Try match='any', field='anywhere', other spellings, or "
                    "another type."))
            elif total:
                diagnostics.append(M.diag(
                    "warning", "EMPTY_PAGE",
                    f"CRD reports {total:,} records but returned none from start={p.start}.",
                    "This is not a zero result. Ask once more; if it repeats, report it."))
        if any(i["extra"]["truncated_fields"] for i in items):
            diagnostics.append(M.diag(
                "info", "TEXT_TRUNCATED",
                f"Search hits carry the first {SEARCH_TEXT_CHARS} characters of the main text, "
                f"{SEARCH_OTHER_CHARS} of other texts and {SEARCH_BIBL} cited sources (each hit's "
                "extra.truncated_fields names what was cut; bibl_count gives the sources' number).",
                "Read the whole record with crd_get_record."))
    env = M.build_envelope(
        server=SERVER_NAME, operation="search", input_terms=p.query,
        normalized=cql(p), params=params, matching_mode=f"cql_{p.match}",
        total=total, start=p.start, items=items, diagnostics=diagnostics,
        attribution=ATTRIBUTION, coverage_note=COVERAGE_NOTE)
    env["endpoint"] = SEARCH_URL
    env["endpoint_provenance"] = PROVENANCE["search"]
    _fit(env, lambda kept: f"Ask again with start={p.start + kept}.")
    return env


def record_envelope(p: RecordInput, ref: Optional[tuple[str, str]], root: Optional[ET.Element],
                    diagnostics: list[dict]) -> dict:
    items: list[dict] = []
    if ref is None:
        diagnostics.append(M.diag(
            "error", "BAD_IDENTIFIER",
            f"{p.record!r} is not a CRD record URL, 10-digit registration number or 7-digit library code.",
            "Pass e.g. https://crd.ndl.go.jp/reference/detail?page=ref_view&id=1000364268 or 1000364268."))
    elif root is not None:
        rtype, rid = ref
        recs = _records(root, rtype)
        if not recs:
            diagnostics.append(M.diag(
                "warning", "NOT_FOUND", f"CRD has no public {rtype} record {rid}.",
                "Check the number against a crd_search hit; unpublished records are not served."))
        else:
            item, window = make_record(rtype, recs[0], "identifier", text_limit=RECORD_TEXT_CHARS,
                                       other_limit=RECORD_OTHER_CHARS, text_offset=p.text_offset)
            item["extra"]["text_window"] = window
            items.append(item)
            if window and p.text_offset and p.text_offset >= window["total_chars"]:
                diagnostics.append(M.diag(
                    "warning", "OFFSET_BEYOND_TEXT",
                    f"text_offset={p.text_offset} is past the end of the {window['field']} text "
                    f"({window['total_chars']:,} characters).",
                    "Ask again with text_offset=0."))
            elif window and window["next_offset"] is not None:
                diagnostics.append(M.diag(
                    "info", "TEXT_WINDOW",
                    f"The {window['field']} text runs to {window['total_chars']:,} characters; this "
                    f"call returns {window['offset']:,} to {window['offset'] + window['returned']:,}.",
                    f"Ask again with text_offset={window['next_offset']} for the next part."))
            other = [k for k in item["extra"]["truncated_fields"] if k != window_field(window)]
            if other:
                diagnostics.append(M.diag(
                    "info", "TEXT_TRUNCATED",
                    f"Fields cut at {RECORD_OTHER_CHARS:,} characters: {', '.join(other)}.",
                    "Read them in full on the record's page (ids.url_ja)."))
    rtype, rid = ref if ref else (None, None)
    env = M.build_envelope(
        server=SERVER_NAME, operation="get_record", input_terms=p.record,
        normalized=rid or p.record.strip(),
        params=({**record_params(rtype, rid), "text_offset": p.text_offset} if ref else {}),
        matching_mode="identifier_fetch", total=len(items), start=0, items=items,
        diagnostics=diagnostics, attribution=ATTRIBUTION, coverage_note=COVERAGE_NOTE)
    env["endpoint"] = SEARCH_URL
    env["endpoint_provenance"] = PROVENANCE["record"]
    return env


def window_field(window: Optional[dict]) -> Optional[str]:
    return window["field"] if window else None

# ==============================================================================
# Tools
# ==============================================================================


@mcp.tool()
async def crd_search(params: SearchInput) -> str:
    """Search the Reference Kyōdō Database (レファレンス協同データベース),
    the NDL's shared record of reference questions Japanese libraries have
    answered, with the sources they used; also research guides (調べ方
    マニュアル), special collections and library profiles.

    Words in all fields or in one field of the type (question, answer,
    keyword, NDC, cited sources, answering process, library name, ...),
    matched as all words, any word or a phrase; filters for kind of library,
    one library, and creation date. Each hit gives the question or theme,
    the answering library, keywords, NDC, the start of the answer and the
    cited sources (the main text cut at 300 characters, other texts at 150,
    three cited sources). Non-commercial use only.
    One page per call, at most 50 records, requests two seconds apart.
    """
    resp, diagnostics = await _get(api_params(params))
    return _emit(search_envelope(params, read_result_set(resp, diagnostics), diagnostics))


@mcp.tool()
async def crd_get_record(params: RecordInput) -> str:
    """Read one Reference Kyōdō record in full: the question and answer, the
    answering process, prior research, every cited source with its ISBN and
    page note, keywords, NDC, referrals and the answering library; or a
    research guide, special collection or library profile. Takes the record
    URL a crd_search hit gives, its 10-digit registration number, or a
    library's 7-digit code. The main text is read in windows of 12,000
    characters (text_offset). Non-commercial use only.
    """
    ref = parse_record_ref(params.record)
    if ref is None:
        return _emit(record_envelope(params, None, None, []))
    resp, diagnostics = await _get(record_params(*ref))
    return _emit(record_envelope(params, ref, read_result_set(resp, diagnostics), diagnostics))


def main() -> None:  # pragma: no cover
    mcp.run()


if __name__ == "__main__":  # pragma: no cover
    main()

"""
IRDB source (v0.1.0)
====================
Search and record reads over IRDB (学術機関リポジトリデータベース), the
National Institute of Informatics' portal to the contents of Japan's
institutional repositories: journal articles, departmental bulletin papers
(紀要論文), theses, research reports, datasets.

  search   https://irdb.nii.ac.jp/opensearch/search   OpenSearch, Atom
  record   https://irdb.nii.ac.jp/<repository>/<item>  the item's own page (HTML)

## Provenance of this interface

Documented by NII: OpenSearch manual,
https://support.irdb.nii.ac.jp/ja/about/manual/opensearch (read 13 Dec 2026;
the cloud machine's proxy refused the support host, so it was read through a
fetch service). Endpoint and field knowledge was first read from jp-lit-mcp
0.19.2 (src/sources/irdb, Copyright (c) 2026 itarun, MIT licence; see NOTICE).
This module is a rewrite to bibliograph's contract, not a translation of that code.

Behaviour probed live on 13 Dec 2026, beyond or against the manual:
  - format defaults to RSS 2.0; format=atom gives the richer record (prism
    journal title, ISSN, volume, number, pages, publication date, language,
    record update date) but drops RSS's <category> (the NII resource type).
    This source asks for Atom; irdb_get_record reads the resource type from
    the item page.
  - format=json is ignored: RSS comes back.
  - count takes 20, 50 or 100 (manual). Any other value (count=2) silently
    gives 20, so this source asks for the smallest allowed page that holds
    `size` and cuts the page to `size` itself.
  - start is any 1-based offset (start=7 began at the seventh record of the
    first page); start=0 is read as 1; a start past the end answers 200
    with no entries and the true total.
  - a request with no condition answers the whole database (4,866,776
    records), so a search with no condition is refused here.
  - nothing is ever refused with an error status: unknown or malformed
    parameters are ignored.
  - an unknown item page answers 404.
  - IRDB lists the Japanese and English forms of a name as separate
    <author> entries, without saying which belong together.

## Access position

The manual states no rate limit. This source sends serial requests at least
MIN_REQUEST_INTERVAL seconds apart, returns one page per call, and never
pages by itself.
"""
from __future__ import annotations

import asyncio
import html as _html
import json
import logging
import re
import time
import xml.etree.ElementTree as ET
from typing import Any, Optional

import httpx
from pydantic import BaseModel, ConfigDict, Field, model_validator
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

SERVER_NAME = "irdb"
M.register_server(SERVER_NAME, __version__)
BASE_URL = "https://irdb.nii.ac.jp"
SEARCH_URL = BASE_URL + "/opensearch/search"
TIMEOUT = 45.0
USER_AGENT = (f"bibliograph-mcp irdb/{__version__} (interactive scholarly use; "
              "serial requests, no harvesting)")

MIN_REQUEST_INTERVAL = 2.0
UPSTREAM_COUNTS = (20, 50, 100)   # the only page sizes IRDB honours (manual; probed 13 Dec 2026)
DEFAULT_SIZE = 10
MAX_SIZE = 100
MAX_RESPONSE_CHARS = 20_000       # of compact JSON, as kokkai, jpsearch and jdcat
FIT_HEADROOM = 1_500             # room for the receipt and diagnostics emit() adds after fitting
MAX_DESCRIPTION_CHARS = 600

PROVENANCE = {
    "search": "documented OpenSearch (support.irdb.nii.ac.jp/ja/about/manual/opensearch, read "
              "2026-12-13); behaviour probed 2026-12-13",
    "record": "the item's public HTML page; layout probed 2026-12-13",
}

ATTRIBUTION = (
    "Records via IRDB (学術機関リポジトリデータベース), National Institute of Informatics "
    "(irdb.nii.ac.jp). Metadata is harvested by NII from each institutional repository; "
    "the full text, where there is one, is held and licensed by that repository (source_uri)."
)

COVERAGE_NOTE = (
    "IRDB indexes what Japan's institutional repositories deposit with NII: articles, "
    "bulletin papers, theses, reports and datasets, not books or newspapers in general. "
    "Metadata quality is each repository's own. `query` searches titles, creators, "
    "subjects, publishers, journal names, notes and identifiers; the field parameters "
    "search one field each. Absence here is absence from IRDB, not proof that no such "
    "work exists: check CiNii Research and J-STAGE too. This source never pages by itself."
)

_ATOM = "{http://www.w3.org/2005/Atom}"
_OS = "{http://a9.com/-/spec/opensearch/1.1/}"
_PRISM = "{http://prismstandard.org/namespaces/basic/2.0/}"

_ITEM_ID = re.compile(r"^(\d{5})/(\d{10})$")
_ITEM_URL = re.compile(r"^https?://irdb\.nii\.ac\.jp/(\d{5})/(\d{10})/?(?:[?#].*)?$")

# ==============================================================================
# Transport - serial, interval-held, no auto-pagination
# ==============================================================================

_lock = asyncio.Lock()
_last_request_at = 0.0


async def _get(url: str, params: Optional[dict] = None) -> tuple[Optional[httpx.Response], list[dict]]:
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
                resp = await client.get(url, params=params)
        except httpx.TimeoutException:
            diagnostics.append(M.diag(
                "error", "READ_TIMEOUT",
                f"{url} did not answer within {TIMEOUT:.0f}s. A timeout is not a zero result.",
                "Wait, then issue one request; do not report the query as empty."))
            return None, diagnostics
        except httpx.HTTPError as exc:
            diagnostics.append(M.diag(
                "error", "TRANSPORT_ERROR", f"{url}: {type(exc).__name__}: {exc}",
                "Check that this machine can reach irdb.nii.ac.jp."))
            return None, diagnostics
        finally:
            _last_request_at = time.monotonic()
    if resp.status_code == 429:
        diagnostics.append(M.diag(
            "error", "RATE_LIMITED", "IRDB answered 429 (too many requests).",
            "Pause IRDB queries for some minutes; the query was not run, so this is not a zero result."))
        return None, diagnostics
    return resp, diagnostics

# ==============================================================================
# Inputs
# ==============================================================================

try:
    mcp = _MCPServer("irdb", version=__version__)
except TypeError:  # mcp SDK 1.x
    mcp = _MCPServer("irdb")

# (input field, IRDB parameter), in the order sent.
FIELDS = (("query", "q"), ("title", "title"), ("author", "author"), ("keyword", "keyword"),
          ("journal", "journal"), ("issn", "issn"), ("publisher", "publisher"))


class SearchInput(BaseModel):
    """Search IRDB."""
    model_config = ConfigDict(extra="forbid")

    query: str = Field("", description=(
        "Words searched across titles, creators, contributors, subjects, publishers, "
        "journal names, notes, degree-granting bodies and identifiers (IRDB's `q`). "
        "Search in Japanese first; English titles are indexed where the repository gave one."))
    title: Optional[str] = Field(None, description="Words in the title only.")
    author: Optional[str] = Field(None, description=(
        "Creator name only, as the repository wrote it (often 姓,名 or 姓 名)."))
    keyword: Optional[str] = Field(None, description="Subject keyword only (主題).")
    journal: Optional[str] = Field(None, description="Journal or bulletin name only (雑誌名).")
    issn: Optional[str] = Field(None, description="ISSN, EISSN or NCID of the journal.")
    publisher: Optional[str] = Field(None, description="Publisher only (出版者), often the university.")
    fulltext_only: bool = Field(False, description=(
        "Only records with a full-text file in the repository (IRDB's fulltext=1)."))
    size: int = Field(DEFAULT_SIZE, ge=1, le=MAX_SIZE, description=(
        f"Records to return, default {DEFAULT_SIZE}, at most {MAX_SIZE}."))
    start: int = Field(0, ge=0, le=100_000, description="Offset of the first record (0 is the first).")

    @model_validator(mode="after")
    def _check(self):
        if not any(isinstance(getattr(self, f), str) and getattr(self, f).strip() for f, _ in FIELDS):
            raise ValueError("give at least one condition: query, title, author, keyword, journal, "
                             "issn or publisher (IRDB answers a search with none with its whole database)")
        return self


class RecordInput(BaseModel):
    """Read one IRDB record."""
    model_config = ConfigDict(extra="forbid")

    record: str = Field(..., min_length=5, description=(
        "An IRDB record: its URL (https://irdb.nii.ac.jp/06924/0007511552), as an "
        "irdb_search hit gives it in url, or its ID (06924/0007511552)."))


def upstream_count(size: int) -> int:
    """The smallest page IRDB honours that holds `size` records."""
    return next(c for c in UPSTREAM_COUNTS if c >= size)


def api_params(p: SearchInput) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for field, key in FIELDS:
        v = getattr(p, field)
        if isinstance(v, str) and v.strip():
            out[key] = v.strip()
    if p.fulltext_only:
        out["fulltext"] = "1"
    out["count"] = upstream_count(p.size)
    out["start"] = p.start + 1
    out["format"] = "atom"
    return out


def parse_record_ref(s: str) -> Optional[str]:
    """'06924/0007511552' from an ID or an IRDB record URL, else None."""
    s = s.strip()
    m = _ITEM_ID.match(s) or _ITEM_URL.match(s)
    return f"{m.group(1)}/{m.group(2)}" if m else None

# ==============================================================================
# Shaping search records (Atom)
# ==============================================================================


def _s(v: Any) -> Optional[str]:
    if not isinstance(v, str):
        return None
    s = " ".join(v.split())
    return s or None


def _slot(text: str) -> str:
    """'ja' or 'en' by script, for values IRDB gives without a language."""
    return "en" if M.detect_script(text) == "latin" else "ja"


def _texts(el: ET.Element, tag: str) -> list[str]:
    return [t for t in (_s(e.text) for e in el.findall(tag)) if t]


def _year(date: Optional[str]) -> Optional[int]:
    m = re.match(r"(\d{4})", date or "")
    return int(m.group(1)) if m else None


def irdb_id_of(url: Optional[str]) -> Optional[str]:
    m = _ITEM_URL.match(url or "")
    return f"{m.group(1)}/{m.group(2)}" if m else None


def _pages(start: Optional[str], end: Optional[str]) -> Optional[str]:
    if start and end:
        return f"{start}-{end}"
    return start or end


def entry_item(entry: ET.Element, matched_in: str) -> dict:
    """One envelope item from one Atom <entry>."""
    link = entry.find(_ATOM + "link")
    url = _s(link.get("href")) if link is not None else None
    url = url or _s(entry.findtext(_ATOM + "id"))
    title = _s(entry.findtext(_ATOM + "title"))
    names = [n for n in (_s(a.findtext(_ATOM + "name")) for a in entry.findall(_ATOM + "author")) if n]
    authors = [{"ja": n, "en": None} if _slot(n) == "ja" else {"ja": None, "en": n} for n in names]
    jn_el = entry.find(_PRISM + "publicationName")
    journal = _s(jn_el.text) if jn_el is not None else None
    jlang = jn_el.get("lang") if jn_el is not None else None
    jslot = jlang if jlang in ("ja", "en") else (_slot(journal) if journal else None)
    pub_date = _s(entry.findtext(_PRISM + "publicationDate"))
    description = _s(entry.findtext(_ATOM + "content"))
    desc_cut = bool(description and len(description) > MAX_DESCRIPTION_CHARS)
    rid = irdb_id_of(url)
    extra = {
        "irdb_id": rid,
        "record_url": url,
        "source_uri": _s(entry.findtext(_ATOM + "URI")),
        "repository": _s(entry.findtext(_ATOM + "irname")),
        "authors_as_listed": names,
        "contributors": _texts(entry, _ATOM + "contributor"),
        "publishers": _texts(entry, _ATOM + "publisher"),
        "subjects": _texts(entry, _ATOM + "subject"),
        "language": _texts(entry, _ATOM + "language"),
        "journal": journal,
        "issn": _s(entry.findtext(_PRISM + "issn")),
        "volume": _s(entry.findtext(_PRISM + "volume")),
        "number": _s(entry.findtext(_PRISM + "number")),
        "starting_page": _s(entry.findtext(_PRISM + "startingPage")),
        "ending_page": _s(entry.findtext(_PRISM + "endingPage")),
        "publication_date": pub_date,
        "description": description[:MAX_DESCRIPTION_CHARS] if description else None,
        "description_truncated": desc_cut,
        "record_updated": _s(entry.findtext(_ATOM + "updated")),
    }
    return M.make_item(
        title_ja=title if title and _slot(title) == "ja" else None,
        title_en=title if title and _slot(title) == "en" else None,
        authors=authors,
        journal_ja=journal if jslot == "ja" else None,
        journal_en=journal if jslot == "en" else None,
        volume=extra["volume"], issue=extra["number"],
        pages=_pages(extra["starting_page"], extra["ending_page"]),
        year=_year(pub_date), issn=extra["issn"],
        url_ja=url,
        matched_in=matched_in,
        record_type="repository_item",
        holding_org=extra["repository"],
        extra=extra,
    )


def read_feed(resp: Optional[httpx.Response], diagnostics: list[dict]) -> Optional[ET.Element]:
    """The Atom <feed> of a 200, or None with the reason recorded."""
    if resp is None:
        return None
    if resp.status_code != 200:
        diagnostics.append(M.diag(
            "error", "HTTP_STATUS", f"IRDB answered {resp.status_code}.",
            "The query was not run; this is not a zero result."))
        return None
    try:
        root = ET.fromstring(resp.content)
    except ET.ParseError as exc:
        diagnostics.append(M.diag(
            "error", "UPSTREAM_LAYOUT_CHANGED",
            f"IRDB answered 200 with a body that is not XML ({exc}).",
            "IRDB may have changed its OpenSearch output; this is not a zero result. Report it."))
        return None
    if root.tag != _ATOM + "feed" or root.find(_OS + "totalResults") is None:
        diagnostics.append(M.diag(
            "error", "UPSTREAM_LAYOUT_CHANGED",
            f"IRDB answered with <{root.tag}> where an Atom feed with opensearch:totalResults was "
            "expected (format=atom).",
            "IRDB may have changed its OpenSearch output; this is not a zero result. Report it."))
        return None
    return root

# ==============================================================================
# Shaping a record page (HTML)
# ==============================================================================

_ROW = re.compile(r"<tr>\s*<th>([^<]+)</th>\s*<td>(.*?)</td>\s*</tr>", re.S)
_LABEL = re.compile(r'<span class="label-field[^"]*">([^<]*)</span>')
_HREF = re.compile(r'<a\b[^>]*href="([^"]+)"')
_ANCHOR = re.compile(r"<a\b.*?</a>", re.S)
_LI_TAG = re.compile(r"<li\b[^>]*>|</li>")
# A DOI as it ends inside a cell: stop at whitespace, a query or fragment, or markup.
_DOI = re.compile(r"(?<![\w.])(10\.\d{4,9}/[^\s?#\"'<>]+)")
_DOI_LABELS = ("DOI", "JaLC", "JaLC DOI", "Crossref", "CrossRef", "DataCite")


def _clean(fragment: str) -> str:
    return " ".join(_html.unescape(re.sub(r"<[^>]+>", " ", fragment)).split())


def pairs(fragment: str) -> list[list[Optional[str]]]:
    """[[label, value], ...] from a cell: each label span with the text up to the next one.

    Text before the first label comes with label None. Values are as the page
    shows them; a label with no text after it is kept with value None.
    """
    out: list[list[Optional[str]]] = []
    pos, label = 0, None
    for m in _LABEL.finditer(fragment):
        text = _clean(fragment[pos:m.start()]).strip(" ,")
        if text or label is not None:
            out.append([label, text or None])
        label, pos = _clean(m.group(1)) or None, m.end()
    text = _clean(fragment[pos:]).strip(" ,")
    if text or label is not None:
        out.append([label, text or None])
    return out


def top_lis(fragment: str) -> tuple[list[str], str]:
    """(the top-level <li> contents of a fragment, the fragment with them taken out).

    Depth is counted on <li> tags alone, so the stray <ul> the page leaves
    open in some cells does not matter.
    """
    segs: list[str] = []
    rest: list[str] = []
    depth, start, last = 0, 0, 0
    for m in _LI_TAG.finditer(fragment):
        if m.group(0) == "</li>":
            if depth == 1:
                segs.append(fragment[start:m.start()])
                last = m.end()
            depth = max(0, depth - 1)
        else:
            if depth == 0:
                rest.append(fragment[last:m.start()])
                start = m.end()
            depth += 1
    rest.append(fragment[last:] if depth == 0 else "")
    return segs, " ".join(rest)


def groups(fragment: str) -> list[list[list[Optional[str]]]]:
    """The cell as groups of [label, value] pairs, one group per innermost <li>.

    Text outside any <li> forms a group of its own, so nothing is lost; a
    cell with no list is one group.
    """
    segs, rest = top_lis(fragment)
    out: list[list[list[Optional[str]]]] = []
    outside = pairs(rest)
    if outside:
        out.append(outside)
    for seg in segs:
        if _LI_TAG.search(seg):
            out.extend(groups(seg))
        else:
            prs = pairs(seg)
            if prs:
                out.append(prs)
    return out


def page_fields(page: str) -> list[dict]:
    """Every row of the item table, in page order, a repeated label kept as its own row."""
    rows = []
    for th, td in _ROW.findall(page):
        rows.append({
            "label": _clean(th),
            "html": td,
            "text": _clean(td) or None,
            "groups": groups(td),
            "links": list(dict.fromkeys(_html.unescape(h) for h in _HREF.findall(td))),
        })
    return rows


def _first(prs: list, *labels: str) -> Optional[str]:
    return next((v for k, v in prs if k in labels and v), None)


def _flat(gs: list) -> list:
    return [p for g in gs for p in g]


def dois_from(identifier_pairs: list, links: list[str]) -> list[str]:
    """DOIs from values labelled as DOIs and from doi.org links only, trimmed."""
    found = []
    cands = [v for k, v in identifier_pairs if v and k in _DOI_LABELS]
    cands += [h for h in links if re.match(r"https?://(dx\.)?doi\.org/", h)]
    for c in cands:
        m = _DOI.search(c)
        if m:
            found.append(m.group(1).rstrip(".,;:)]}"))
    return list(dict.fromkeys(found))


def _person(prs: list) -> Optional[dict]:
    """One author from a creator's pairs: ja and en by label, script where unlabelled.

    A creator given only as a reading (ja-Kana) is reported under ja, as written.
    """
    ja = _first(prs, "ja")
    en = _first(prs, "en")
    for k, v in prs:
        if not v or k in ("ja", "en", "ja-Kana", "所属") or (k and k.startswith("ja-")):
            continue
        if k is None or k in ("name",):
            if _slot(v) == "ja":
                ja = ja or v
            else:
                en = en or v
    ja = ja or _first(prs, "ja-Kana")
    return {"ja": ja, "en": en} if ja or en else None


def record_item(rid: str, page: str) -> Optional[dict]:
    """One envelope item from an item page, or None if the page has no item table."""
    if "table-jpcoar__full" not in page:
        return None
    rows = page_fields(page)
    if not rows:
        return None

    def row(label):
        return next((r for r in rows if r["label"] == label),
                    {"label": label, "html": "", "text": None, "groups": [], "links": []})

    titles = _flat(row("タイトル")["groups"])
    title_ja = _first(titles, "ja")
    title_en = _first(titles, "en")
    title_ko = _first(titles, "ko")
    if not (title_ja or title_en or title_ko):
        other = next((v for _, v in titles if v), None)
        if other:
            title_ja, title_en = (other, None) if _slot(other) == "ja" else (None, other)
    creators = []
    segs, _ = top_lis(row("作成者")["html"])
    for seg in segs:
        prs = _flat(groups(seg))
        if prs:
            creators.append(prs)
    authors = [a for a in (_person(c) for c in creators) if a]
    journal = _flat(row("収録誌情報")["groups"])
    jid = row("資源識別子")
    idents = _flat(jid["groups"])
    dois = dois_from(idents + _flat(row("ID")["groups"]), jid["links"])
    dates = _flat(row("日付")["groups"])
    issued = _first(dates, "Issued")
    files = list(row("ファイル")["links"])
    source_uri = _first(idents, "URI")
    language = [v for _, v in _flat(row("言語")["groups"]) if v]
    subjects = [v for g in groups(_ANCHOR.sub(" ", row("主題")["html"]))
                for k, v in g if v and k in ("ja", "en", None)]
    extra = {
        "irdb_id": rid,
        "record_url": f"{BASE_URL}/{rid}",
        "source_uri": source_uri,
        "creators": creators,
        "resource_type": row("資源タイプ")["text"],
        "version": row("バージョン情報")["text"],
        "language": language,
        "dates": dates,
        "identifiers": idents,
        "dois": dois,
        "journal": journal,
        "publishers": [v for _, v in _flat(row("出版者")["groups"]) if v],
        "subjects": subjects,
        "rights": row("権利情報")["groups"],
        "files": files,
        "content_updated": row("コンテンツ更新日時")["text"],
        "fields": [{"label": r["label"], "groups": r["groups"], "links": r["links"]} for r in rows],
    }
    return M.make_item(
        title_ja=title_ja, title_en=title_en, title_ko=title_ko, authors=authors,
        journal_ja=_first(journal, "ja"), journal_en=_first(journal, "en"),
        volume=_first(journal, "巻"), issue=_first(journal, "号"),
        pages=_pages(_first(journal, "開始ページ"), _first(journal, "終了ページ")),
        year=_year(issued), doi=dois[0] if dois else None,
        issn=_first(journal, "ISSN", "PISSN", "EISSN"),
        url_ja=f"{BASE_URL}/{rid}",
        fulltext_url=files[0] if files else None,
        matched_in="identifier", record_type="repository_item",
        holding_org=None, extra=extra,
    )

# ==============================================================================
# Envelopes
# ==============================================================================


def _local_id(it: dict) -> Optional[str]:
    return _rids.prefixed("irdb:", _rids.extra_of(it).get("irdb_id"))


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


def _terms(p: SearchInput) -> str:
    return " ".join(getattr(p, f).strip() for f, _ in FIELDS
                    if isinstance(getattr(p, f), str) and getattr(p, f).strip())


def search_envelope(p: SearchInput, feed: Optional[ET.Element], diagnostics: list[dict]) -> dict:
    params = api_params(p)
    items: list[dict] = []
    total = 0
    if feed is not None:
        matched = "metadata_any_field" if p.query.strip() else "metadata_field"
        # cut to size first, so an unreadable entry never pulls a later one into the page
        entries = feed.findall(_ATOM + "entry")[:p.size]
        built: list[dict] = []
        bad = 0
        for e in entries:  # Elements, not dicts, so _rids.build_items does not apply
            try:
                built.append(entry_item(e, matched))
            except Exception:  # noqa: BLE001 - one bad entry must not cost the page
                bad += 1
        if bad:
            diagnostics.append(M.diag(
                "warning", "RECORD_UNREADABLE",
                f"{bad} record(s) on this page had an unexpected shape and were left out.",
                "Read them with irdb_get_record if they matter."))
        items = built
        raw_total = _s(feed.findtext(_OS + "totalResults"))
        if raw_total and raw_total.isdigit():
            total = int(raw_total)
        else:
            total = len(items)
            diagnostics.append(M.diag(
                "warning", "TOTAL_UNREPORTED",
                "IRDB's feed carried no usable opensearch:totalResults; the total given is the "
                "number of records on this page.", "Do not cite this total."))
        start_index = _s(feed.findtext(_OS + "startIndex"))
        if start_index and start_index.isdigit() and int(start_index) != p.start + 1:
            diagnostics.append(M.diag(
                "warning", "PAGING_MISMATCH",
                f"Asked for records from {p.start + 1}; IRDB says this page starts at {start_index}.",
                "Check result.start before citing positions."))
        if not items:
            if total and p.start >= total:
                diagnostics.append(M.diag(
                    "warning", "START_BEYOND_TOTAL",
                    f"start={p.start} is past the last of IRDB's {total:,} records.",
                    f"Ask again with a start below {total}."))
            elif not total:
                diagnostics.append(M.diag(
                    "info", "ZERO_RESULTS", "IRDB returned no records for these conditions.",
                    "A zero here is a zero in IRDB's index. Try other spellings or the Japanese "
                    "form, the query field rather than a single field, and CiNii Research."))
            elif not bad:
                diagnostics.append(M.diag(
                    "warning", "EMPTY_PAGE",
                    f"IRDB reports {total:,} records but returned none from start={p.start}.",
                    "This is not a zero result. Ask once more; if it repeats, report it."))
    env = M.build_envelope(
        server=SERVER_NAME, operation="search", input_terms=_terms(p),
        normalized=_terms(p), params=params,
        matching_mode="opensearch_metadata",
        total=total, start=p.start, items=items, diagnostics=diagnostics,
        attribution=ATTRIBUTION, coverage_note=COVERAGE_NOTE)
    env["endpoint"] = SEARCH_URL
    env["endpoint_provenance"] = PROVENANCE["search"]
    _fit(env, lambda kept: f"Ask again with start={p.start + kept}.")
    return env


def record_envelope(p: RecordInput, rid: Optional[str], resp: Optional[httpx.Response],
                    diagnostics: list[dict]) -> dict:
    items: list[dict] = []
    if rid is None:
        diagnostics.append(M.diag(
            "error", "BAD_IDENTIFIER", f"{p.record!r} is not an IRDB record URL or ID.",
            "Pass e.g. https://irdb.nii.ac.jp/06924/0007511552 or 06924/0007511552."))
    elif resp is not None:
        if resp.status_code == 404:
            diagnostics.append(M.diag(
                "warning", "NOT_FOUND", f"IRDB has no record {rid} (404).",
                "Check the ID against the url of an irdb_search hit."))
        elif resp.status_code != 200:
            diagnostics.append(M.diag(
                "error", "HTTP_STATUS", f"IRDB answered {resp.status_code} for record {rid}.",
                "The record was not read; do not treat it as absent."))
        else:
            item = record_item(rid, resp.text)
            if item is None:
                diagnostics.append(M.diag(
                    "error", "UPSTREAM_LAYOUT_CHANGED",
                    f"IRDB's page for {rid} answered 200 but carries no item table.",
                    "IRDB may have changed its page layout; do not treat the record as absent. Report it."))
            else:
                items.append(item)
    env = M.build_envelope(
        server=SERVER_NAME, operation="get_record", input_terms=p.record,
        normalized=rid or p.record.strip(), params={"record": rid} if rid else {},
        matching_mode="identifier_fetch", total=len(items), start=0, items=items,
        diagnostics=diagnostics, attribution=ATTRIBUTION, coverage_note=COVERAGE_NOTE)
    env["endpoint"] = f"{BASE_URL}/{rid}" if rid else BASE_URL
    env["endpoint_provenance"] = PROVENANCE["record"]
    return env

# ==============================================================================
# Tools
# ==============================================================================


@mcp.tool()
async def irdb_search(params: SearchInput) -> str:
    """Search IRDB (学術機関リポジトリデータベース), NII's index of Japan's
    institutional repositories: journal articles, departmental bulletin
    papers (紀要論文), theses, research reports and datasets.

    Conditions: words across all metadata (query), or one field each: title,
    author, subject keyword, journal, ISSN/NCID, publisher; optionally only
    records with a full-text file. Each hit gives the title, creators as IRDB
    lists them, journal, volume, number, pages, date, the repository holding
    it and links to the IRDB record and the repository's own page. One page
    per call, at most 100 records, requests spaced two seconds apart.
    """
    resp, diagnostics = await _get(SEARCH_URL, api_params(params))
    return _emit(search_envelope(params, read_feed(resp, diagnostics), diagnostics))


@mcp.tool()
async def irdb_get_record(params: RecordInput) -> str:
    """Read one IRDB record from its page: titles in each language,
    creators with readings, resource type, dates, identifiers (DOI, URI,
    JaLC), journal, rights, subjects and links to the repository's files.
    Takes the record URL an irdb_search hit gives, or its ID.
    """
    rid = parse_record_ref(params.record)
    if rid is None:
        return _emit(record_envelope(params, None, None, []))
    resp, diagnostics = await _get(f"{BASE_URL}/{rid}")
    return _emit(record_envelope(params, rid, resp, diagnostics))


def main() -> None:  # pragma: no cover
    mcp.run()


if __name__ == "__main__":  # pragma: no cover
    main()

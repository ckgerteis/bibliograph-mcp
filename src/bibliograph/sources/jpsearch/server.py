"""
Japan Search source (v0.1.0)
============================
Item search across ジャパンサーチ (Japan Search), the National Diet Library's
cross-sector portal over some 327 partner databases (archives, libraries,
museums, universities), through its documented 簡易Web API.

Japan Search holds METADATA. Each item names the partner database it came
from, the holder's own page (linkUrl), often a IIIF manifest (iiifUrl), and a
content-rights code (contentsRightsType) set by the partner. The partner's own
terms govern the content; this source reports the code and points to them.

## Provenance of this interface

Documented by Japan Search: 開発者向け簡易Web APIガイド,
https://jpsearch.go.jp/static/developer/webapi/ja.html (read 9 Dec 2026).

  GET /api/item/search/jps-cross   keyword, size (<=500), from; f-db, f-rights,
                                   f-type, f-contents, f-cm, f-tempo filters.
                                   Results reachable through from+size stop at
                                   2,000 (guide 4.2).
  GET /api/item/<item id>          one item: common, rdfindex, the partner's own
                                   record under "<db>-rdf:RDF".
  GET /api/database/<db id>        one partner database: name, record count,
                                   rights statements for metadata, thumbnails
                                   and content.

Behaviour probed live on 9 Dec 2026 from the jpsearch.go.jp origin, beyond the
guide: several keywords in one `keyword` value separated by a space are ANDed
(輿地 6,822; 輿地 清 2,313); repeated f-db values are ORed (ryukoku 8 +
ukansai 9 = 17), but repeated f-rights or f-type values are ANDed and return 0,
so this source takes one value of each; an unknown f-db id returns 0 records,
not an error; an unknown database id at /api/database/ answers 403
"permission-denied", not 404; an unknown item id answers 404 "not-found".

## Access position

The guide (1.4) says Japan Search limits request numbers without stating the
limit, may block a source of excessive requests, and asks for suitable
intervals between requests. Its site policy says metadata with no stated
conditions is CC0 and that each content item's own conditions take
precedence. This source therefore sends serial requests at least
MIN_REQUEST_INTERVAL seconds apart, returns at most MAX_RECORDS records per
call, never pages by itself and has no harvest tool.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from typing import Any, Literal, Optional
from urllib.parse import unquote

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

SERVER_NAME = "jpsearch"
M.register_server(SERVER_NAME, __version__)
SITE = "https://jpsearch.go.jp"
SEARCH_URL = f"{SITE}/api/item/search/jps-cross"
ITEM_URL = f"{SITE}/api/item/{{id}}"
DATABASE_URL = f"{SITE}/api/database/{{id}}"
ITEM_PAGE = f"{SITE}/item/{{id}}"
DATABASE_PAGE = f"{SITE}/database/{{id}}"
TIMEOUT = 45.0
USER_AGENT = (f"bibliograph-mcp jpsearch/{__version__} (interactive scholarly use; "
              "serial requests, no harvesting)")

MIN_REQUEST_INTERVAL = 2.0
BACKOFF_SECONDS = 15.0
MAX_RECORDS = 50
DEFAULT_RECORDS = 10
WINDOW_LIMIT = 2000          # guide 4.2: from + size cannot reach past 2,000
MAX_RESPONSE_CHARS = 20_000  # of compact JSON
DESCRIPTION_CHARS = 400

PROVENANCE = {
    "search": "documented 簡易Web API (guide read 2026-12-09); filter behaviour probed 2026-12-09",
    "item": "documented 簡易Web API, アイテム参照API (guide 2.1); verified 2026-12-09",
    "database": "documented 簡易Web API, 連携データベース参照API (guide 2.2); verified 2026-12-09",
}

ATTRIBUTION = (
    "Metadata via ジャパンサーチ Japan Search (National Diet Library), from the partner "
    "database each item names. Japan Search metadata without stated conditions is "
    "CC0; each item's content is governed by the holder's own conditions, which take "
    "precedence (Japan Search site policy)."
)

COVERAGE_NOTE = (
    "Japan Search aggregates what its partner databases have registered, not every "
    "Japanese holding: absence here is absence from those registrations. Several "
    "major image repositories are not partners (Kyoto University RMDA, Waseda "
    "Kotenseki Sōgō Database, Tenri, Tōyō Bunko, the Imperial Household Agency "
    "Shoryōbu and JACAR were not found among the 327 databases on 9 Dec 2026); use "
    "iiif_probe on their manifests directly. contentsRightsType is the partner's "
    "code for the item; read the holder's page (url_ja) before relying on it. "
    "Japan Search asks for spaced requests and states no numeric limit; this source "
    "sends serial requests and never pages by itself."
)

# Rights codes, from the guide's table 3.2.2.1 (common.contentsRightsType). The
# Japanese label is Japan Search's; the English is a gloss. edu, noncom and com
# are groupings, not item codes: on 9 Dec 2026 nine PDM items were also counted
# under each of them.
RIGHTS_CODES: dict[str, tuple[str, str]] = {
    "edu": ("教育利用", "educational use permitted (grouping)"),
    "noncom": ("非商用利用", "non-commercial use permitted (grouping)"),
    "com": ("商用利用", "commercial use permitted (grouping)"),
    "cc0": ("CC0", "CC0"),
    "pdm": ("PDM", "Public Domain Mark"),
    "ccby": ("CC BY（表示）", "CC BY"),
    "ccbysa": ("CC BY-SA（表示—継承）", "CC BY-SA"),
    "ccbynd": ("CC BY-ND（表示—改変禁止）", "CC BY-ND"),
    "ccbync": ("CC BY-NC（表示—非営利）", "CC BY-NC"),
    "ccbyncsa": ("CC BY-NC-SA（表示—非営利—継承）", "CC BY-NC-SA"),
    "ccbyncnd": ("CC BY-NC-ND（表示—非営利—改変禁止）", "CC BY-NC-ND"),
    "incr": ("著作権あり", "In Copyright"),
    "incr_edu": ("著作権あり-教育目的の利用可", "In Copyright, educational use permitted"),
    "nocr_cont": ("著作権なし-契約による制限あり", "No Copyright, contractual restrictions"),
    "nocr_other": ("著作権なし-他の法的制限あり", "No Copyright, other known legal restrictions"),
    "uneval": ("著作権未評価", "Copyright not evaluated"),
    "undet": ("著作権未決定-裁定制度利用著作物", "Copyright undetermined (ruling-system work)"),
    "others": ("該当なし", "none of the above; see the holder's terms"),
}

ITEM_TYPES = ("book", "map", "periodical", "ancdoc", "docs", "media", "ematerial",
              "archeology", "article", "natural", "offdoc", "paint", "dataset", "photo",
              "other", "poster", "exhibition", "game", "anime", "video", "postcard",
              "recording", "mediaart", "broadcast", "arts", "ceramic", "movie", "craft",
              "org", "performance", "site", "sculpture", "architecture")
ERAS = ("ancient", "asuka", "nara", "heian", "kamakura", "muromachi", "aduchi", "edo",
        "meiji", "taisyo", "showa", "heisei", "reiwa")
FACET_KEYS = ("rights", "contents", "type", "db", "cm", "tempo")

# Presets agreed with the project on 9 Dec 2026. Every id was checked live at
# /api/database/<id> that day; names and record counts are as it reported them.
PRESETS: dict[str, dict[str, Any]] = {
    "rare_books_maps": {
        "description": "University and research-institute rare-book and map image "
                       "databases, most with IIIF.",
        "databases": {
            "ryukoku": "龍谷大学図書館 貴重資料画像データベース「龍谷蔵」",
            "ukansai": "関西大学デジタルアーカイブ",
            "ukobe_s": "神戸大学附属図書館デジタルアーカイブ貴重書・特殊コレクション",
            "utokyo_da": "東京大学デジタルアーカイブポータル",
            "kyudai": "九大コレクション",
            "THERS_da": "東海国立大学機構学術デジタルアーカイブ",
            "keioobjecthub": "Keio Object Hub",
            "hiroshima_u_7540": "広島大学図書館デジタルアーカイブ",
            "shimane_u": "島根大学附属図書館デジタルアーカイブ",
            "meiji_u": "明治大学デジタルアーカイブ",
            "doshisha": "同志社大学デジタルコレクション",
            "uryukyu": "琉球・沖縄関係貴重資料デジタルアーカイブ",
            "utokushima": "徳島大学附属図書館貴重資料高精細デジタルアーカイブ",
            "arc_books": "ARC古典籍ポータルデータベース",
            "ARC_maps": "ARC地図ポータルデータベース",
            "kochizu_collection": "古地図コレクション",
            "kaizuArchive": "海図アーカイブ",
        },
    },
    "modern_japan": {
        "description": "Modern and contemporary Japan: the National Archives, Kobe's "
                       "newspaper clippings, Shōwakan, the Hiroshima Peace Memorial "
                       "Museum, Minamata, company histories and modern textbooks.",
        "databases": {
            "najda": "国立公文書館デジタルアーカイブ",
            "ukobe": "神戸大学附属図書館デジタルアーカイブ新聞記事文庫",
            "Showa_book": "昭和館デジタルアーカイブ：図書目録",
            "Showa_magazine": "昭和館デジタルアーカイブ：雑誌目録",
            "Showa_photo": "昭和館デジタルアーカイブ：写真",
            "Showa_record": "昭和館デジタルアーカイブ：SPレコード",
            "Showa_dmagazine": "昭和館デジタルアーカイブ：雑誌",
            "Showa_video": "昭和館デジタルアーカイブ：映像",
            "Showa_map": "昭和館デジタルアーカイブ：地図目録",
            "Showa_chart": "昭和館デジタルアーカイブ：海図目録",
            "Showa_dbook": "昭和館デジタルアーカイブ：図書",
            "Showa_other": "昭和館デジタルアーカイブ：その他",
            "Showa_OH": "昭和館デジタルアーカイブ：オーラルヒストリー",
            "hpmm_magazine": "広島平和記念資料館平和データベース（雑誌）",
            "hpmm_book": "広島平和記念資料館平和データベース（図書）",
            "hpmm_abomb": "広島平和記念資料館平和データベース（被爆資料）",
            "hpmm_abombdrawing": "広島平和記念資料館平和データベース（原爆の絵）",
            "hpmm_photo": "広島平和記念資料館平和データベース（写真）",
            "hpmm_audio": "広島平和記念資料館平和データベース（音楽・音声）",
            "hpmm_movie": "広島平和記念資料館平和データベース（動画）",
            "hpmm_testimony": "広島平和記念資料館平和データベース（被爆者証言ビデオ）",
            "hpmm_art": "広島平和記念資料館平和データベース（美術品）",
            "hpmm_sc": "広島平和記念資料館平和データベース（特別コレクション）",
            "minamata": "水俣学アーカイブ",
            "sf004": "渋沢社史データベース",
            "nier_mode": "教育図書館近代教科書デジタルアーカイブ",
        },
    },
    "reference": {
        "description": "Catalogues and reference works from NIJL: the union catalogue "
                       "of pre-modern books, Koji ruien and Meiji publishers' "
                       "advertisements.",
        "databases": {
            "nij16": "日本古典籍総合目録",
            "nij19": "古事類苑",
            "nij11": "近代文献情報（明治期出版広告）",
        },
    },
}

KNOWN_DATABASES: dict[str, str] = {k: v for p in PRESETS.values() for k, v in p["databases"].items()}

_ITEM_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.\-]*-[^\s/?#]+$")
_DB_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.\-]*$")

# ==============================================================================
# Transport — serial, interval-held, no auto-pagination
# ==============================================================================

_lock = asyncio.Lock()
_last_request_at = 0.0


async def _get(url: str, params: Any = None) -> tuple[Optional[httpx.Response], list[dict]]:
    """One serial GET with the interval held. Returns (response, diagnostics).

    Any status is returned to the caller, which knows what a 403 or 404 means
    for its endpoint; only transport failures and 429 are handled here.
    """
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
                if resp.status_code == 429:
                    diagnostics.append(M.diag(
                        "warning", "RATE_LIMITED",
                        f"Japan Search answered 429; backed off {BACKOFF_SECONDS:.0f}s and retried once.",
                        "Stop querying Japan Search for some minutes; it may block a "
                        "source of excessive requests (guide 1.4)."))
                    await asyncio.sleep(BACKOFF_SECONDS)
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
                "Check that this machine can reach jpsearch.go.jp. The cloud sandbox "
                "cannot; the Windows install and the desktop browser can (9 Dec 2026)."))
            return None, diagnostics
        finally:
            _last_request_at = time.monotonic()
    if resp.status_code == 429:
        diagnostics.append(M.diag(
            "error", "RATE_LIMITED", "Japan Search answered 429 twice.",
            "The query was not run; this is not a zero result."))
        return None, diagnostics
    return resp, diagnostics


def _json(resp: httpx.Response, diagnostics: list[dict]) -> Optional[Any]:
    try:
        return resp.json()
    except ValueError:
        diagnostics.append(M.diag(
            "error", "API_ERROR",
            f"Japan Search answered {resp.status_code} with a body that is not JSON.",
            "Report it; this is not a zero result."))
        return None

# ==============================================================================
# Shaping an item
# ==============================================================================


def _d(x: Any) -> dict:
    return x if isinstance(x, dict) else {}


def _l(x: Any) -> list:
    if isinstance(x, list):
        return x
    return [x] if isinstance(x, (str, int, float)) and not isinstance(x, bool) else []


def _strs(x: Any) -> list[str]:
    return [str(v).strip() for v in _l(x) if str(v).strip()]


def _slot(text: str) -> str:
    script = M.detect_script(text)
    if script == "latin":
        return "en"
    if script in ("hangul", "han_hangul"):
        return "ko"
    return "ja"


def _rdf(rec: dict) -> dict:
    """The partner's own record: the one top-level key ending '-rdf:RDF'."""
    for k, v in rec.items():
        if isinstance(k, str) and k.endswith("rdf:RDF") and isinstance(v, dict):
            return v
    return {}


def _romanized(yomi: Optional[str]) -> Optional[str]:
    """The Latin part of a titleYomi such as 'コンイツ … ノ ズ／Konitsu kyōri …'.

    Only what the holder supplied is passed on; nothing is transliterated here.
    """
    if not isinstance(yomi, str):
        return None
    for part in re.split(r"[／/]", yomi):
        part = part.strip()
        if part and M.detect_script(part) == "latin":
            return part
    return None


def rights_entry(code: Optional[str]) -> dict:
    if not code:
        return {"code": None, "label_ja": None, "gloss_en": None}
    ja, en = RIGHTS_CODES.get(code, (None, None))
    return {"code": code, "label_ja": ja, "gloss_en": en}


def item_from_record(rec: dict, full: bool = False) -> dict:
    """One envelope item from one Japan Search item record (search hit or item API)."""
    c = _d(rec.get("common"))
    rid = str(rec.get("id") or c.get("id") or "")
    db = c.get("database") if isinstance(c.get("database"), str) else None
    title = c.get("title") if isinstance(c.get("title"), str) else None
    t: dict[str, Optional[str]] = {"ja": None, "en": None, "ko": None}
    if title and title.strip():
        t[_slot(title)] = title.strip()
    if isinstance(c.get("titleEn"), str) and c["titleEn"].strip():
        t["en"] = t["en"] or c["titleEn"].strip()
    rdf = _rdf(rec)
    admin_url = rdf.get("dcndl:BibAdminResource_rdf:about-u")
    bib = _d(rdf.get("dcndl:BibResource"))
    descriptions = _strs(bib.get("dcterms:description-s"))
    desc = c.get("description") if isinstance(c.get("description"), str) else None
    cut = False
    if desc and not full and len(desc) > DESCRIPTION_CHARS:
        desc, cut = desc[:DESCRIPTION_CHARS], True
    authors = [{"ja": n, "en": None} if _slot(n) != "en" else {"ja": None, "en": n}
               for n in _strs(c.get("contributor"))]
    extra: dict[str, Any] = {
        "jpsearch_id": rid,
        "jpsearch_url": ITEM_PAGE.format(id=rid) if rid else None,
        "database": db,
        "database_name": KNOWN_DATABASES.get(db or ""),
        "provider": c.get("provider"),
        "holder_url": c.get("linkUrl") if isinstance(c.get("linkUrl"), str) else None,
        "iiif_manifest": c.get("iiifUrl") if isinstance(c.get("iiifUrl"), str) else None,
        "contents_url": _strs(c.get("contentsUrl")),
        "thumbnail_url": _strs(c.get("thumbnailUrl")),
        "contents_type": c.get("contentsType"),
        "contents_access": _strs(c.get("contentsAccess")),
        "rights": rights_entry(c.get("contentsRightsType") if isinstance(c.get("contentsRightsType"), str) else None),
        "temporal": _strs(c.get("temporal")),
        "location": _strs(c.get("location")),
        "category": _strs(c.get("category")),
        "title_yomi": c.get("titleYomi") if isinstance(c.get("titleYomi"), str) else None,
        "description": desc,
        "description_truncated": cut,
        "source_descriptions": descriptions,
        "extent": _strs(bib.get("dcterms:extent-s")),
        "edition": bib.get("dcndl:edition-s") if isinstance(bib.get("dcndl:edition-s"), str) else None,
        "ndlsearch_url": admin_url if isinstance(admin_url, str) else None,
        "normalised_index": {k: _strs(v) for k, v in _d(rec.get("rdfindex")).items()},
    }
    if full:
        extra["source_record"] = rdf
    return M.make_item(
        title_ja=t["ja"], title_en=t["en"], title_ko=t["ko"],
        title_romanized=_romanized(extra["title_yomi"]),
        authors=authors,
        url_ja=extra["holder_url"] or extra["jpsearch_url"],
        fulltext_url=extra["iiif_manifest"],
        matched_in="metadata_common_fields" if not full else "identifier",
        record_type=(_strs(_d(rec.get("rdfindex")).get("type")) or _strs(c.get("category")) or ["unknown"])[0],
        holding_org=extra["database_name"] or db,
        extra=extra,
    )


def facets_from(payload: dict) -> dict:
    """Japan Search's facets as {key: {buckets, other_count}}; codes are the labels."""
    out: dict[str, dict] = {}
    for f in payload.get("facets") if isinstance(payload.get("facets"), list) else []:
        if not isinstance(f, dict) or f.get("key") not in FACET_KEYS:
            continue
        counts = _d(f.get("counts"))
        out[f["key"]] = {
            "buckets": [{"label": str(k), "count": v if isinstance(v, int) and not isinstance(v, bool) else None}
                        for k, v in counts.items()],
            "other_count": None,
        }
    return out


def _local_id(it: dict) -> Optional[str]:
    return _rids.prefixed("jpsearch:", _rids.extra_of(it).get("jpsearch_id"))


def _emit(env: dict, local_id=_local_id) -> str:
    return json.dumps(json.loads(M.emit(_rids.finish(env, local_id))),
                      ensure_ascii=False, separators=(",", ":"))

# ==============================================================================
# Inputs
# ==============================================================================

try:
    mcp = _MCPServer("jpsearch", version=__version__)
except TypeError:  # mcp SDK 1.x
    mcp = _MCPServer("jpsearch")

PresetName = Literal["rare_books_maps", "modern_japan", "reference"]


class SearchInput(BaseModel):
    """Search Japan Search items."""
    model_config = ConfigDict(extra="forbid")

    query: str = Field("", description=(
        "Search terms, matched against Japan Search's common fields. Terms separated "
        "by a space are ANDed. Search in Japanese first: titles are in the holder's "
        "language. May be empty only when databases or a preset is given."))
    preset: Optional[PresetName] = Field(None, description=(
        "A named set of partner databases: 'rare_books_maps' (17 university and "
        "institute image databases), 'modern_japan' (26: National Archives, Kobe "
        "clippings, Shōwakan, Hiroshima Peace Memorial Museum, Minamata, Shibusawa "
        "company histories, NIER textbooks), 'reference' (3 NIJL catalogues). "
        "jpsearch_presets lists them."))
    databases: Optional[list[str]] = Field(None, max_length=60, description=(
        "Partner database ids (e.g. 'ryukoku', 'ukansai', 'najda'); ORed together "
        "and with the preset. An unknown id silently matches nothing; check one "
        "with jpsearch_database."))
    iiif_only: bool = Field(False, description="Only items that carry a IIIF manifest.")
    rights: Optional[str] = Field(None, description=(
        "One content-rights code: pdm, cc0, ccby, ccbysa, ccbync, ccbyncsa, ccbynd, "
        "ccbyncnd, incr, incr_edu, nocr_cont, nocr_other, uneval, undet, others; or a "
        "grouping: com (commercial use permitted), noncom, edu. One value only: "
        "Japan Search ANDs repeated rights filters (probed 9 Dec 2026)."))
    item_type: Optional[str] = Field(None, description=(
        "One Japan Search type code, e.g. 'map', 'ancdoc' (古書・古文書), 'book', "
        "'photo', 'offdoc' (公文書), 'periodical', 'poster', 'postcard'. One value only."))
    era: Optional[str] = Field(None, description=(
        "One period code: ancient, asuka, nara, heian, kamakura, muromachi, aduchi, "
        "edo, meiji, taisyo, showa, heisei, reiwa."))
    size: int = Field(DEFAULT_RECORDS, ge=1, le=MAX_RECORDS, description=(
        f"Records to return, default {DEFAULT_RECORDS}, at most {MAX_RECORDS}. Read "
        "the facets first."))
    start: int = Field(0, ge=0, description=(
        f"Offset of the first record. Japan Search serves no record past "
        f"{WINDOW_LIMIT:,} by offset; narrow the query instead."))

    @model_validator(mode="after")
    def _check(self):
        if not self.query.strip() and not (self.preset or self.databases):
            raise ValueError("give a query, or restrict an empty query to databases or a preset")
        if self.start + self.size > WINDOW_LIMIT:
            raise ValueError(f"start + size may not exceed {WINDOW_LIMIT}: Japan Search serves "
                             "no record past that by offset; narrow the query")
        if self.rights is not None and self.rights not in RIGHTS_CODES:
            raise ValueError(f"unknown rights code {self.rights!r}; one of {', '.join(RIGHTS_CODES)}")
        if self.item_type is not None and self.item_type not in ITEM_TYPES:
            raise ValueError(f"unknown item_type {self.item_type!r}; one of {', '.join(ITEM_TYPES)}")
        if self.era is not None and self.era not in ERAS:
            raise ValueError(f"unknown era {self.era!r}; one of {', '.join(ERAS)}")
        for d in self.databases or []:
            if not _DB_ID.match(d):
                raise ValueError(f"{d!r} is not a database id")
        return self

    def database_ids(self) -> list[str]:
        ids = list(PRESETS[self.preset]["databases"]) if self.preset else []
        for d in self.databases or []:
            if d not in ids:
                ids.append(d)
        return ids


class ItemInput(BaseModel):
    """Fetch one Japan Search item."""
    model_config = ConfigDict(extra="forbid")

    item: str = Field(..., min_length=3, description=(
        "A Japan Search item id (e.g. 'ryukoku-R100000135_I000000494_00') or its page "
        "URL ('https://jpsearch.go.jp/item/<id>')."))


class DatabaseInput(BaseModel):
    """Describe one partner database."""
    model_config = ConfigDict(extra="forbid")

    database: str = Field(..., min_length=1, pattern=r"^[A-Za-z0-9][A-Za-z0-9_.\-]*$",
                          description="A partner database id, e.g. 'ryukoku', 'najda', 'kochizu_collection'.")


def search_params(p: SearchInput) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    if p.query.strip():
        out.append(("keyword", p.query.strip()))
    out += [("size", str(p.size)), ("from", str(p.start))]
    out += [("f-db", d) for d in p.database_ids()]
    if p.iiif_only:
        out.append(("f-contents", "iiif"))
    if p.rights:
        out.append(("f-rights", p.rights))
    if p.item_type:
        out.append(("f-type", p.item_type))
    if p.era:
        out.append(("f-tempo", p.era))
    return out


def _receipt_params(pairs: list[tuple[str, str]]) -> dict:
    d: dict[str, Any] = {}
    for k, v in pairs:
        d[k] = (d[k] if isinstance(d[k], list) else [d[k]]) + [v] if k in d else v
    return d


def parse_item_id(s: str) -> Optional[str]:
    s = s.strip()
    m = re.fullmatch(r"https?://jpsearch\.go\.jp/(?:en/)?item/([^?#\s]+?)(?:\.json)?/?(?:[?#].*)?", s)
    if m:
        s = unquote(m.group(1))
    return s if _ITEM_ID.match(s) else None

# ==============================================================================
# Envelopes
# ==============================================================================


def search_envelope(p: SearchInput, payload: Any, diagnostics: list[dict]) -> dict:
    pairs = search_params(p)
    items: list[dict] = []
    total = 0
    facets: dict = {}
    if payload is not None and not (isinstance(payload, dict) and isinstance(payload.get("list"), list)):
        diagnostics.append(M.diag(
            "error", "API_ERROR", "Japan Search answered with a body that has no result list.",
            "Report the query; this is not a zero result."))
        payload = None
    if payload is not None:
        items, bad = _rids.build_items(payload["list"], item_from_record)
        if bad:
            diagnostics.append(M.diag(
                "warning", "RECORD_UNREADABLE", f"{bad} record(s) on this page had an unexpected shape and were left out.",
                "Fetch them with jpsearch_get_item if they matter."))
        facets = facets_from(payload)
        hit = payload.get("hit")
        if isinstance(hit, int) and not isinstance(hit, bool):
            total = hit
        else:
            total = len(items)
            diagnostics.append(M.diag(
                "warning", "TOTAL_UNREPORTED",
                "Japan Search's response carried no usable hit count; the total given is "
                "the number of records on this page.", "Do not cite this total."))
        dbs = p.database_ids()
        if total == 0 and not items:
            diagnostics.append(M.diag(
                "info", "ZERO_RESULTS",
                "Japan Search returned no items for this query and filter set.",
                "A zero here is a zero across its partner registrations. An unknown "
                "database id also returns zero rather than an error: check ids with "
                "jpsearch_database." if dbs else
                "A zero here is a zero across its partner registrations, not across Japanese holdings."))
        elif dbs and "db" in facets:
            seen = {b["label"] for b in facets["db"]["buckets"] if b.get("count")}
            silent = [d for d in dbs if d not in seen]
            if silent:
                diagnostics.append(M.diag(
                    "info", "DATABASE_NO_HITS",
                    f"{len(silent)} of the {len(dbs)} databases asked for returned nothing for "
                    f"this query: {', '.join(silent[:30])}{' …' if len(silent) > 30 else ''}.",
                    "Either they hold nothing matching or the id is wrong; jpsearch_database "
                    "tells the two apart."))
        if total > WINDOW_LIMIT:
            diagnostics.append(M.diag(
                "info", "WINDOW_LIMITED",
                f"{total:,} items match, but Japan Search serves only the first {WINDOW_LIMIT:,} by offset.",
                "Narrow by database, type, era or rights rather than paging."))
        if items:
            diagnostics.append(M.diag(
                "info", "RIGHTS_ARE_PARTNER_CODES",
                "extra.rights is the partner's contentsRightsType code for each item. "
                "Rights facet counts overlap: com, noncom and edu are groupings that "
                "also count PDM, CC0 and CC BY items.",
                "Confirm reuse terms on the holder's page (url_ja) and with "
                "jpsearch_database before citing an image as free to use."))
    env = M.build_envelope(
        server=SERVER_NAME, operation="search_items",
        input_terms=p.query, normalized=p.query.strip(),
        params=_receipt_params(pairs), matching_mode="metadata_conjunction",
        total=total, start=p.start, items=items,
        diagnostics=diagnostics, attribution=ATTRIBUTION, coverage_note=COVERAGE_NOTE,
    )
    env["endpoint"] = SEARCH_URL
    env["endpoint_provenance"] = PROVENANCE["search"]
    env["facets"] = facets
    _fit(env, p)
    return env


def _fit(env: dict, p: SearchInput) -> None:
    def size() -> int:
        return len(json.dumps(env, ensure_ascii=False, separators=(",", ":"), default=str))
    items = env.get("items") or []
    asked = len(items)
    while len(items) > 1 and size() > MAX_RESPONSE_CHARS:
        items.pop()
    if len(items) < asked:
        kept = len(items)
        env["result"]["returned"] = kept
        env["diagnostics"].append(M.diag(
            "warning", "RECORDS_TRIMMED",
            f"Returned {kept} of the {asked} records on this page: the full page would not fit in one "
            f"tool call (limit {MAX_RESPONSE_CHARS:,} characters). Records {p.start + kept + 1} to "
            f"{p.start + asked} were left out, not missing.",
            f"Ask again with start={p.start + kept}."))


def item_envelope(raw: str, item_id: Optional[str], resp: Optional[httpx.Response],
                  diagnostics: list[dict]) -> dict:
    items: list[dict] = []
    if item_id is None:
        diagnostics.append(M.diag(
            "error", "BAD_IDENTIFIER", f"{raw!r} is not a Japan Search item id or item URL.",
            "Pass e.g. 'ryukoku-R100000135_I000000494_00' or https://jpsearch.go.jp/item/<id>."))
    elif resp is not None:
        if resp.status_code == 404:
            diagnostics.append(M.diag(
                "warning", "NOT_FOUND", f"Japan Search has no item {item_id}.",
                "Check the id; a withdrawn item answers the same way."))
        elif resp.status_code == 403:
            diagnostics.append(M.diag(
                "warning", "API_NOT_PERMITTED",
                f"Japan Search refused item {item_id} (403). The API serves only partners that "
                "permit API access (guide 1.2), so the item may exist and be viewable on the site.",
                f"Open {ITEM_PAGE.format(id=item_id)} in a browser."))
        elif resp.status_code != 200:
            diagnostics.append(M.diag(
                "error", "HTTP_STATUS", f"Japan Search answered {resp.status_code}.",
                "Report the status; it says nothing about whether the item exists."))
        else:
            rec = _json(resp, diagnostics)
            if isinstance(rec, dict) and (rec.get("common") or rec.get("id")):
                try:
                    items.append(item_from_record(rec, full=True))
                except Exception as exc:  # noqa: BLE001
                    diagnostics.append(M.diag(
                        "error", "API_ERROR", f"The item record had an unexpected shape ({type(exc).__name__}).",
                        "Report the id; do not treat it as absent."))
            elif rec is not None:
                diagnostics.append(M.diag(
                    "error", "API_ERROR", "The item response carried no item.", "Report the id."))
    env = M.build_envelope(
        server=SERVER_NAME, operation="get_item", input_terms=raw,
        normalized=item_id or raw.strip(), params={"id": item_id} if item_id else {},
        matching_mode="identifier_fetch", total=len(items), start=0, items=items,
        diagnostics=diagnostics, attribution=ATTRIBUTION, coverage_note=COVERAGE_NOTE)
    env["endpoint"] = ITEM_URL.format(id=item_id) if item_id else SITE + "/api/item/"
    env["endpoint_provenance"] = PROVENANCE["item"]
    return env


_HREF = re.compile(r'<a\s[^>]*href="([^"]+)"[^>]*>(.*?)</a>', re.I | re.S)
_TAG = re.compile(r"<[^>]+>")


def statement(v: Any) -> Optional[dict]:
    """A Japan Search rights statement ({ja, en} of HTML) as text and links."""
    if not isinstance(v, dict) or not v:
        return None
    out: dict[str, Any] = {}
    for lang in ("ja", "en"):
        s = v.get(lang)
        if isinstance(s, str) and s.strip():
            out[lang] = _TAG.sub("", s).strip()
            links = [u for u, _ in _HREF.findall(s)]
            if links:
                out[f"{lang}_links"] = links
    return out or None


def database_envelope(db: str, resp: Optional[httpx.Response], diagnostics: list[dict]) -> dict:
    items: list[dict] = []
    if resp is not None:
        if resp.status_code == 403:
            diagnostics.append(M.diag(
                "warning", "NOT_FOUND",
                f"Japan Search answered 403 for database {db!r}. It answers 403, not 404, for "
                "an id it does not know (probed 9 Dec 2026), and also for a partner that does "
                "not permit API access.",
                f"Check the id on {DATABASE_PAGE.format(id=db)}; database ids are case-sensitive."))
        elif resp.status_code != 200:
            diagnostics.append(M.diag(
                "error", "HTTP_STATUS", f"Japan Search answered {resp.status_code}.",
                "Report the status."))
        else:
            j = _json(resp, diagnostics)
            if isinstance(j, dict) and j.get("id"):
                name = _d(j.get("name"))
                desc = _d(j.get("description"))
                code = j.get("contentsRightsType") if isinstance(j.get("contentsRightsType"), str) else None
                extra = {
                    "database": j.get("id"),
                    "record_count": j.get("recordCount"),
                    "name_yomi": name.get("yomi"),
                    "description_ja": desc.get("ja"),
                    "description_en": desc.get("en"),
                    "site_url": j.get("url"),
                    "jpsearch_url": DATABASE_PAGE.format(id=j.get("id")),
                    "category": _strs(j.get("category")),
                    "api_type": j.get("apiType"),
                    "contents_access": j.get("contentsAccess"),
                    "contents_type": j.get("contentsType"),
                    "contents_rights": rights_entry(code) if code != "various" else
                        {"code": "various", "label_ja": None, "gloss_en": "varies by item"},
                    "contents_rights_statement": statement(j.get("contentsRights")),
                    "metadata_rights_statement": statement(j.get("metadataRights")),
                    "thumbnail_rights_statement": statement(j.get("thumbnailRights")),
                    "provider": j.get("provider"),
                    "owner_org": _d(j.get("permission")).get("ownerOrg"),
                    "last_data_updated_ms": j.get("lastDataUpdated"),
                    "in_presets": [k for k, p in PRESETS.items() if j.get("id") in p["databases"]],
                }
                items.append(M.make_item(
                    title_ja=name.get("ja"), title_en=name.get("en"),
                    url_ja=j.get("url") if isinstance(j.get("url"), str) else None,
                    url_en=DATABASE_PAGE.format(id=j.get("id")),
                    matched_in="identifier", record_type="database",
                    holding_org=name.get("ja"), extra=extra))
                if j.get("apiType") not in (None, "ok"):
                    diagnostics.append(M.diag(
                        "warning", "API_NOT_PERMITTED",
                        f"This partner's apiType is {j.get('apiType')!r}: its items may not be "
                        "served by the API.", "Search it on the Japan Search site."))
            elif j is not None:
                diagnostics.append(M.diag("error", "API_ERROR", "The database response carried no id.",
                                          "Report the id."))
    env = M.build_envelope(
        server=SERVER_NAME, operation="get_database", input_terms=db, normalized=db,
        params={"id": db}, matching_mode="identifier_fetch", total=len(items), start=0,
        items=items, diagnostics=diagnostics, attribution=ATTRIBUTION, coverage_note=COVERAGE_NOTE)
    env["endpoint"] = DATABASE_URL.format(id=db)
    env["endpoint_provenance"] = PROVENANCE["database"]
    return env


def presets_envelope() -> dict:
    items = [M.make_item(
        title_en=name, matched_in="identifier", record_type="preset",
        extra={"preset": name, "description": p["description"],
               "databases": [{"id": k, "name": v} for k, v in p["databases"].items()]})
        for name, p in PRESETS.items()]
    env = M.build_envelope(
        server=SERVER_NAME, operation="list_presets", input_terms="", normalized="",
        params={}, matching_mode="local_table", total=len(items), start=0, items=items,
        diagnostics=[M.diag("info", "OK",
                            "Presets are this source's own lists; every database id was checked "
                            "live at /api/database/ on 9 Dec 2026.", None)],
        attribution=ATTRIBUTION, coverage_note=COVERAGE_NOTE)
    return env

# ==============================================================================
# Tools
# ==============================================================================


@mcp.tool()
async def jpsearch_search(params: SearchInput) -> str:
    """Search ジャパンサーチ (Japan Search), the National Diet Library's portal over
    some 327 partner databases of libraries, archives, museums and universities.

    Returns items with the partner database, the holder's own page, the IIIF
    manifest where there is one, the partner's content-rights code, period and
    place, plus facet counts by rights, content, type, database, field and era.

    Narrow by preset ('rare_books_maps', 'modern_japan', 'reference'), by
    database ids, to IIIF-bearing items, and by one rights code, one type and
    one era. Pass an item's iiif_manifest to iiif_probe to see what resolution
    the holder actually serves. One page per call, at most 50 items, requests
    spaced two seconds apart: for questions, not for harvesting.
    """
    pairs = search_params(params)
    resp, diagnostics = await _get(SEARCH_URL, pairs)
    payload = None
    if resp is not None:
        if resp.status_code == 200:
            payload = _json(resp, diagnostics)
        else:
            diagnostics.append(M.diag(
                "error", "HTTP_STATUS", f"Japan Search answered {resp.status_code}.",
                "The query was not run; this is not a zero result."))
    return _emit(search_envelope(params, payload, diagnostics))


@mcp.tool()
async def jpsearch_get_item(params: ItemInput) -> str:
    """Fetch one Japan Search item in full, by id or item page URL: common
    fields, the normalised period and place index, and the partner's own
    record (call numbers, extent and notes often live there)."""
    item_id = parse_item_id(params.item)
    if item_id is None:
        return _emit(item_envelope(params.item, None, None, []))
    resp, diagnostics = await _get(ITEM_URL.format(id=item_id))
    return _emit(item_envelope(params.item, item_id, resp, diagnostics))


@mcp.tool()
async def jpsearch_database(params: DatabaseInput) -> str:
    """Describe one Japan Search partner database: its name, record count, site,
    and the rights statements it declares for content, thumbnails and metadata.
    Use it to check a database id and to read reuse terms before relying on an
    item's rights code."""
    resp, diagnostics = await _get(DATABASE_URL.format(id=params.database))
    return _emit(database_envelope(params.database, resp, diagnostics))


@mcp.tool()
async def jpsearch_presets() -> str:
    """List the named database sets jpsearch_search accepts as `preset`, with
    every database id and name. Makes no network request."""
    return _emit(presets_envelope())


def main() -> None:  # pragma: no cover
    mcp.run()


if __name__ == "__main__":  # pragma: no cover
    main()

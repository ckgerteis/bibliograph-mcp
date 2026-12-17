"""
Diet minutes source (v0.1.0)
============================
Speech and sitting search over the National Diet Library's two minutes
databases, through their documented search APIs:

  kokkai   国会会議録検索システム       the National Diet, 1947 onward
           https://kokkai.ndl.go.jp/api/{speech,meeting_list,meeting}
  teikoku  帝国議会会議録検索システム   the Imperial Diet, 1890-1947
           https://teikokugikai-i.ndl.go.jp/api/emp/{speech,meeting_list,meeting}

## Provenance of this interface

Documented by NDL: 国会会議録検索システム 検索用APIの仕様,
https://kokkai.ndl.go.jp/api.html (read 12 Dec 2026). The Imperial Diet
system's own API page answered 403 to every client tried on 12 Dec 2026. Its
speech and meeting endpoints are those jp-lit-mcp 0.19.2 uses (MIT; see
NOTICE); its meeting_list endpoint and parameter behaviour were probed live
that day.

Endpoint and field knowledge for both databases was first read from jp-lit-mcp
0.19.2 (src/sources/kokkai, Copyright (c) 2026 itarun, MIT licence). This module
is a rewrite to bibliograph's contract, not a translation of that code.

Behaviour probed live on 12 Dec 2026, beyond the specification:
  - meeting_list lists EVERY speech of each sitting, not only the matching
    ones, although the specification says it returns the matching speeches
    (issueID 103704410X00719601223 with any=組合: 111 listed; the speech API
    finds 4). This source therefore reports a sitting's speech count and
    speakers, and points to kokkai_search_speeches with issue_id for the hits.
  - speech accepts issueID as a filter together with any.
  - meeting ignores speechNumber: the whole sitting comes back, so speech
    windows are cut here from one request.
  - an unknown issueID answers 200 with 0 records, not 404.
  - teikoku ignores closing and does not accept speakerRole (a query of
    speakerRole alone is refused as having no conditions); it adds
    speakerElection and officeTerm to each speech. Its contents and index
    volumes (imageKind 目次) carry no date.
  - maximumRecords over the limit answers 400 with code 19005 or 19006.
  - the 2,000-byte limit is on the URL-encoded query string (a kanji counts 9
    bytes): 組 x215 was accepted, 組 x228 refused with 19020. That refusal
    comes back as XML even with recordPacking=json.
  - minutes IDs: postwar IDs begin 1, Imperial Diet IDs begin 0.

## Access position

The specification asks automated clients not to send parallel requests and
to wait some seconds after each answer, and warns that NDL may block a source
that loads the system. This source sends serial requests at least
MIN_REQUEST_INTERVAL seconds apart across both databases, returns one page per
call, never pages by itself and has no harvest tool.

Copyright (specification, section 4): the database and NDL staff's speeches
belong to NDL; every other speech belongs to its speaker, and reuse beyond
the Copyright Act's exceptions (quotation, political speeches, reporting,
computational analysis, expired terms) needs the speaker's permission.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from urllib.parse import quote, urlencode
from typing import Any, Literal, Optional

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

SERVER_NAME = "kokkai"
M.register_server(SERVER_NAME, __version__)
TIMEOUT = 60.0
USER_AGENT = (f"bibliograph-mcp kokkai/{__version__} (interactive scholarly use; "
              "serial requests, no harvesting)")

MIN_REQUEST_INTERVAL = 3.0   # spec section 4: "数秒程度空けて"
BACKOFF_SECONDS = 20.0       # after 19001 混み合っております or 429
DEFAULT_RECORDS = 10
MAX_RECORDS = 100            # speech and meeting_list (spec, maximumRecords)
DEFAULT_SPEECH_CHARS = 400   # excerpt per speech in a search
MAX_SPEECH_CHARS = 20_000      # in a search excerpt
MAX_MEETING_CHARS = 12_000     # per speech in a meeting read; leaves room for the sitting head
DEFAULT_MEETING_SPEECHES = 10
MAX_MEETING_SPEECHES = 100
DEFAULT_MEETING_CHARS = 3_000
MAX_RESPONSE_CHARS = 20_000  # of compact JSON, as jpsearch and jdcat
MAX_SPEAKERS_LISTED = 40
QUERY_BYTES_LIMIT = 2000     # spec 5.2: the URL-encoded condition string as a whole

Corpus = Literal["kokkai", "teikoku"]

CORPORA: dict[str, dict[str, Any]] = {
    "kokkai": {
        "api": "https://kokkai.ndl.go.jp/api/",
        "host": "kokkai.ndl.go.jp",
        "name_ja": "国会会議録検索システム",
        "assembly": "国会",
        "houses": ("衆議院", "参議院", "両院", "両院協議会"),
        "provenance": "documented search API (https://kokkai.ndl.go.jp/api.html, read 2026-12-12); "
                      "behaviour probed 2026-12-12",
    },
    "teikoku": {
        "api": "https://teikokugikai-i.ndl.go.jp/api/emp/",
        "host": "teikokugikai-i.ndl.go.jp",
        "name_ja": "帝国議会会議録検索システム",
        "assembly": "帝国議会",
        "houses": ("貴族院", "衆議院"),
        "provenance": "speech and meeting endpoints as used by jp-lit-mcp 0.19.2 (MIT); meeting_list "
                      "and parameter behaviour probed live 2026-12-12; the system's API page answered 403",
    },
}

ATTRIBUTION = (
    "Minutes via the National Diet Library: 国会会議録検索システム (kokkai.ndl.go.jp) and "
    "帝国議会会議録検索システム (teikokugikai-i.ndl.go.jp). The database and NDL staff "
    "speeches are NDL's copyright; every other speech is its speaker's. Quotation, "
    "political speeches, reporting and computational analysis are usable under the "
    "Copyright Act without permission; other reuse needs the speaker's (NDL API "
    "specification, section 4)."
)

COVERAGE_NOTE = (
    "kokkai covers the National Diet from its first session (May 1947); teikoku covers "
    "the Imperial Diet, sessions 1-92 (1890-1947). Each is a separate database: choose "
    "the corpus by date. Search runs over NDL's machine-readable text of the minutes; "
    "check the page image (pdf_url) before quoting. Absence here is absence from that "
    "text, not proof nothing was said. NDL asks for serial, spaced requests; this "
    "source never pages by itself."
)

_ISSUE_ID = re.compile(r"^[0-9A-Z]{21}$")
_SPEECH_ID = re.compile(r"^([0-9A-Z]{21})_(\d{3,4})$")
_HOST = r"^https?://(kokkai\.ndl\.go\.jp|teikokugikai-i\.ndl\.go\.jp)"
# …/txt/<ID> and …/txt/<ID>/<speech number>: the text view.
_URL_TXT = re.compile(_HOST + r"/txt/([0-9A-Z]{21})(?:/(\d+))?/?(?:[?#].*)?$")
# …/img/<ID> and …/img/<ID>/<page>: the page image; the number is a PAGE, not a speech.
_URL_IMG = re.compile(_HOST + r"/img/([0-9A-Z]{21})(?:/(\d+))?/?(?:[?#].*)?$")
# …/#/detail?minId=<ID>&…&spkNum=<n>…, and the simple view; parameters in any order.
_URL_DETAIL = re.compile(_HOST + r"/(?:#/|simple/)?detail\?(.*)$")
_API_CODE = re.compile(r"\((\d{5})\)")

# ==============================================================================
# Transport - serial across both databases, interval-held, no auto-pagination
# ==============================================================================

_lock = asyncio.Lock()
_last_request_at = 0.0


def _busy(resp: httpx.Response) -> bool:
    if resp.status_code == 429:
        return True
    return resp.status_code >= 400 and "19001" in resp.text[:400]


async def _get(url: str, params: dict) -> tuple[Optional[httpx.Response], list[dict]]:
    """One serial GET with the interval held. Returns (response, diagnostics).

    A 19001 "busy" answer or a 429 is backed off once; every other status is
    returned to the caller.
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
                if _busy(resp):
                    diagnostics.append(M.diag(
                        "warning", "RATE_LIMITED",
                        f"NDL answered that the system is busy; backed off {BACKOFF_SECONDS:.0f}s and retried once.",
                        "Pause Diet queries for some minutes; NDL may block a source that loads "
                        "the system (API specification, section 4)."))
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
                "Check that this machine can reach the NDL minutes systems; the author's Windows "
                "machine reached both on 12 Dec 2026."))
            return None, diagnostics
        finally:
            _last_request_at = time.monotonic()
    if _busy(resp):
        diagnostics.append(M.diag(
            "error", "RATE_LIMITED", "NDL answered busy twice.",
            "The query was not run; this is not a zero result."))
        return None, diagnostics
    return resp, diagnostics


def read_payload(resp: Optional[httpx.Response], diagnostics: list[dict]) -> Optional[dict]:
    """The JSON body of a 200, or None with the reason recorded."""
    if resp is None:
        return None
    try:
        body = resp.json()
    except ValueError:
        body = None
    if resp.status_code != 200:
        if isinstance(body, dict) and body.get("message"):
            details = "; ".join(str(d) for d in body.get("details") or [] if d)
            codes = _API_CODE.findall(f"{body.get('message')} {details}")
            diagnostics.append(M.diag(
                "error", "QUERY_REJECTED",
                f"NDL refused the query ({resp.status_code}): {body.get('message')}"
                + (f" {details}" if details else ""),
                "Correct the parameter the message names; the query was not run."
                + (f" NDL codes: {', '.join(codes)}." if codes else "")))
        else:
            text = re.sub(r"<[^>]+>", " ", resp.text[:2000])
            codes = _API_CODE.findall(text)
            if codes:  # NDL sends some refusals (19020) as XML whatever recordPacking says
                msg = " ".join(text.split())[:300]
                diagnostics.append(M.diag(
                    "error", "QUERY_REJECTED", f"NDL refused the query ({resp.status_code}): {msg}",
                    f"Correct what the message names; the query was not run. NDL codes: {', '.join(codes)}."))
            else:
                diagnostics.append(M.diag(
                    "error", "HTTP_STATUS", f"NDL answered {resp.status_code}.",
                    "The query was not run; this is not a zero result."))
        return None
    if not isinstance(body, dict):
        diagnostics.append(M.diag(
            "error", "API_ERROR", "NDL answered 200 with a body that is not a JSON object.",
            "Report it; this is not a zero result."))
        return None
    return body

# ==============================================================================
# Inputs
# ==============================================================================

try:
    mcp = _MCPServer("kokkai", version=__version__)
except TypeError:  # mcp SDK 1.x
    mcp = _MCPServer("kokkai")


def date_bound(v: Optional[str], start: bool) -> Optional[str]:
    """YYYY, YYYY-MM or YYYY-MM-DD as the YYYY-MM-DD bound NDL requires."""
    if v is None or not str(v).strip():
        return None
    s = str(v).strip()
    if re.fullmatch(r"\d{4}", s):
        return f"{s}-01-01" if start else f"{s}-12-31"
    m = re.fullmatch(r"(\d{4})-(\d{1,2})", s)
    if m:
        y, mo = int(m.group(1)), int(m.group(2))
        if not 1 <= mo <= 12:
            raise ValueError(f"{s!r}: no month {mo}")
        if start:
            return f"{y:04d}-{mo:02d}-01"
        import calendar
        return f"{y:04d}-{mo:02d}-{calendar.monthrange(y, mo)[1]:02d}"
    m = re.fullmatch(r"(\d{4})-(\d{1,2})-(\d{1,2})", s)
    if m:
        return f"{int(m.group(1)):04d}-{int(m.group(2)):02d}-{int(m.group(3)):02d}"
    raise ValueError(f"{s!r} is not a date: give YYYY, YYYY-MM or YYYY-MM-DD (Western calendar)")


class _Conditions(BaseModel):
    """Search conditions shared by the speech and sitting searches."""
    model_config = ConfigDict(extra="forbid")

    corpus: Corpus = Field("kokkai", description=(
        "'kokkai': the National Diet, 1947 onward (国会会議録). 'teikoku': the Imperial "
        "Diet, 1890-1947 (帝国議会会議録). Separate databases: pick by date."))
    query: str = Field("", description=(
        "Words in the speech text (NDL's `any`). Several words separated by a space "
        "are ANDed. Partial match. Search in Japanese."))
    speaker: Optional[str] = Field(None, description=(
        "Speaker name, partial match; hiragana works for members. Several names "
        "separated by a space are ORed."))
    house: Optional[str] = Field(None, description=(
        "kokkai: 衆議院, 参議院, 両院 or 両院協議会. teikoku: 貴族院 or 衆議院."))
    meeting: Optional[str] = Field(None, description=(
        "Meeting name, partial match, e.g. 本会議, 社会労働委員会, 予算委員会. Several "
        "names separated by a space are ORed."))
    date_from: Optional[str] = Field(None, description="Earliest sitting date: YYYY, YYYY-MM or YYYY-MM-DD.")
    date_to: Optional[str] = Field(None, description=(
        "Latest sitting date: YYYY, YYYY-MM or YYYY-MM-DD. For one day give the same "
        "date in both."))
    session_from: Optional[int] = Field(None, ge=1, le=999, description=(
        "Diet session number (回次). Alone, that session only; with session_to, a range."))
    session_to: Optional[int] = Field(None, ge=1, le=999, description="Last session of a range.")
    issue_from: Optional[int] = Field(None, ge=0, le=999, description=(
        "Issue number (号), as session_from; contents, index and appendix volumes are 0."))
    issue_to: Optional[int] = Field(None, ge=0, le=999, description="Last issue of a range.")
    speaker_group: Optional[str] = Field(None, description=(
        "Speaker's parliamentary group (会派), partial match; NDL holds formal names only."))
    speaker_position: Optional[str] = Field(None, description=(
        "Speaker's title (肩書き), partial match, e.g. 労働大臣, 政府委員."))
    speaker_role: Optional[Literal["証人", "参考人", "公述人"]] = Field(None, description=(
        "kokkai only: 証人 (witness), 参考人 (unsworn expert), 公述人 (public hearing)."))
    search_range: Optional[Literal["冒頭", "本文", "冒頭・本文"]] = Field(None, description=(
        "Where `query` is matched: 冒頭 (the sitting's front matter), 本文 (the "
        "proceedings), or both (NDL's default)."))
    closing: bool = Field(False, description="kokkai only: only sittings held while the Diet was in recess.")
    contents_and_index: bool = Field(False, description="Only contents and index volumes (目次・索引).")
    supplement_and_appendix: bool = Field(False, description="Only supplements and appendices (追録・附録).")
    issue_id: Optional[str] = Field(None, description=(
        "One sitting's 21-character minutes ID (会議録ID), e.g. 103704410X00719601223."))
    size: int = Field(DEFAULT_RECORDS, ge=1, le=MAX_RECORDS, description=(
        f"Records to return, default {DEFAULT_RECORDS}, at most {MAX_RECORDS}."))
    start: int = Field(0, ge=0, description="Offset of the first record (0 is the first).")

    @model_validator(mode="after")
    def _check(self):
        c = CORPORA[self.corpus]
        if self.house is not None and self.house not in c["houses"]:
            raise ValueError(f"house {self.house!r} is not one of {', '.join(c['houses'])} for corpus {self.corpus!r}")
        if self.corpus == "teikoku":
            if self.speaker_role:
                raise ValueError("speaker_role is kokkai only: the Imperial Diet API does not accept it")
            if self.closing:
                raise ValueError("closing is kokkai only: the Imperial Diet API ignores it")
        if self.issue_id is not None and not _ISSUE_ID.match(self.issue_id.strip()):
            raise ValueError(f"{self.issue_id!r} is not a 21-character minutes ID")
        f = date_bound(self.date_from, True)
        t = date_bound(self.date_to, False)
        if f and t and f > t:
            raise ValueError(f"date_from {f} is after date_to {t}")
        def has(v):
            return v is not None and str(v).strip() != ""
        if not self.query.strip() and not any((
                has(self.speaker), has(self.house), has(self.meeting), f, t, has(self.session_from),
                has(self.session_to), has(self.issue_from), has(self.issue_to), has(self.speaker_group),
                has(self.speaker_position), has(self.speaker_role), has(self.issue_id))):
            raise ValueError("give at least one condition: query, speaker, house, meeting, a date, "
                             "a session, an issue, a speaker's group, title or role, or issue_id")
        n = query_bytes(api_params(self))
        if n > QUERY_BYTES_LIMIT:
            raise ValueError(f"the conditions come to {n:,} bytes URL-encoded (a kanji counts 9); NDL's "
                             f"limit is {QUERY_BYTES_LIMIT:,}: shorten them")
        return self


class SpeechSearchInput(_Conditions):
    """Search individual speeches."""
    speech_chars: int = Field(DEFAULT_SPEECH_CHARS, ge=0, le=MAX_SPEECH_CHARS, description=(
        f"Characters of each speech's text to return, default {DEFAULT_SPEECH_CHARS}; 0 for "
        "none. kokkai_get_meeting reads a speech in full, in parts if it is long."))


class MeetingSearchInput(_Conditions):
    """Search sittings."""


class MeetingInput(BaseModel):
    """Read one sitting's minutes."""
    model_config = ConfigDict(extra="forbid")

    minutes: str = Field(..., min_length=5, description=(
        "A minutes ID (会議録ID, 21 characters), a speech ID (<minutes ID>_<speech "
        "number>), or a minutes URL from either system (…/txt/<ID>, …/txt/<ID>/<n>, "
        "…/#/detail?minId=<ID>&spkNum=<n>). A speech ID or a URL with a speech "
        "number starts the window at that speech. A page-image URL (…/img/<ID>/<page>) "
        "is read as its sitting: its number is a page, not a speech."))
    corpus: Optional[Corpus] = Field(None, description=(
        "'kokkai' or 'teikoku'. Taken from a URL's host when one is given, otherwise from "
        "the ID: postwar IDs begin 1, Imperial Diet IDs begin 0. Give it only to override."))
    first_speech: Optional[int] = Field(None, ge=0, description=(
        "Speech number (発言番号) to start from; 0 is the front matter (会議録情報). Overrides "
        "the speech number in a speech ID or URL."))
    max_speeches: int = Field(DEFAULT_MEETING_SPEECHES, ge=1, le=MAX_MEETING_SPEECHES, description=(
        f"Speeches to return, default {DEFAULT_MEETING_SPEECHES}. Fewer come back if they "
        "would not fit one tool call; the diagnostic says where to continue."))
    speech_chars: int = Field(DEFAULT_MEETING_CHARS, ge=0, le=MAX_MEETING_CHARS, description=(
        f"Characters of each speech to return, default {DEFAULT_MEETING_CHARS:,}, at most "
        f"{MAX_MEETING_CHARS:,}; 0 lists speakers only."))
    speech_offset: int = Field(0, ge=0, description=(
        "Character offset into each speech. To read a long speech in parts, pass its "
        "speech ID with max_speeches=1 and step speech_offset by speech_chars."))


def api_params(p: _Conditions) -> dict[str, Any]:
    """NDL's parameters for a set of conditions, in a stable order."""
    out: dict[str, Any] = {}
    if p.query.strip():
        out["any"] = p.query.strip()
    for key, val in (("speaker", p.speaker), ("nameOfHouse", p.house), ("nameOfMeeting", p.meeting),
                     ("speakerGroup", p.speaker_group), ("speakerPosition", p.speaker_position),
                     ("speakerRole", p.speaker_role)):
        if val is not None and str(val).strip():
            out[key] = str(val).strip()
    f = date_bound(p.date_from, True)
    t = date_bound(p.date_to, False)
    if f:
        out["from"] = f
    if t:
        out["until"] = t
    for key, val in (("sessionFrom", p.session_from), ("sessionTo", p.session_to),
                     ("issueFrom", p.issue_from), ("issueTo", p.issue_to)):
        if val is not None:
            out[key] = val
    if p.issue_id:
        out["issueID"] = p.issue_id.strip()
    if p.search_range and out.get("any"):
        out["searchRange"] = p.search_range
    if p.closing:
        out["closing"] = "true"
    if p.contents_and_index:
        out["contentsAndIndex"] = "true"
    if p.supplement_and_appendix:
        out["supplementAndAppendix"] = "true"
    out["startRecord"] = p.start + 1
    out["maximumRecords"] = p.size
    out["recordPacking"] = "json"
    return out


def query_bytes(params: dict) -> int:
    """Length of the URL-encoded query string, as NDL counts it (spec 5.2; probed 12 Dec 2026)."""
    return len(urlencode(params, quote_via=quote))


def parse_minutes_ref(s: str) -> tuple[Optional[str], Optional[int], Optional[str]]:
    """(issue ID, speech number, corpus from the URL host) from an ID, speech ID or URL."""
    s = s.strip()
    if _ISSUE_ID.match(s):
        return s, None, None
    m = _SPEECH_ID.match(s)
    if m:
        return m.group(1), int(m.group(2)), None
    for rx, has_speech in ((_URL_TXT, True), (_URL_IMG, False)):
        m = rx.match(s)
        if m:
            corpus = "teikoku" if m.group(1).startswith("teikoku") else "kokkai"
            return m.group(2), (int(m.group(3)) if has_speech and m.group(3) else None), corpus
    m = _URL_DETAIL.match(s)
    if m:
        q = dict(kv.split("=", 1) for kv in m.group(2).split("&") if "=" in kv)
        mid, spk = q.get("minId", ""), q.get("spkNum", "")
        if _ISSUE_ID.match(mid):
            corpus = "teikoku" if m.group(1).startswith("teikoku") else "kokkai"
            return mid, int(spk) if spk.isdigit() else None, corpus
    return None, None, None


def corpus_of_id(issue_id: str) -> str:
    """Postwar minutes IDs begin 1, Imperial Diet IDs 0 (probed 12 Dec 2026)."""
    return "teikoku" if issue_id.startswith("0") else "kokkai"

# ==============================================================================
# Shaping records
# ==============================================================================


def _s(v: Any) -> Optional[str]:
    if v is None:
        return None
    s = str(v).strip()
    return s or None


def _int(v: Any) -> Optional[int]:
    if isinstance(v, bool):
        return None
    if isinstance(v, int):
        return v
    try:
        return int(str(v).strip())
    except (TypeError, ValueError):
        return None


def _year(date: Optional[str]) -> Optional[int]:
    m = re.match(r"(\d{4})", date or "")
    return int(m.group(1)) if m else None


def sitting_label(rec: dict, corpus: str) -> str:
    """e.g. 衆議院社会労働委員会 第37回国会 第7号（1960-12-23）."""
    house, meeting = _s(rec.get("nameOfHouse")) or "", _s(rec.get("nameOfMeeting")) or ""
    session, issue, date = _s(rec.get("session")), _s(rec.get("issue")), _s(rec.get("date"))
    parts = [f"{house}{meeting}"]
    if session:
        parts.append(f"第{session}回{CORPORA[corpus]['assembly']}")
    if issue:
        parts.append(issue)
    label = " ".join(p for p in parts if p)
    return f"{label}（{date}）" if date else label


def _sitting_extra(rec: dict, corpus: str) -> dict:
    return {
        "corpus": corpus,
        "database": CORPORA[corpus]["name_ja"],
        "issue_id": _s(rec.get("issueID")),
        "session": _int(rec.get("session")),
        "house": _s(rec.get("nameOfHouse")),
        "meeting": _s(rec.get("nameOfMeeting")),
        "issue": _s(rec.get("issue")),
        "date": _s(rec.get("date")),
        "closing": _s(rec.get("closing")),
        "image_kind": _s(rec.get("imageKind")),
        "meeting_url": _s(rec.get("meetingURL")),
        "pdf_url": _s(rec.get("pdfURL")),
    }


def _speaker(rec: dict) -> dict:
    out = {
        "speaker": _s(rec.get("speaker")),
        "speaker_yomi": _s(rec.get("speakerYomi")),
        "speaker_group": _s(rec.get("speakerGroup")),
        "speaker_position": _s(rec.get("speakerPosition")),
        "speaker_role": _s(rec.get("speakerRole")),
    }
    for src, key in (("speakerElection", "speaker_election"), ("officeTerm", "office_term")):
        if src in rec:  # teikoku only
            out[key] = _s(rec.get(src))
    return out


def _clip(text: Any, limit: int, offset: int = 0) -> tuple[Optional[str], int, bool]:
    """(text[offset:offset+limit], full length, whether anything was left out)."""
    t = text if isinstance(text, str) else None
    if t is None:
        return None, 0, False
    n = len(t)
    if limit <= 0:
        return None, n, n > 0
    part = t[offset:offset + limit]
    return part, n, offset > 0 or offset + limit < n


def speech_item(rec: dict, corpus: str, speech_chars: int, matched_in: str,
                sitting: Optional[dict] = None, speech_offset: int = 0) -> dict:
    """One envelope item from one speech record (speech API, or a speech within a sitting)."""
    base = sitting or rec
    extra = _sitting_extra(base, corpus)
    sid = _s(rec.get("speechID"))
    text, n, cut = _clip(rec.get("speech"), speech_chars, speech_offset)
    extra.update({
        "speech_id": sid,
        "speech_order": _int(rec.get("speechOrder")),
        **_speaker(rec),
        "speech": text,
        "speech_length": n,
        "speech_truncated": cut,
        "speech_offset": speech_offset,
        "start_page": _int(rec.get("startPage")),
        "speech_url": _s(rec.get("speechURL")),
    })
    speaker = extra["speaker"]
    label = sitting_label(base, corpus)
    authors = [{"ja": speaker, "en": None}] if speaker and speaker != "会議録情報" else []
    return M.make_item(
        title_ja=f"{speaker} — {label}" if authors else label,
        authors=authors,
        journal_ja=f"{extra['house'] or ''}{extra['meeting'] or ''}" or None,
        issue=extra["issue"],
        pages=str(extra["start_page"]) if extra["start_page"] is not None else None,
        year=_year(extra["date"]),
        url_ja=extra["speech_url"] or extra["meeting_url"],
        fulltext_url=extra["pdf_url"],
        matched_in=matched_in,
        record_type="parliamentary_speech",
        holding_org="国立国会図書館",
        extra=extra,
    )


def sitting_item(rec: dict, corpus: str, speeches: Optional[list] = None) -> dict:
    """One envelope item for a sitting (meeting_list record, or the head of a meeting read)."""
    extra = _sitting_extra(rec, corpus)
    sp = speeches if speeches is not None else (rec.get("speechRecord") if isinstance(rec.get("speechRecord"), list) else [])
    counts: dict[str, int] = {}
    for s in sp:
        name = _s(s.get("speaker")) if isinstance(s, dict) else None
        if name and name != "会議録情報":
            counts[name] = counts.get(name, 0) + 1
    ranked = sorted(counts.items(), key=lambda kv: -kv[1])
    extra.update({
        "speech_count": len(sp),
        "speaker_count": len(counts),
        "speakers": [{"name": k, "speeches": v} for k, v in ranked[:MAX_SPEAKERS_LISTED]],
        "speakers_truncated": len(ranked) > MAX_SPEAKERS_LISTED,
    })
    return M.make_item(
        title_ja=sitting_label(rec, corpus),
        journal_ja=f"{extra['house'] or ''}{extra['meeting'] or ''}" or None,
        issue=extra["issue"],
        year=_year(extra["date"]),
        url_ja=extra["meeting_url"],
        fulltext_url=extra["pdf_url"],
        matched_in="identifier" if speeches is not None else "sitting",
        record_type="parliamentary_sitting",
        holding_org="国立国会図書館",
        extra=extra,
    )


def _local_id(it: dict) -> Optional[str]:
    ex = _rids.extra_of(it)
    corpus = ex.get("corpus") or "kokkai"
    return _rids.prefixed(f"{corpus}:", ex.get("speech_id") or ex.get("issue_id"))


def _emit(env: dict) -> str:
    return json.dumps(json.loads(M.emit(_rids.finish(env, _local_id))),
                      ensure_ascii=False, separators=(",", ":"))


def _size(env: dict) -> int:
    return len(json.dumps(env, ensure_ascii=False, separators=(",", ":"), default=str))


def _fit(env: dict, next_hint) -> None:
    """Drop trailing items until the envelope fits one tool call, and say so."""
    items = env.get("items") or []
    asked = len(items)
    while len(items) > 1 and _size(env) > MAX_RESPONSE_CHARS:
        items.pop()
    if len(items) < asked:
        kept = len(items)
        env["result"]["returned"] = kept
        env["diagnostics"].append(M.diag(
            "warning", "RECORDS_TRIMMED",
            f"Returned {kept} of the {asked} records this call fetched: the rest would not fit in "
            f"one tool call (limit {MAX_RESPONSE_CHARS:,} characters). They were left out, not missing.",
            next_hint(kept)))

# ==============================================================================
# Envelopes
# ==============================================================================


def _total(payload: dict, items: list, diagnostics: list[dict]) -> int:
    n = payload.get("numberOfRecords")
    if isinstance(n, int) and not isinstance(n, bool):
        return n
    diagnostics.append(M.diag(
        "warning", "TOTAL_UNREPORTED",
        "NDL's response carried no usable numberOfRecords; the total given is the number "
        "of records on this page.", "Do not cite this total."))
    return len(items)


def _common_diags(p: _Conditions, total: int, items: list, diagnostics: list[dict], what: str) -> None:
    if total == 0 and not items:
        other = "teikoku" if p.corpus == "kokkai" else "kokkai"
        diagnostics.append(M.diag(
            "info", "ZERO_RESULTS",
            f"{CORPORA[p.corpus]['name_ja']} returned no {what} for these conditions.",
            f"A zero here is a zero in NDL's text of the {p.corpus} minutes. Check the dates "
            f"fall in this corpus (or try corpus='{other}'), and that names and words are "
            "written as the minutes write them."))
    if p.contents_and_index or any(isinstance(i, dict) and _rids.extra_of(i).get("image_kind") == "目次" for i in items):
        diagnostics.append(M.diag(
            "info", "CONTENTS_VOLUMES",
            "Some records are contents or index volumes (imageKind 目次), not proceedings; "
            "Imperial Diet contents volumes carry no date.",
            "Set date bounds or a meeting name to keep to proceedings."))


def speech_search_envelope(p: SpeechSearchInput, payload: Optional[dict], diagnostics: list[dict]) -> dict:
    params = api_params(p)
    items: list[dict] = []
    total = 0
    if payload is not None:
        recs = payload.get("speechRecord", [] if not payload.get("numberOfRecords") else None)
        matched = "speech_text" if p.query.strip() else "speech_metadata"
        items, bad = _rids.build_items(recs, speech_item, p.corpus, p.speech_chars, matched)
        if bad:
            diagnostics.append(M.diag(
                "warning", "RECORD_UNREADABLE",
                f"{bad} record(s) on this page had an unexpected shape and were left out.",
                "Read the sitting with kokkai_get_meeting if they matter."))
        total = _total(payload, items, diagnostics)
        _common_diags(p, total, items, diagnostics, "speeches")
        if any(_rids.extra_of(i).get("speech_truncated") for i in items):
            diagnostics.append(M.diag(
                "info", "SPEECH_EXCERPTED",
                f"Speech text is cut at {p.speech_chars:,} characters; speech_length gives the full length.",
                f"Read a speech in full with kokkai_get_meeting(minutes=<speech_id>, max_speeches=1, "
                f"speech_chars={MAX_MEETING_CHARS}), then speech_offset for any remainder."))
    env = M.build_envelope(
        server=SERVER_NAME, operation="search_speeches", input_terms=p.query,
        normalized=p.query.strip(), params={"corpus": p.corpus, **params},
        matching_mode="speech_text_conjunction" if p.query.strip() else "speech_metadata",
        total=total, start=p.start, items=items, diagnostics=diagnostics,
        attribution=ATTRIBUTION, coverage_note=COVERAGE_NOTE)
    env["endpoint"] = CORPORA[p.corpus]["api"] + "speech"
    env["endpoint_provenance"] = CORPORA[p.corpus]["provenance"]
    _fit(env, lambda kept: f"Ask again with start={p.start + kept}, or lower speech_chars.")
    return env


def meeting_search_envelope(p: MeetingSearchInput, payload: Optional[dict], diagnostics: list[dict]) -> dict:
    params = api_params(p)
    items: list[dict] = []
    total = 0
    if payload is not None:
        recs = payload.get("meetingRecord", [] if not payload.get("numberOfRecords") else None)
        items, bad = _rids.build_items(recs, sitting_item, p.corpus)
        if bad:
            diagnostics.append(M.diag(
                "warning", "RECORD_UNREADABLE",
                f"{bad} record(s) on this page had an unexpected shape and were left out.", None))
        total = _total(payload, items, diagnostics)
        _common_diags(p, total, items, diagnostics, "sittings")
        if items and p.query.strip():
            diagnostics.append(M.diag(
                "info", "SITTING_LISTS_ALL_SPEECHES",
                "speech_count and speakers describe the whole sitting: NDL's sitting list does "
                "not mark which speeches matched (probed 12 Dec 2026, contrary to its specification).",
                "For the matching speeches of one sitting, call kokkai_search_speeches with the "
                "same query and issue_id=<its issue_id>."))
    env = M.build_envelope(
        server=SERVER_NAME, operation="search_meetings", input_terms=p.query,
        normalized=p.query.strip(), params={"corpus": p.corpus, **params},
        matching_mode="speech_text_conjunction" if p.query.strip() else "speech_metadata",
        total=total, start=p.start, items=items, diagnostics=diagnostics,
        attribution=ATTRIBUTION, coverage_note=COVERAGE_NOTE)
    env["endpoint"] = CORPORA[p.corpus]["api"] + "meeting_list"
    env["endpoint_provenance"] = CORPORA[p.corpus]["provenance"]
    _fit(env, lambda kept: f"Ask again with start={p.start + kept}.")
    return env


def meeting_envelope(p: MeetingInput, issue_id: Optional[str], speech_no: Optional[int], corpus: str,
                     payload: Optional[dict], diagnostics: list[dict]) -> dict:
    items: list[dict] = []
    total = 0
    first = p.first_speech if p.first_speech is not None else (speech_no or 0)
    if p.first_speech is not None and speech_no is not None and p.first_speech != speech_no:
        diagnostics.append(M.diag(
            "info", "FIRST_SPEECH_OVERRIDES",
            f"{p.minutes!r} names speech {speech_no}, but first_speech={p.first_speech} was given; "
            f"the window starts at {p.first_speech}.", None))
    speeches: list[dict] = []
    rec: dict = {}
    if issue_id is None:
        diagnostics.append(M.diag(
            "error", "BAD_IDENTIFIER", f"{p.minutes!r} is not a minutes ID, speech ID or minutes URL.",
            "Pass e.g. 103704410X00719601223, 103704410X00719601223_035 or "
            "https://kokkai.ndl.go.jp/txt/103704410X00719601223/35."))
    elif payload is not None:
        recs = payload.get("meetingRecord")
        if not isinstance(recs, list) or not recs:
            diagnostics.append(M.diag(
                "warning", "NOT_FOUND",
                f"{CORPORA[corpus]['name_ja']} has no sitting {issue_id} (NDL answers an unknown "
                "ID with zero records, not an error).",
                f"Check the ID, and the corpus: try corpus='{'teikoku' if corpus == 'kokkai' else 'kokkai'}'."))
        elif not isinstance(recs[0], dict):
            diagnostics.append(M.diag("error", "API_ERROR", "The sitting record had an unexpected shape.",
                                      "Report the ID; do not treat it as absent."))
        else:
            rec = recs[0]
            speeches = [s for s in rec.get("speechRecord") or [] if isinstance(s, dict)]
            items.append(sitting_item(rec, corpus, speeches))
            window = [s for s in speeches if (_int(s.get("speechOrder")) or 0) >= first][:p.max_speeches]
            for s in window:
                items.append(speech_item(s, corpus, p.speech_chars, "identifier", sitting=rec,
                                         speech_offset=p.speech_offset))
            # total counts what this read can return: the sitting plus each speech.
            total = 1 + len(speeches)
            if not window and (first or not speeches):
                diagnostics.append(M.diag(
                    "warning", "NO_SUCH_SPEECH",
                    f"Sitting {issue_id} has {len(speeches)} speeches; none is numbered {first} or later.",
                    "Lower first_speech." if speeches else None))
    env = M.build_envelope(
        server=SERVER_NAME, operation="get_meeting", input_terms=p.minutes,
        normalized=issue_id or p.minutes.strip(),
        params={"corpus": corpus, "issueID": issue_id, "first_speech": first,
                "max_speeches": p.max_speeches, "speech_chars": p.speech_chars,
                "speech_offset": p.speech_offset} if issue_id else {},
        # start is the speech number the window opens at (発言番号), not an item offset.
        matching_mode="identifier_fetch", total=total, start=first, items=items,
        diagnostics=diagnostics, attribution=ATTRIBUTION, coverage_note=COVERAGE_NOTE)
    env["endpoint"] = CORPORA[corpus]["api"] + "meeting"
    env["endpoint_provenance"] = CORPORA[corpus]["provenance"]
    if speeches:
        _fit_meeting(env, p, rec, speeches, corpus, first)
    return env


def _fit_meeting(env: dict, p: MeetingInput, rec: dict, speeches: list[dict], corpus: str, first: int) -> None:
    """Fit a meeting read into one tool call, then say exactly where to continue.

    Whole speeches are dropped from the end first. If the sitting and one speech
    still do not fit, that speech's text is shortened rather than dropped, so a
    long speech can always be read in parts with speech_offset.
    """
    items = env["items"]
    asked = len(items) - 1
    while len(items) > 2 and _size(env) > MAX_RESPONSE_CHARS:
        items.pop()
    trimmed = len(items) - 1 < asked
    if len(items) == 2 and _size(env) > MAX_RESPONSE_CHARS:
        order = _rids.extra_of(items[1]).get("speech_order")
        src = next(s for s in speeches if _int(s.get("speechOrder")) == order)
        lo, hi = 0, max(0, p.speech_chars)
        while lo < hi:  # largest text length that fits
            mid = (lo + hi + 1) // 2
            items[1] = speech_item(src, corpus, mid, "identifier", sitting=rec, speech_offset=p.speech_offset)
            if _size(env) <= MAX_RESPONSE_CHARS:
                lo = mid
            else:
                hi = mid - 1
        items[1] = speech_item(src, corpus, lo, "identifier", sitting=rec, speech_offset=p.speech_offset)
        ex = _rids.extra_of(items[1])
        if p.speech_offset + lo < (ex.get("speech_length") or 0):
            env["diagnostics"].append(M.diag(
                "warning", "SPEECH_SPLIT",
                f"Speech {order} is {ex.get('speech_length'):,} characters; characters "
                f"{p.speech_offset:,} to {p.speech_offset + lo:,} fit in this call.",
                f"Read on with minutes={rec.get('issueID')}_{order:03d}, max_speeches=1, "
                f"speech_chars={lo}, speech_offset={p.speech_offset + lo}."))
    env["result"]["returned"] = len(items)
    got = [_rids.extra_of(i).get("speech_order") for i in items[1:]]
    last = got[-1] if got else None
    rest = [s for s in speeches if (_int(s.get("speechOrder")) or 0) > (last if last is not None else first - 1)]
    if got and rest:
        nxt = _int(rest[0].get("speechOrder"))
        hint = f"Continue with first_speech={nxt}."
        env["diagnostics"].append(M.diag(
            "info", "MORE_SPEECHES",
            f"Returned speeches {got[0]} to {last} ({len(got)} of the sitting's {len(speeches)}).", hint))
        if trimmed:
            env["diagnostics"].append(M.diag(
                "warning", "RECORDS_TRIMMED",
                f"Returned {len(got)} of the {asked} speeches asked for: the rest would not fit in one "
                f"tool call (limit {MAX_RESPONSE_CHARS:,} characters). They were left out, not missing.",
                hint + " Or lower speech_chars."))
    if any(_rids.extra_of(i).get("speech_truncated") for i in items[1:]) and \
            not any(d["code"] == "SPEECH_SPLIT" for d in env["diagnostics"]):
        env["diagnostics"].append(M.diag(
            "info", "SPEECH_EXCERPTED",
            f"Speech text is cut at {p.speech_chars:,} characters from offset {p.speech_offset:,}; "
            "speech_length gives each full length.",
            "To read one speech further, pass its speech ID with max_speeches=1 and "
            f"speech_offset={p.speech_offset + p.speech_chars}."))
    if len(env["diagnostics"]) > 1:
        env["diagnostics"] = [d for d in env["diagnostics"] if d["code"] != "OK"]

# ==============================================================================
# Tools
# ==============================================================================


@mcp.tool()
async def kokkai_search_speeches(params: SpeechSearchInput) -> str:
    """Search individual speeches in the Diet minutes: the National Diet from
    1947 (corpus='kokkai', 国会会議録) or the Imperial Diet, 1890-1947
    (corpus='teikoku', 帝国議会会議録), from the National Diet Library.

    Conditions: words in the speech (ANDed), speaker (partial, ORed), house,
    meeting name, sitting dates, session and issue ranges, the speaker's group,
    title or role (witness, expert, public hearing), and one sitting's
    issue_id. Each hit gives the speaker with reading, group and title, the
    sitting, the page, an excerpt of the speech, and links to the text and the
    page image. One page per call, at most 100 speeches, requests spaced three
    seconds apart: for questions, not for harvesting.
    """
    resp, diagnostics = await _get(CORPORA[params.corpus]["api"] + "speech", api_params(params))
    return _emit(speech_search_envelope(params, read_payload(resp, diagnostics), diagnostics))


@mcp.tool()
async def kokkai_search_meetings(params: MeetingSearchInput) -> str:
    """Search sittings (会議) in the Diet minutes, National Diet or Imperial
    Diet, with the same conditions as kokkai_search_speeches. Each hit is one
    sitting: house, meeting, session, issue, date, its number of speeches, its
    speakers ranked by how often they spoke, and links to the text and page
    images. NDL's sitting list does not say which speeches matched: for those,
    search speeches with the sitting's issue_id.
    """
    resp, diagnostics = await _get(CORPORA[params.corpus]["api"] + "meeting_list", api_params(params))
    return _emit(meeting_search_envelope(params, read_payload(resp, diagnostics), diagnostics))


@mcp.tool()
async def kokkai_get_meeting(params: MeetingInput) -> str:
    """Read one sitting's minutes: the sitting, then its speeches in order with
    speaker, group, title, page and text. Takes a minutes ID, a speech ID or a
    minutes URL from either system; a speech ID starts at that speech. Long
    sittings come in windows of speeches (max_speeches, first_speech), with each
    speech cut at speech_chars; diagnostics say where to continue.
    """
    issue_id, speech_no, url_corpus = parse_minutes_ref(params.minutes)
    corpus = url_corpus or params.corpus or (corpus_of_id(issue_id) if issue_id else "kokkai")
    if issue_id is None:
        return _emit(meeting_envelope(params, None, None, corpus, None, []))
    resp, diagnostics = await _get(CORPORA[corpus]["api"] + "meeting",
                                   {"issueID": issue_id, "maximumRecords": 1, "recordPacking": "json"})
    if url_corpus and params.corpus and params.corpus != url_corpus:
        diagnostics.append(M.diag(
            "info", "CORPUS_FROM_URL", f"The URL is on {CORPORA[url_corpus]['host']}; read from {url_corpus}.", None))
    return _emit(meeting_envelope(params, issue_id, speech_no, corpus,
                                  read_payload(resp, diagnostics), diagnostics))


def main() -> None:  # pragma: no cover
    mcp.run()


if __name__ == "__main__":  # pragma: no cover
    main()

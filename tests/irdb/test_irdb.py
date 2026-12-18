"""irdb: parameter building, Atom and record-page shaping, envelopes, offline.

Fixtures captured live from irdb.nii.ac.jp on 13 Dec 2026 from a Claude Code
cloud session (personal account) whose network allowed that host; SHA256SUMS
beside them is checked first. See docs/sources/irdb/README.md for the probe.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

import httpx
import pytest
from pydantic import ValidationError

from bibliograph.sources.irdb import server as S

FIX = Path(__file__).parent / "fixtures"
SCHEMA = json.loads((Path(__file__).parents[1] / "response-schema.json").read_text(encoding="utf-8"))


def raw(name: str) -> bytes:
    return (FIX / name).read_bytes()


def resp(name: str, status: int = 200) -> httpx.Response:
    return httpx.Response(status, content=raw(name), request=httpx.Request("GET", "https://irdb.nii.ac.jp/x"))


def feed(name: str):
    d: list = []
    f = S.read_feed(resp(name), d)
    assert d == []
    return f


def emitted(env: dict) -> dict:
    return json.loads(S._emit(env))


def validate(env):
    jsonschema = pytest.importorskip("jsonschema")
    jsonschema.validate(env, SCHEMA)


def codes(env):
    # RECEIPT_NOT_DEPOSITED is mediation's, added when no receipts folder is set (as in tests)
    return [d["code"] for d in env["diagnostics"] if d["code"] != "RECEIPT_NOT_DEPOSITED"]


def search(name: str, **kw) -> dict:
    p = S.SearchInput(**kw)
    return emitted(S.search_envelope(p, feed(name), []))


def record(name: str, rid: str, status: int = 200) -> dict:
    return emitted(S.record_envelope(S.RecordInput(record=rid), rid, resp(name, status), []))


def test_fixtures_match_their_checksums():
    for line in (FIX / "SHA256SUMS").read_text().splitlines():
        digest, name = line.split("  ", 1)
        assert hashlib.sha256(raw(name)).hexdigest() == digest, name

# ---------------------------------------------------------------- inputs


def test_params_map_to_opensearch_and_ask_for_atom():
    p = S.SearchInput(query="引揚", title="引揚者", author="蘭,信三", keyword="移民", journal="紀要",
                      issn="24369748", publisher="大和大学", fulltext_only=True, size=5, start=10)
    a = S.api_params(p)
    assert (a["q"], a["title"], a["author"], a["keyword"]) == ("引揚", "引揚者", "蘭,信三", "移民")
    assert (a["journal"], a["issn"], a["publisher"], a["fulltext"]) == ("紀要", "24369748", "大和大学", "1")
    assert (a["count"], a["start"], a["format"]) == (20, 11, "atom")


@pytest.mark.parametrize("size,count", [(1, 20), (20, 20), (21, 50), (50, 50), (51, 100), (100, 100)])
def test_count_is_the_smallest_page_irdb_honours(size, count):
    assert S.upstream_count(size) == count


@pytest.mark.parametrize("kw", [
    {},                               # IRDB answers the whole database (4.8 million records)
    {"query": "   "},                 # blanks are not a condition
    {"query": "x", "size": 101},
    {"query": "x", "size": 0},
    {"query": "x", "start": -1},
    {"query": "x", "format": "rss"},  # not a parameter of this tool
])
def test_bad_conditions_are_refused_before_any_request(kw):
    with pytest.raises(ValidationError):
        S.SearchInput(**kw)


def test_record_references():
    assert S.parse_record_ref("06924/0007511552") == "06924/0007511552"
    assert S.parse_record_ref("https://irdb.nii.ac.jp/06924/0007511552") == "06924/0007511552"
    assert S.parse_record_ref("https://irdb.nii.ac.jp/06924/0007511552/?x=1") == "06924/0007511552"
    assert S.parse_record_ref("https://example.org/06924/0007511552") is None
    assert S.parse_record_ref("6924/7511552") is None

# ---------------------------------------------------------------- search


def test_search_hits_shape_and_total():
    env = search("search_hikiage_atom.xml", query="引揚", size=3)
    validate(env)
    assert env["server"] == "irdb" and env["operation"] == "search"
    assert env["result"] == {"total": 297, "returned": 3, "start": 0, "breadth": env["result"]["breadth"]}
    it = env["items"][0]
    assert it["title"]["ja"].startswith("出港地別引揚者数")
    assert it["source"]["journal_ja"] == "日本統計年鑑" and it["source"]["volume"] == "9"
    assert it["source"]["pages"] == "34-35" and it["source"]["year"] == 1959
    assert it["source"]["holding_org"] == "一橋大学"
    assert it["ids"]["url_ja"] == "https://irdb.nii.ac.jp/06924/0007511552"
    assert it["extra"]["source_uri"] == "https://d-repo.ier.hit-u.ac.jp/records/2039127"
    assert it["matched_in"] == "metadata_any_field" and it["record_type"] == "repository_item"
    assert env["receipt"]["result_ids"][0] == "irdb:06924/0007511552"
    assert env["query"]["params"]["format"] == "atom"


def test_names_are_reported_as_irdb_lists_them_not_paired():
    it = search("search_hikiage_atom.xml", query="引揚", size=1)["items"][0]
    assert it["authors"] == [
        {"ja": "厚生省援護局庶務課", "en": None},
        {"ja": None, "en": "Japan. Ministry of Health and Welfare. Relief Bureau. General Affairs Section"}]
    assert len(it["extra"]["authors_as_listed"]) == 2


def test_page_is_cut_to_size_because_irdb_ignores_other_counts():
    # count=2 was sent live and IRDB still returned 20 entries
    assert len(feed("search_hikiage_count2.xml").findall(S._ATOM + "entry")) == 20
    env = search("search_hikiage_count2.xml", query="引揚", size=2)
    assert env["result"]["returned"] == 2 and env["result"]["total"] == 297


def test_any_start_offset_is_honoured():
    first = search("search_hikiage_atom.xml", query="引揚", size=20)["items"]
    env = search("search_hikiage_start7.xml", query="引揚", start=6, size=5)
    assert env["items"][0]["ids"]["url_ja"] == first[6]["ids"]["url_ja"]
    assert "PAGING_MISMATCH" not in codes(env)


def test_second_page():
    env = search("search_hikiage_start21.xml", query="引揚", start=20, size=5)
    validate(env)
    assert env["result"]["start"] == 20 and env["result"]["returned"] == 5


def test_start_mismatch_is_flagged():
    env = search("search_hikiage_start21.xml", query="引揚", start=40)
    assert "PAGING_MISMATCH" in codes(env)


def test_zero_results():
    env = search("search_zero.xml", query="zzqqxxjjvvkk引揚zzqq")
    validate(env)
    assert env["result"]["total"] == 0 and env["items"] == []
    assert codes(env) == ["ZERO_RESULTS"]


def test_start_past_the_end_is_not_a_zero():
    env = search("search_beyond_end.xml", query="引揚", start=10000)
    assert env["result"]["total"] == 297 and env["items"] == []
    assert codes(env) == ["START_BEYOND_TOTAL"]


def test_field_search_matching():
    env = search("search_author_araragi.xml", author="蘭信三", size=20)
    validate(env)
    assert env["result"]["total"] == 22
    assert all(i["matched_in"] == "metadata_field" for i in env["items"])
    assert env["query"]["params"]["author"] == "蘭信三" and "q" not in env["query"]["params"]


def test_rss_is_reported_as_a_layout_change_not_a_zero():
    d: list = []
    assert S.read_feed(resp("search_hikiage_rss.xml"), d) is None
    assert d[0]["code"] == "UPSTREAM_LAYOUT_CHANGED"
    env = emitted(S.search_envelope(S.SearchInput(query="引揚"), None, d))
    validate(env)
    assert env["result"]["total"] == 0 and "ZERO_RESULTS" not in codes(env)


def test_html_and_error_statuses():
    d: list = []
    assert S.read_feed(httpx.Response(200, content=b"<html><body>maintenance</body>",
                                      request=httpx.Request("GET", "https://irdb.nii.ac.jp/x")), d) is None
    assert d[0]["code"] == "UPSTREAM_LAYOUT_CHANGED"
    d = []
    assert S.read_feed(resp("search_zero.xml", 503), d) is None
    assert d[0]["code"] == "HTTP_STATUS"


def test_trimming_keeps_one_call_under_the_limit(monkeypatch):
    monkeypatch.setattr(S, "MAX_RESPONSE_CHARS", 6000)
    env = search("search_hikiage_atom.xml", query="引揚", size=20)
    assert env["result"]["returned"] < 20
    assert "RECORDS_TRIMMED" in codes(env)
    assert len(env["receipt"]["result_ids"]) == env["result"]["returned"]


def test_attribution_and_coverage_name_nii_and_the_repositories():
    env = search("search_hikiage_atom.xml", query="引揚", size=1)
    assert "National Institute of Informatics" in env["attribution"]
    assert "repository" in env["attribution"]
    assert "never pages by itself" in env["coverage_note"]

# ---------------------------------------------------------------- record


def test_record_dataset_with_doi():
    env = record("record_06924_0007511552.html", "06924/0007511552")
    validate(env)
    assert env["operation"] == "get_record" and env["result"]["total"] == 1
    it = env["items"][0]
    assert it["title"]["en"].startswith("Repatriated Population by Ports")
    assert it["authors"] == [{"ja": "厚生省援護局庶務課",
                              "en": "Japan. Ministry of Health and Welfare. Relief Bureau. General Affairs Section"}]
    assert it["ids"]["doi"] == "10.50914/0002039127"
    assert it["source"]["journal_en"] == "Japan Statistical Yearbook"
    ex = it["extra"]
    assert ex["resource_type"] == "dataset" and ex["language"] == ["jpn"]
    assert ["NCID", "AN10036806"] in ex["journal"]
    assert ex["subjects"][0] == "人口移動"  # vocabulary link left out of the term
    assert ex["files"] == ["https://d-repo.ier.hit-u.ac.jp/record/2039127/files/1958_2_03_021.pdf"]
    assert env["receipt"]["result_ids"] == ["10.50914/0002039127"]


def test_record_bulletin_paper_creators_with_readings():
    env = record("record_03542_0005901383.html", "03542/0005901383")
    validate(env)
    it = env["items"][0]
    assert [a["ja"] for a in it["authors"]] == ["蘭,信三", "小倉,康嗣", "今野,日出晴"]
    assert it["extra"]["creators"][0] == [["ja", "蘭,信三"], ["ja-Kana", "アララギ,シンゾウ"]]
    assert it["source"]["journal_ja"] == "大和大学研究紀要" and it["ids"]["issn"] == "24369748"
    assert it["source"]["pages"] == "15-44" and it["source"]["year"] == 2023
    assert it["extra"]["resource_type"] == "departmental bulletin paper"
    assert env["receipt"]["result_ids"] == ["irdb:03542/0005901383"]


def test_record_not_found():
    env = record("record_notfound.html", "06924/0000000001", status=404)
    validate(env)
    assert env["items"] == [] and codes(env) == ["NOT_FOUND"]


def test_record_page_without_item_table_is_a_layout_change():
    env = emitted(S.record_envelope(S.RecordInput(record="06924/0000000001"), "06924/0000000001",
                                    resp("record_notfound.html", 200), []))
    assert codes(env) == ["UPSTREAM_LAYOUT_CHANGED"]


def test_bad_identifier_needs_no_request():
    env = emitted(S.record_envelope(S.RecordInput(record="not an id"), None, None, []))
    validate(env)
    assert codes(env) == ["BAD_IDENTIFIER"]


def test_tool_refuses_bad_identifier_without_network(monkeypatch):
    async def boom(*a, **k):
        raise AssertionError("no request should be made")
    monkeypatch.setattr(S, "_get", boom)
    import asyncio
    env = json.loads(asyncio.run(S.irdb_get_record(S.RecordInput(record="nope nope"))))
    assert codes(env) == ["BAD_IDENTIFIER"]


def test_tool_search_goes_through_transport(monkeypatch):
    seen = {}

    async def fake(url, params=None):
        seen.update(url=url, params=params)
        return resp("search_hikiage_atom.xml"), []
    monkeypatch.setattr(S, "_get", fake)
    import asyncio
    env = json.loads(asyncio.run(S.irdb_search(S.SearchInput(query="引揚", size=2))))
    assert seen["url"] == S.SEARCH_URL and seen["params"]["count"] == 20
    assert env["result"]["returned"] == 2


def test_rate_limited_is_not_a_zero(monkeypatch):
    class C:
        def __init__(self, *a, **k): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False
        async def get(self, url, params=None):
            return httpx.Response(429, request=httpx.Request("GET", url))
    monkeypatch.setattr(S.httpx, "AsyncClient", C)
    monkeypatch.setattr(S, "MIN_REQUEST_INTERVAL", 0)
    import asyncio
    env = json.loads(asyncio.run(S.irdb_search(S.SearchInput(query="引揚"))))
    assert codes(env) == ["RATE_LIMITED"] and env["result"]["total"] == 0


def test_record_keeps_every_row_in_page_order():
    page = raw("record_06924_0007511552.html").decode("utf-8")
    env = record("record_06924_0007511552.html", "06924/0007511552")
    labels = [f["label"] for f in env["items"][0]["extra"]["fields"]]
    import re
    assert labels == re.findall(r"<th>([^<]+)</th>", page)
    assert len(labels) == 17


def test_rights_are_grouped_by_list_item_not_glued():
    ex = record("record_06924_0007511552.html", "06924/0007511552")["items"][0]["extra"]
    assert ex["rights"][0] == [[None, "https://d-repo.ier.hit-u.ac.jp/statistical-yb"]]
    assert ex["rights"][1] == [["ja", "「権利情報Resource」欄のURLからご確認下さい。"]]


def test_year_comes_from_the_first_issued_date():
    ex = record("record_06924_0007511552.html", "06924/0007511552")["items"][0]
    assert ex["extra"]["dates"] == [["Issued", "1959-03-30"], ["Issued", "2026-09-02"]]
    assert ex["source"]["year"] == 1959


def test_repeated_row_labels_are_both_kept():
    page = raw("record_06924_0007511552.html").decode("utf-8").replace("<th>バージョン情報</th>", "<th>言語</th>")
    item = S.record_item("06924/0007511552", page)
    rows = [f for f in item["extra"]["fields"] if f["label"] == "言語"]
    assert len(rows) == 2 and item["extra"]["language"] == ["jpn"]


def test_creator_affiliation_stays_with_its_creator():
    page = raw("record_03542_0005901383.html").decode("utf-8")
    page = page.replace("蘭,信三", '蘭,信三 <ul><li><span class="label-field__colon">所属</span>大和大学</li></ul>', 1)
    item = S.record_item("03542/0005901383", page)
    first = item["extra"]["creators"][0]
    assert ["所属", "大和大学"] in first and ["ja-Kana", "アララギ,シンゾウ"] in first
    assert item["authors"][0] == {"ja": "蘭,信三", "en": None} and len(item["authors"]) == 3


def test_creator_given_only_as_reading_is_kept():
    assert S._person([["ja-Kana", "アララギ,シンゾウ"]]) == {"ja": "アララギ,シンゾウ", "en": None}


@pytest.mark.parametrize("pairs_,links,want", [
    ([["DOI", "https://doi.org/10.1234/abc)"]], [], ["10.1234/abc"]),
    ([["DOI", "10.1234/abc;"]], [], ["10.1234/abc"]),
    ([["JaLC", "doi:10.12345/xyz>"]], [], ["10.12345/xyz"]),
    ([], ["https://doi.org/10.1234/a?b=1"], ["10.1234/a"]),
    ([["URI", "https://example.org/x/2020.10.1234/y"]], [], []),     # not labelled a DOI
    ([["HDL", "https://hdl.handle.net/10.1234/xyz"]], ["https://hdl.handle.net/10.1234/xyz"], []),
    ([["DOI", "https://doi.org/10.50914/0002039127"], ["JaLC", "10.50914/0002039127"]], [],
     ["10.50914/0002039127"]),
])
def test_dois_only_from_doi_labels_and_links(pairs_, links, want):
    assert S.dois_from(pairs_, links) == want


def test_other_language_title_is_not_lost():
    page = raw("record_03542_0005901383.html").decode("utf-8")
    for lang in ("ja", "en"):  # the title row's two labels become zh
        page = page.replace(f'label-field label-field__colon">{lang}</span>', 'label-field label-field__colon">zh</span>', 1)
    item = S.record_item("03542/0005901383", page)
    assert item["title"]["ja"].startswith("『なぜ戦争体験を継承するのか")


def test_empty_page_with_a_total_is_not_a_clean_result():
    xml = raw("search_beyond_end.xml").replace(b"<opensearch:startIndex>10001", b"<opensearch:startIndex>1")
    d: list = []
    f = S.read_feed(httpx.Response(200, content=xml, request=httpx.Request("GET", "https://irdb.nii.ac.jp/x")), d)
    env = emitted(S.search_envelope(S.SearchInput(query="引揚"), f, d))
    assert env["items"] == [] and codes(env) == ["EMPTY_PAGE"]


def test_search_issue_issn_and_journal_slotting():
    env = search("search_author_araragi.xml", author="蘭信三", size=20)
    its = env["items"]
    with_number = [i for i in its if i["extra"]["number"]]
    assert with_number and all(i["source"]["issue"] == i["extra"]["number"] for i in with_number)
    with_issn = [i for i in its if i["extra"]["issn"]]
    assert with_issn and all(i["ids"]["issn"] == i["extra"]["issn"] for i in with_issn)
    for i in its:
        j = i["extra"]["journal"]
        if j:
            assert j in (i["source"]["journal_ja"], i["source"]["journal_en"])


def test_unreadable_entry_is_counted_and_page_stays_contiguous(monkeypatch):
    real = S.entry_item
    calls = {"n": 0}

    def flaky(e, m):
        calls["n"] += 1
        if calls["n"] == 2:
            raise ValueError("bad")
        return real(e, m)
    monkeypatch.setattr(S, "entry_item", flaky)
    env = search("search_hikiage_atom.xml", query="引揚", size=3)
    assert env["result"]["returned"] == 2 and "RECORD_UNREADABLE" in codes(env)
    assert calls["n"] == 3   # only the asked-for slice was read


def test_missing_total_is_flagged():
    xml = raw("search_hikiage_atom.xml").replace(b"<opensearch:totalResults>297</opensearch:totalResults>",
                                                 b"<opensearch:totalResults></opensearch:totalResults>")
    d: list = []
    f = S.read_feed(httpx.Response(200, content=xml, request=httpx.Request("GET", "https://irdb.nii.ac.jp/x")), d)
    env = emitted(S.search_envelope(S.SearchInput(query="引揚", size=2), f, d))
    assert "TOTAL_UNREPORTED" in codes(env) and env["result"]["total"] == 2


def test_record_other_status_is_an_error_not_absent():
    env = record("record_notfound.html", "06924/0000000001", status=503)
    assert codes(env) == ["HTTP_STATUS"]


def test_trimmed_page_fits_after_emit(monkeypatch):
    env = search("search_hikiage_atom.xml", query="引揚", size=20)
    assert len(json.dumps(env, ensure_ascii=False, separators=(",", ":"))) <= S.MAX_RESPONSE_CHARS
    if "RECORDS_TRIMMED" in codes(env):
        hint = next(d["hint"] for d in env["diagnostics"] if d["code"] == "RECORDS_TRIMMED")
        assert f"start={env['result']['returned']}" in hint


def test_requests_are_serial_and_spaced(monkeypatch):
    import asyncio
    import time as _t
    stamps = []

    class C:
        def __init__(self, *a, **k): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False
        async def get(self, url, params=None):
            stamps.append(_t.monotonic())
            return httpx.Response(200, content=b"", request=httpx.Request("GET", url))
    monkeypatch.setattr(S.httpx, "AsyncClient", C)
    monkeypatch.setattr(S, "MIN_REQUEST_INTERVAL", 0.2)

    async def two():
        await asyncio.gather(S._get(S.SEARCH_URL), S._get(S.SEARCH_URL))
    asyncio.run(two())
    # Windows on Python <= 3.12 ticks time.monotonic() at 15.6 ms, so allow two ticks.
    tol = 2 * max(_t.get_clock_info("monotonic").resolution, 0.001)
    assert len(stamps) == 2 and stamps[1] - stamps[0] >= 0.2 - tol


def test_transport_failures_are_not_zeros(monkeypatch):
    import asyncio

    for exc, code in ((httpx.ReadTimeout("t"), "READ_TIMEOUT"), (httpx.ConnectError("c"), "TRANSPORT_ERROR")):
        class C:
            def __init__(self, *a, **k): pass
            async def __aenter__(self): return self
            async def __aexit__(self, *a): return False
            async def get(self, url, params=None, _e=exc):
                raise _e
        monkeypatch.setattr(S.httpx, "AsyncClient", C)
        monkeypatch.setattr(S, "MIN_REQUEST_INTERVAL", 0)
        env = json.loads(asyncio.run(S.irdb_search(S.SearchInput(query="引揚"))))
        assert codes(env) == [code] and env["result"]["total"] == 0

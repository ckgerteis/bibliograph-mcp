"""crd: CQL building, XML shaping, text windows, envelopes, offline.

Fixtures captured live from crd.ndl.go.jp/api/refsearch on 13 Dec 2026 by
tests/crd/capture_crd.py (serial, two seconds apart); capture-log*.json records
each request and SHA256SUMS is checked first. See docs/sources/crd/README.md.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import re
from pathlib import Path

import httpx
import pytest
from pydantic import ValidationError

from bibliograph.sources.crd import server as S

FIX = Path(__file__).parent / "fixtures"
SCHEMA = json.loads((Path(__file__).parents[1] / "response-schema.json").read_text(encoding="utf-8"))
REF = "1000364268"


def raw(name: str) -> bytes:
    return (FIX / name).read_bytes()


def resp(name: str, status: int = 200) -> httpx.Response:
    return httpx.Response(status, content=raw(name), request=httpx.Request("GET", S.SEARCH_URL))


def root(name: str):
    d: list = []
    r = S.read_result_set(resp(name), d)
    assert d == []
    return r


def emitted(env: dict) -> dict:
    return json.loads(S._emit(env))


def validate(env):
    jsonschema = pytest.importorskip("jsonschema")
    jsonschema.validate(env, SCHEMA)


def codes(env):
    # RECEIPT_NOT_DEPOSITED is mediation's (no receipts folder in tests); TEXT_TRUNCATED is on
    # most answered searches and is checked where it matters
    return [d["code"] for d in env["diagnostics"] if d["code"] not in ("RECEIPT_NOT_DEPOSITED", "TEXT_TRUNCATED")]


def search(name: str, **kw) -> dict:
    return emitted(S.search_envelope(S.SearchInput(**kw), root(name), []))


def record(name: str, ref: str, **kw) -> dict:
    p = S.RecordInput(record=ref, **kw)
    ref_t = S.parse_record_ref(ref)
    d: list = []
    return emitted(S.record_envelope(p, ref_t, S.read_result_set(resp(name), d), d))


def capture_params(name: str) -> list:
    for log in sorted(FIX.glob("capture-log*.json")):
        for r in json.loads(log.read_text(encoding="utf-8"))["requests"]:
            if r["file"] == name:
                return sorted(httpx.URL(r["url"]).params.multi_items())
    raise KeyError(name)


def test_fixtures_match_their_checksums():
    lines = (FIX / "SHA256SUMS").read_text().splitlines()
    assert len(lines) >= 22
    for line in lines:
        digest, name = line.split("  ", 1)
        assert hashlib.sha256(raw(name)).hexdigest() == digest, name

# ---------------------------------------------------------------- inputs


def test_cql_and_params():
    p = S.SearchInput(query='引揚 "寮"', field="question", match="any", library_group="public",
                      created_from="2020", created_to="2020-12-31", size=20, start=20)
    assert S.cql(p) == 'question any "引揚 寮"'
    q = S.api_params(p)
    assert q["crt-date_from"] == "20200101" and q["crt-date_to"] == "20201231"
    assert q["results_num"] == 20 and q["results_get_position"] == 21 and q["lib-group"] == "public"
    assert S.cql(S.SearchInput(query="引揚", match="exact")) == 'anywhere = "引揚"'


def test_params_are_what_was_captured():
    p = S.SearchInput(query="引揚", size=20)
    sent = {k: str(v) for k, v in S.api_params(p).items() if k not in ("sort", "sort_order")}
    assert sorted(sent.items()) == capture_params("reference_hikiage_n20_p1.xml")
    p = S.SearchInput(query="引揚", created_from="20200101", created_to="20201231", size=20)
    sent = {k: str(v) for k, v in S.api_params(p).items()
            if k not in ("sort", "sort_order", "results_get_position")}
    assert sorted(sent.items()) == capture_params("reference_hikiage_crt2020.xml")


@pytest.mark.parametrize("kw", [
    dict(query="引揚", field="nosuchfield"),
    dict(query="引揚", type="profile", field="question"),
    dict(query="引揚", type="profile", sort="crt-date"),
    dict(query="引揚", type="collection", created_from="2020"),
    dict(query="引揚", created_from="2020/01"),
    dict(query='"  "'),
    dict(query="引揚", library_id="12"),
    dict(query="引揚", size=51),
])
def test_bad_conditions_are_refused_before_any_request(kw):
    with pytest.raises(ValidationError):
        S.SearchInput(**kw)


def test_record_references():
    assert S.parse_record_ref("1000364268") == ("reference", "1000364268")
    assert S.parse_record_ref("2000030589") == ("manual", "2000030589")
    assert S.parse_record_ref("3000004663") == ("collection", "3000004663")
    assert S.parse_record_ref("9000007") == ("profile", "9000007")
    assert S.parse_record_ref(
        "https://crd.ndl.go.jp/reference/detail?page=man_view&id=2000030589") == ("manual", "2000030589")
    assert S.parse_record_ref(
        "https://crd.ndl.go.jp/reference/detail?page=pro_view&id=9000007") == ("profile", "9000007")
    for bad in ("5000000000", "https://example.org/reference/detail?page=ref_view&id=1000364268",
                "https://crd.ndl.go.jp/reference/detail?page=ref_view&id=9000007", "引揚"):
        assert S.parse_record_ref(bad) is None


def test_record_params_match_the_captures():
    assert sorted((k, str(v)) for k, v in S.record_params("reference", REF).items()) == \
        capture_params(f"reference_sysid_{REF}.xml")
    assert sorted(S.record_params("profile", "9000007").items()) == \
        capture_params("profile_libid_regdate_9000007.xml")

# ---------------------------------------------------------------- search


def test_reference_hits():
    env = search("reference_hikiage_n20_p1.xml", query="引揚", size=10)
    validate(env)
    assert env["result"]["total"] == 407 and env["result"]["returned"] == 10
    assert codes(env) == []
    it = env["items"][0]
    assert it["record_type"] == "reference_case" and it["matched_in"] == "metadata_any_field"
    assert it["title"]["ja"].startswith("戦中、戦後の中国・満州・朝鮮からの引揚記録")
    assert it["source"]["holding_org"] and it["ids"]["url_ja"].startswith(S.DETAIL_URL)
    e = it["extra"]
    assert e["sys_id"] and re.fullmatch(r"\d{10}", e["sys_id"]) and e["lib_id"]
    assert e["main_text_field"] == "answer" and len(e["fields"]["answer"]) <= S.SEARCH_TEXT_CHARS
    assert all(i["authors"] == [] for i in env["items"])
    assert env["receipt"]["result_ids"][0] == "crd:" + e["sys_id"]


def test_search_hits_are_cut_and_say_so():
    env = search("reference_hikiage_n20_p1.xml", query="引揚", size=10)
    assert "TEXT_TRUNCATED" in [d["code"] for d in env["diagnostics"]]
    cut = [i for i in env["items"] if i["extra"]["bibl_count"] > S.SEARCH_BIBL]
    assert all("bibl" in i["extra"]["truncated_fields"] and len(i["extra"]["fields"]["bibl"]) == S.SEARCH_BIBL
               for i in cut)


def test_second_page_is_disjoint():
    a = {i["extra"]["sys_id"] for i in search("reference_hikiage_n20_p1.xml", query="引揚", size=20)["items"]}
    env = search("reference_hikiage_n20_p21.xml", query="引揚", size=20, start=20)
    b = {i["extra"]["sys_id"] for i in env["items"]}
    assert not (a & b) and env["result"]["start"] == 20 and "PAGING_MISMATCH" not in codes(env)


def test_paging_mismatch_is_flagged():
    env = search("reference_hikiage_n20_p21.xml", query="引揚", size=10, start=0)
    assert "PAGING_MISMATCH" in codes(env)


def test_field_and_match():
    env = search("reference_question_hikiage_ryo.xml", query="引揚者 寮", field="question")
    assert env["result"]["total"] == 3 and all(i["matched_in"] == "question" for i in env["items"])
    # 引き揚げ者寮 matched 引揚者 寮: CRD folds okurigana in its index (probed 13 Dec 2026)
    assert all("寮" in i["title"]["ja"] for i in env["items"])
    assert any("引き揚げ" in i["title"]["ja"] for i in env["items"])
    env = search("reference_hikiage_any_phrase.xml", query="引揚 復員", field="question", match="any", size=5)
    assert env["result"]["total"] == 149 and env["matching_mode"] == "cql_any"


def test_library_group_and_dates():
    env = search("reference_hikiage_academic.xml", query="引揚", library_group="academic", size=10)
    assert all("大学" in (i["source"]["holding_org"] or "") for i in env["items"])
    env = search("reference_hikiage_crt2020.xml", query="引揚", created_from="2020", created_to="2020-12-31",
                 size=20)
    assert env["result"]["total"] == 25
    assert {i["source"]["year"] for i in env["items"]} == {2020}


@pytest.mark.parametrize("name,kw,rtype,main", [
    ("manual_hikiage.xml", dict(type="manual"), "research_guide", "guide"),
    ("collection_hikiage.xml", dict(type="collection"), "special_collection", "outline"),
    ("profile_kobunsho.xml", dict(type="profile", query="公文書"), "library_profile", "feature"),
])
def test_other_types(name, kw, rtype, main):
    env = search(name, **{"query": "引揚", **kw})
    validate(env)
    assert env["items"] and all(i["record_type"] == rtype for i in env["items"])
    assert all(i["extra"]["main_text_field"] == main for i in env["items"])
    if rtype == "library_profile":
        assert all(i["extra"]["sys_id"] is None and i["extra"]["lib_id"] for i in env["items"])
        assert env["receipt"]["result_ids"][0].startswith("crd:lib/")
        assert env["items"][0]["title"]["ja"] == env["items"][0]["source"]["holding_org"]


def test_manual_search_stays_small_though_one_guide_is_huge():
    env = search("manual_hikiage.xml", query="引揚", type="manual", size=17)
    assert len(raw("manual_hikiage.xml")) > 900_000
    assert len(json.dumps(env, ensure_ascii=False)) < S.MAX_RESPONSE_CHARS + 2000


def test_zero_results():
    env = search("reference_zero.xml", query="zzqqxxjjvvkk")
    validate(env)
    assert env["result"]["total"] == 0 and codes(env) == ["ZERO_RESULTS"]


def test_start_past_the_end():
    env = search("reference_beyond_end.xml", query="引揚", size=20, start=100000)
    assert codes(env) == ["START_BEYOND_TOTAL"] and env["result"]["total"] == 407


def test_empty_page_with_a_total():
    r = root("reference_beyond_end.xml")
    r.find("results_get_position").text = "1"
    env = emitted(S.search_envelope(S.SearchInput(query="引揚"), r, []))
    assert codes(env) == ["EMPTY_PAGE"]


@pytest.mark.parametrize("name,code", [("error_unknown_field.xml", "0502"),
                                       ("error_all_with_field.xml", "0309"),
                                       ("error_no_query.xml", "0101"),
                                       ("profile_libid_only_9000007.xml", "0101")])
def test_refusals_are_typed_not_zeros(name, code):
    d: list = []
    assert S.read_result_set(resp(name), d) is None
    assert [x["code"] for x in d] == ["QUERY_REJECTED"] and code in d[0]["message"]
    env = emitted(S.search_envelope(S.SearchInput(query="引揚"), None, d))
    validate(env)
    assert "ZERO_RESULTS" not in codes(env)


@pytest.mark.parametrize("body,status", [(b"<html>maintenance</html>", 200),
                                         (b"<not-xml", 200),
                                         (None, 503)])
def test_other_answers_are_not_zeros(body, status):
    content = raw("rss_hikiage_n5.xml") if body is None else body
    d: list = []
    assert S.read_result_set(httpx.Response(status, content=content, request=httpx.Request("GET", S.SEARCH_URL)), d) is None
    assert [x["code"] for x in d] == (["HTTP_STATUS"] if status != 200 else ["UPSTREAM_LAYOUT_CHANGED"])


def test_rss_is_not_read_as_a_result_set():
    d: list = []
    assert S.read_result_set(resp("rss_hikiage_n5.xml"), d) is None
    assert [x["code"] for x in d] == ["UPSTREAM_LAYOUT_CHANGED"]


def test_unreadable_record_is_counted(monkeypatch):
    real = S.make_record
    calls = {"n": 0}

    def flaky(*a, **k):
        calls["n"] += 1
        if calls["n"] == 2:
            raise ValueError("odd")
        return real(*a, **k)
    monkeypatch.setattr(S, "make_record", flaky)
    env = search("reference_hikiage_n20_p1.xml", query="引揚", size=3)
    assert env["result"]["returned"] == 2 and "RECORD_UNREADABLE" in codes(env)


def test_trimming_fits_after_emit(monkeypatch):
    monkeypatch.setattr(S, "MAX_RESPONSE_CHARS", 9000)
    env = search("reference_hikiage_n20_p1.xml", query="引揚", size=20)
    assert "RECORDS_TRIMMED" in codes(env)
    assert len(json.dumps(env, ensure_ascii=False, separators=(",", ":"))) <= 9000
    hint = next(d["hint"] for d in env["diagnostics"] if d["code"] == "RECORDS_TRIMMED")
    assert hint == f"Ask again with start={env['result']['returned']}."


def test_terms_in_every_envelope():
    env = search("reference_zero.xml", query="zzqqxxjjvvkk")
    assert "contributed" in env["attribution"] and "API 2.0" in env["attribution"]
    assert "no economic" in env["coverage_note"] and "paid work" in env["coverage_note"]

# ---------------------------------------------------------------- records


def test_reference_record_in_full():
    env = record(f"reference_sysid_{REF}.xml", REF)
    validate(env)
    it = env["items"][0]
    assert it["title"]["ja"] == "赤坂にあった引揚者寮、引揚者住宅について知りたい。"
    e = it["extra"]
    assert e["sys_id"] == REF and e["solved"] is True and e["bibl_count"] == 4
    assert len(e["fields"]["bibl"]) == 4 and e["fields"]["bibl"][0]["note"] == "P.1426-1427"
    assert e["fields"]["answer"].endswith("（2020年3月更新）")
    assert e["text_window"]["next_offset"] is None and e["truncated_fields"] == []
    assert e["keywords"][:1] == ["引揚者（ヒキアゲ　シャ）"]
    assert codes(env) == ["OK"] and env["receipt"]["result_ids"] == ["crd:" + REF]


def test_long_guide_is_read_in_windows():
    env = record("manual_sysid_2000030589.xml", "2000030589")
    w = env["items"][0]["extra"]["text_window"]
    assert w == {"field": "guide", "offset": 0, "returned": S.RECORD_TEXT_CHARS,
                 "total_chars": 63144, "next_offset": S.RECORD_TEXT_CHARS}
    assert codes(env) == ["TEXT_WINDOW"]
    hint = next(d["hint"] for d in env["diagnostics"] if d["code"] == "TEXT_WINDOW")
    assert f"text_offset={S.RECORD_TEXT_CHARS}" in hint
    last = record("manual_sysid_2000030589.xml", "2000030589", text_offset=60000)
    w2 = last["items"][0]["extra"]["text_window"]
    assert w2["returned"] == 3144 and w2["next_offset"] is None
    full = S._t(S._records(root("manual_sysid_2000030589.xml"), "manual")[0].find("guide"))
    assert last["items"][0]["extra"]["fields"]["guide"] == full[60000:]
    past = record("manual_sysid_2000030589.xml", "2000030589", text_offset=70000)
    assert codes(past) == ["OFFSET_BEYOND_TEXT"]


def test_collection_and_profile_records():
    env = record("collection_sysid_3000004663.xml", "3000004663")
    assert env["items"][0]["record_type"] == "special_collection"
    assert env["items"][0]["extra"]["sys_id"] == "3000004663"
    env = record("profile_libid_regdate_9000007.xml", "9000007")
    validate(env)
    it = env["items"][0]
    assert it["title"]["ja"] == "川崎市公文書館" and it["extra"]["lib_id"] == "9000007"
    assert env["receipt"]["result_ids"] == ["crd:lib/9000007"]


def test_unknown_record_is_not_found():
    env = record("reference_sysid_unknown.xml", "1999999999")
    validate(env)
    assert codes(env) == ["NOT_FOUND"] and env["items"] == []


def test_bad_identifier_needs_no_request(monkeypatch):
    def boom(*a, **k):
        raise AssertionError("no request expected")
    monkeypatch.setattr(S, "_get", boom)
    env = json.loads(asyncio.run(S.crd_get_record(S.RecordInput(record="https://example.org/x?id=1"))))
    validate(env)
    assert codes(env) == ["BAD_IDENTIFIER"]

# ---------------------------------------------------------------- transport


class _Client:
    def __init__(self, answer):
        self.answer = answer

    def __call__(self, *a, **k):
        return self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def get(self, url, params=None):
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer(url, params)


def test_search_tool_sends_the_params(monkeypatch):
    seen = {}

    def answer(url, params):
        seen.update(url=url, params=params)
        return httpx.Response(200, content=raw("reference_hikiage_n20_p1.xml"), request=httpx.Request("GET", url))
    monkeypatch.setattr(S.httpx, "AsyncClient", _Client(answer))
    monkeypatch.setattr(S, "MIN_REQUEST_INTERVAL", 0)
    env = json.loads(asyncio.run(S.crd_search(S.SearchInput(query="引揚", size=2))))
    assert seen["url"] == S.SEARCH_URL and seen["params"]["query"] == 'anywhere all "引揚"'
    assert env["result"]["returned"] == 2 and env["query"]["params"]["type"] == "reference"


def test_record_tool_reads_a_profile(monkeypatch):
    seen = {}

    def answer(url, params):
        seen.update(params=params)
        return httpx.Response(200, content=raw("profile_libid_regdate_9000007.xml"), request=httpx.Request("GET", url))
    monkeypatch.setattr(S.httpx, "AsyncClient", _Client(answer))
    monkeypatch.setattr(S, "MIN_REQUEST_INTERVAL", 0)
    env = json.loads(asyncio.run(S.crd_get_record(S.RecordInput(
        record="https://crd.ndl.go.jp/reference/detail?page=pro_view&id=9000007"))))
    assert seen["params"]["lib-id"] == "9000007" and env["items"][0]["record_type"] == "library_profile"


def test_rate_limit_is_not_a_zero(monkeypatch):
    monkeypatch.setattr(S.httpx, "AsyncClient", _Client(
        lambda url, params: httpx.Response(429, text="Too Many Requests", request=httpx.Request("GET", url))))
    monkeypatch.setattr(S, "MIN_REQUEST_INTERVAL", 0)
    env = json.loads(asyncio.run(S.crd_search(S.SearchInput(query="引揚"))))
    validate(env)
    assert codes(env) == ["RATE_LIMITED"]


@pytest.mark.parametrize("exc,code", [(httpx.ReadTimeout("t"), "READ_TIMEOUT"),
                                      (httpx.ConnectError("c"), "TRANSPORT_ERROR")])
def test_transport_failures_are_not_zeros(monkeypatch, exc, code):
    monkeypatch.setattr(S.httpx, "AsyncClient", _Client(exc))
    monkeypatch.setattr(S, "MIN_REQUEST_INTERVAL", 0)
    env = json.loads(asyncio.run(S.crd_search(S.SearchInput(query="引揚"))))
    assert codes(env) == [code]


def test_requests_are_serial_and_spaced(monkeypatch):
    import time as _t
    stamps = []

    def answer(url, params):
        stamps.append(_t.monotonic())
        return httpx.Response(200, content=raw("reference_zero.xml"), request=httpx.Request("GET", url))
    monkeypatch.setattr(S.httpx, "AsyncClient", _Client(answer))
    monkeypatch.setattr(S, "MIN_REQUEST_INTERVAL", 0.2)

    async def two():
        await asyncio.gather(S._get({"a": 1}), S._get({"b": 2}))
    asyncio.run(two())
    # Windows on Python <= 3.12 ticks time.monotonic() at 15.6 ms, so allow two ticks.
    tol = 2 * max(_t.get_clock_info("monotonic").resolution, 0.001)
    assert stamps[1] - stamps[0] >= 0.2 - tol


def test_configured_spacing_is_two_seconds():
    src = Path(S.__file__).read_text(encoding="utf-8")
    assert re.search(r"^MIN_REQUEST_INTERVAL = 2\.0\b", src, re.M)

# ---------------------------------------------------------------- after the independent review


def test_default_sort_params_are_what_was_captured():
    p = S.SearchInput(query="引揚", size=20)
    assert sorted((k, str(v)) for k, v in S.api_params(p).items()) == \
        capture_params("reference_hikiage_n20_p1_sorted.xml")
    # an explicit fit desc gives the same records, two tied pairs swapped
    a = [i["extra"]["sys_id"] for i in search("reference_hikiage_n20_p1.xml", query="引揚", size=20)["items"]]
    b = [i["extra"]["sys_id"] for i in search("reference_hikiage_n20_p1_sorted.xml", query="引揚", size=20)["items"]]
    assert set(a) == set(b) and a != b


def test_exact_match_and_one_library():
    p = S.SearchInput(query="引揚者", match="exact", size=20)
    assert sorted((k, str(v)) for k, v in S.api_params(p).items()) == \
        capture_params("reference_exact_hikiagesha.xml")
    assert search("reference_exact_hikiagesha.xml", query="引揚者", match="exact")["result"]["total"] == 94
    env = search("reference_hikiage_libid_2300158.xml", query="引揚", library_id="2300158")
    assert env["result"]["total"] == 1 and env["items"][0]["extra"]["lib_id"] == "2300158"


def test_query_cannot_end_the_quoted_term():
    assert S.cql(S.SearchInput(query='a\\ "b" \x07c')) == 'anywhere all "a b c"'


@pytest.mark.parametrize("kw", [dict(created_from="2020-02-30"), dict(created_from="２０２０"),
                                dict(created_from="2021", created_to="2020")])
def test_dates_are_checked(kw):
    with pytest.raises(ValidationError):
        S.SearchInput(query="引揚", **kw)


def test_page_type_must_agree_with_the_number():
    assert S.parse_record_ref("https://crd.ndl.go.jp/reference/detail?page=ref_view&id=2000030589") is None
    assert S.parse_record_ref("１０００３６４２６８") is None


def test_ndc_keeps_its_edition():
    eds = set()
    for name in ("reference_hikiage_n20_p1.xml", "reference_hikiage_n20_p21.xml", "manual_hikiage.xml"):
        r = root(name)
        rtype = "manual" if name.startswith("manual") else "reference"
        for rec in S._records(r, rtype):
            it, _ = S.make_record(rtype, rec, "x", text_limit=10, other_limit=10)
            for n in it["extra"]["ndc"]:
                assert set(n) == {"value", "edition"} and n["value"]
                eds.add(n["edition"])
    assert {"8", "9", "10"} <= eds


def test_unreported_total_is_not_a_zero():
    r = root("reference_zero.xml")
    r.remove(r.find("hit_num"))
    env = emitted(S.search_envelope(S.SearchInput(query="x"), r, []))
    assert "TOTAL_UNREPORTED" in codes(env) and "ZERO_RESULTS" not in codes(env)


def test_solved_and_complete_flags():
    env = search("reference_hikiage_n20_p1.xml", query="引揚", size=20)
    flags = {i["extra"].get("solved") for i in env["items"]}
    assert True in flags
    env = search("manual_hikiage.xml", query="引揚", type="manual", size=17)
    assert {i["extra"].get("complete") for i in env["items"]} >= {False}


def test_text_offset_is_in_the_receipt_basis():
    a = record("manual_sysid_2000030589.xml", "2000030589")
    b = record("manual_sysid_2000030589.xml", "2000030589", text_offset=12000)
    assert a["receipt"]["query_hash"] != b["receipt"]["query_hash"]


def test_result_ids_follow_trimming(monkeypatch):
    monkeypatch.setattr(S, "MAX_RESPONSE_CHARS", 9000)
    env = search("reference_hikiage_n20_p1.xml", query="引揚", size=20)
    assert len(env["receipt"]["result_ids"]) == env["result"]["returned"] == len(env["items"])


def test_every_record_of_every_fixture_reads():
    for name, rtype in (("reference_hikiage_n20_p1.xml", "reference"), ("reference_hikiage_n20_p21.xml", "reference"),
                        ("manual_hikiage.xml", "manual"), ("collection_hikiage.xml", "collection"),
                        ("profile_kobunsho.xml", "profile")):
        for rec in S._records(root(name), rtype):
            it, _ = S.make_record(rtype, rec, "x", text_limit=300, other_limit=150, bibl_limit=3, compact=True)
            assert it["title"]["ja"] and it["source"]["holding_org"] and it["ids"]["url_ja"]


def test_terms_in_error_and_record_envelopes():
    d: list = []
    S.read_result_set(resp("error_no_query.xml"), d)
    for env in (emitted(S.search_envelope(S.SearchInput(query="x"), None, d)),
                record(f"reference_sysid_{REF}.xml", REF)):
        assert "no economic" in env["coverage_note"] and "contributed" in env["attribution"]

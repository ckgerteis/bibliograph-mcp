"""jdcat: response size (5 December 2026). No network.

A default jdcat_search for 青年団 returned 20 records in some 61,000 characters
of indented JSON, over what the client accepts from one tool call, and the
answer was set aside unread. The default page is now 10 records and the text
sent to the client is compact JSON with the same envelope.
"""
from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

from bibliograph.sources.jdcat import server as S

FIX = Path(__file__).parent / "fixtures"


def _payload(n: int) -> dict:
    """The captured 勤労青少年 response, its hits repeated to n records."""
    p = json.loads((FIX / "search_kinro_seishonen.json").read_text(encoding="utf-8"))
    hits = p["hits"]["hits"]
    p["hits"]["hits"] = [copy.deepcopy(hits[i % len(hits)]) for i in range(n)]
    p["hits"]["total"] = n
    return p


@pytest.fixture(autouse=True)
def _no_ledger(monkeypatch):
    # emit() deposits to the receipt ledger when one is configured; not here.
    monkeypatch.delenv("MCP_RECEIPT_DIR", raising=False)


def test_default_page_is_ten():
    assert S.SearchInput(query="青年団").size == S.DEFAULT_RECORDS == 10


def test_maximum_unchanged():
    assert S.SearchInput(query="青年団", size=S.MAX_RECORDS).size == 50


def test_emitted_text_is_compact_and_lossless():
    env = S.search_envelope(S.SearchInput(query="勤労青少年"), _payload(10), [])
    text = S._emit(copy.deepcopy(env))
    assert "\n" not in text
    back = json.loads(text)
    assert back["items"] == json.loads(json.dumps(env["items"], ensure_ascii=False))
    assert back["facets"] == env["facets"]


def test_default_page_fits_one_tool_call():
    env = S.search_envelope(S.SearchInput(query="勤労青少年"), _payload(10), [])
    assert len(S._emit(env)) < 25_000


def test_compact_is_much_smaller_than_indented():
    env = S.search_envelope(S.SearchInput(query="勤労青少年", size=20), _payload(20), [])
    indented = json.dumps(env, ensure_ascii=False, indent=2)
    assert len(S._emit(copy.deepcopy(env))) < 0.75 * len(indented)


def _with_facet(n: int) -> dict:
    p = _payload(10)
    p["aggregations"] = {"Time Period(s)": {"Time Period(s)": {
        "buckets": [{"key": f"{1900 + i}", "doc_count": i} for i in range(n)],
        "sum_other_doc_count": 7}}}
    return p


def test_facets_keep_their_largest_buckets():
    # 朝鮮 (5 Dec 2026) returned 772 Time Period(s) buckets: 37,790 characters of facets.
    env = S.search_envelope(S.SearchInput(query="朝鮮"), _with_facet(772), [])
    b = env["facets"]["Time Period(s)"]["buckets"]
    assert len(b) == S.MAX_FACET_BUCKETS
    assert [x["count"] for x in b] == sorted((x["count"] for x in b), reverse=True)
    assert b[0]["count"] == 771
    assert env["facets"]["Time Period(s)"]["other_count"] == 7  # JDCat's figure, untouched
    d = [x for x in env["diagnostics"] if x["code"] == "FACETS_TRUNCATED"]
    assert d and "Time Period(s) 20 of 772" in d[0]["message"]


def test_small_facets_untouched_and_no_diagnostic():
    env = S.search_envelope(S.SearchInput(query="朝鮮"), _with_facet(5), [])
    assert len(env["facets"]["Time Period(s)"]["buckets"]) == 5
    assert not any(x["code"] == "FACETS_TRUNCATED" for x in env["diagnostics"])


def test_filter_check_still_sees_every_bucket():
    # A label beyond the 20 kept must not be reported as unknown.
    pl = _payload(10)
    pl["aggregations"] = {"Topic": {"Topic": {
        "buckets": [{"key": f"topic{i}", "doc_count": 1000 - i} for i in range(249)],
        "sum_other_doc_count": 0}}}
    env = S.search_envelope(S.SearchInput(query="朝鮮", topic=["topic200"]), pl, [])
    assert len(env["facets"]["Topic"]["buckets"]) == S.MAX_FACET_BUCKETS
    assert not any(x["code"] == "FILTER_LABEL_NOT_IN_FACETS" for x in env["diagnostics"])
    env = S.search_envelope(S.SearchInput(query="朝鮮", topic=["no such topic"]), pl, [])
    assert any(x["code"] == "FILTER_LABEL_NOT_IN_FACETS" for x in env["diagnostics"])


def test_trimmed_envelope_still_validates():
    jsonschema = pytest.importorskip("jsonschema")
    schema = json.loads((Path(__file__).parents[1] / "response-schema.json").read_text(encoding="utf-8"))
    env = S.search_envelope(S.SearchInput(query="朝鮮"), _with_facet(772), [])
    jsonschema.validate(env, schema)

# ---- second cross-check (Fable), same day ----

def test_page_over_budget_loses_trailing_records(monkeypatch):
    monkeypatch.setattr(S, "MAX_RESPONSE_CHARS", 6_000)
    env = S.search_envelope(S.SearchInput(query="朝鮮"), _payload(10), [])
    kept = len(env["items"])
    assert 1 <= kept < 10
    assert len(json.dumps(env, ensure_ascii=False, separators=(",", ":"))) <= 6_000 or kept == 1
    d = [x for x in env["diagnostics"] if x["code"] == "RECORDS_TRIMMED"]
    assert d and f"Returned {kept} of the 10" in d[0]["message"]
    assert f"size={kept}" in d[0]["hint"] and "page=2" in d[0]["hint"]


def test_page_within_budget_is_whole():
    env = S.search_envelope(S.SearchInput(query="勤労青少年"), _payload(3), [])
    assert len(env["items"]) == 3
    assert not any(x["code"] == "RECORDS_TRIMMED" for x in env["diagnostics"])


def test_largest_page_stays_within_one_tool_call():
    env = S.search_envelope(S.SearchInput(query="朝鮮", size=50), _payload(50), [])
    assert len(S._emit(env)) < 25_000


def test_emitted_text_validates_and_deposits(tmp_path, monkeypatch):
    jsonschema = pytest.importorskip("jsonschema")
    schema = json.loads((Path(__file__).parents[1] / "response-schema.json").read_text(encoding="utf-8"))
    monkeypatch.setenv("MCP_RECEIPT_DIR", str(tmp_path))
    text = S._emit(S.search_envelope(S.SearchInput(query="朝鮮"), _with_facet(772), []))
    jsonschema.validate(json.loads(text), schema)
    assert any(tmp_path.rglob("*"))  # the ledger was written through the compact emit


def test_facet_ties_keep_source_order():
    f = {"T": {"buckets": [{"label": f"b{i}", "count": 5} for i in range(30)], "other_count": 0}}
    out, cut = S._trim_facets(f)
    assert [b["label"] for b in out["T"]["buckets"]] == [f"b{i}" for i in range(20)]
    assert cut == [("T", 20, 30)]

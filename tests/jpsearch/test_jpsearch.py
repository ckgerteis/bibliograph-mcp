"""jpsearch: shaping, filters, diagnostics and envelope schema, offline.

Fixtures were captured live from the jpsearch.go.jp origin on 9 Dec 2026 and
checked byte-for-byte by SHA-256 after transfer.
"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path

import httpx
import pytest
from pydantic import ValidationError

from bibliograph.sources.jpsearch import server as S

FIX = Path(__file__).parent / "fixtures"
SCHEMA = json.loads((Path(__file__).parents[1] / "response-schema.json").read_text(encoding="utf-8"))


def fx(name):
    return (FIX / name).read_text(encoding="utf-8")


def validate(env):
    jsonschema = pytest.importorskip("jsonschema")
    jsonschema.validate(env, SCHEMA)


def run(coro):
    return asyncio.run(coro)


def fake(monkeypatch, status, body):
    calls = []

    async def _get(url, params=None):
        calls.append((url, params))
        return httpx.Response(status, text=body, request=httpx.Request("GET", url)), []
    monkeypatch.setattr(S, "_get", _get)
    return calls


# ------------------------------------------------------------------ inputs

def test_preset_and_databases_are_ored_without_duplicates():
    p = S.SearchInput(query="輿地", preset="reference", databases=["nij16", "ryukoku"], iiif_only=True,
                      rights="pdm", item_type="map", era="edo", size=5, start=10)
    pairs = S.search_params(p)
    assert ("keyword", "輿地") in pairs and ("from", "10") in pairs and ("size", "5") in pairs
    assert [v for k, v in pairs if k == "f-db"] == ["nij16", "nij19", "nij11", "ryukoku"]
    assert ("f-contents", "iiif") in pairs and ("f-rights", "pdm") in pairs
    assert ("f-type", "map") in pairs and ("f-tempo", "edo") in pairs


@pytest.mark.parametrize("bad", [
    dict(query=""),                                  # empty query needs a restriction
    dict(query="x", rights="pd"),                    # unknown rights code
    dict(query="x", item_type="maps"),
    dict(query="x", era="tokugawa"),
    dict(query="x", start=1990, size=20),            # past the 2,000 window
    dict(query="x", size=51),
    dict(query="x", databases=["ryu koku"]),
    dict(query="x", preset="nosuch"),
])
def test_bad_inputs_are_refused(bad):
    with pytest.raises(ValidationError):
        S.SearchInput(**bad)


def test_empty_query_allowed_with_a_preset():
    p = S.SearchInput(preset="rare_books_maps")
    assert not any(k == "keyword" for k, _ in S.search_params(p))


def test_every_preset_id_is_a_known_database_with_a_name():
    ids = [d for p in S.PRESETS.values() for d in p["databases"]]
    assert len(ids) == len(set(ids)) == 46
    assert all(S.KNOWN_DATABASES[d] for d in ids)


@pytest.mark.parametrize("raw,want", [
    ("ryukoku-R100000135_I000000494_00", "ryukoku-R100000135_I000000494_00"),
    ("https://jpsearch.go.jp/item/ryukoku-R100000135_I000000494_00", "ryukoku-R100000135_I000000494_00"),
    ("https://jpsearch.go.jp/item/tfam_art_db-1232.json", "tfam_art_db-1232"),
    ("https://jpsearch.go.jp/en/item/cobas-127996?x=1", "cobas-127996"),
    ("not an id", None),
    ("https://example.org/item/x-1", None),
])
def test_parse_item_id(raw, want):
    assert S.parse_item_id(raw) == want


# ------------------------------------------------------------------ search

def test_search_envelope_from_live_fixture(monkeypatch):
    calls = fake(monkeypatch, 200, fx("search_yochi_ryukoku_ukansai_iiif.json"))
    p = S.SearchInput(query="輿地", databases=["ryukoku", "ukansai"], iiif_only=True, size=2)
    env = json.loads(run(S.jpsearch_search(p)))
    validate(env)
    assert calls[0][0] == S.SEARCH_URL
    assert env["result"]["total"] == 17 and env["result"]["returned"] == 2
    it = env["items"][0]
    assert it["title"]["ja"] == "輿地学課程"
    assert it["ids"]["fulltext_url"] == "https://www.iiif.ku-orcas.kansai-u.ac.jp/iiif/books/0824/manifest.json"
    assert it["ids"]["url_ja"] == "https://www.iiif.ku-orcas.kansai-u.ac.jp/books/0824"
    assert it["extra"]["rights"] == {"code": "pdm", "label_ja": "PDM", "gloss_en": "Public Domain Mark"}
    assert it["extra"]["database_name"] == "関西大学デジタルアーカイブ"
    assert it["extra"]["ndlsearch_url"] == "https://ndlsearch.ndl.go.jp/books/R100000114-I0824"
    assert it["extra"]["extent"] == ["23.8cm×15.0cm ; 57丁"]
    assert it["source"]["holding_org"] == "関西大学デジタルアーカイブ"
    db = {b["label"]: b["count"] for b in env["facets"]["db"]["buckets"]}
    assert db == {"ukansai": 9, "ryukoku": 8}
    codes = {d["code"] for d in env["diagnostics"]}
    assert "RIGHTS_ARE_PARTNER_CODES" in codes and "DATABASE_NO_HITS" not in codes
    assert env["receipt"]["result_ids"] == ["jpsearch:ukansai-R100000114_I000001681_00",
                                            "jpsearch:ukansai-R100000114_I000001683_00"]


def test_requested_database_with_no_hits_is_named(monkeypatch):
    fake(monkeypatch, 200, fx("search_yochi_ryukoku_ukansai_iiif.json"))
    p = S.SearchInput(query="輿地", databases=["ryukoku", "ukansai", "doshisha"], size=2)
    env = json.loads(run(S.jpsearch_search(p)))
    d = next(d for d in env["diagnostics"] if d["code"] == "DATABASE_NO_HITS")
    assert "doshisha" in d["message"] and "1 of the 3" in d["message"]


def test_zero_result_with_databases_points_at_id_check(monkeypatch):
    fake(monkeypatch, 200, fx("search_zero.json"))
    env = json.loads(run(S.jpsearch_search(S.SearchInput(query="zzqqxxnotaword", databases=["nosuchdb"]))))
    validate(env)
    z = next(d for d in env["diagnostics"] if d["code"] == "ZERO_RESULTS")
    assert "jpsearch_database" in z["hint"]
    assert env["result"]["total"] == 0 and env["items"] == []


def test_http_error_is_not_a_zero(monkeypatch):
    fake(monkeypatch, 500, "oops")
    env = json.loads(run(S.jpsearch_search(S.SearchInput(query="輿地"))))
    validate(env)
    codes = {d["code"] for d in env["diagnostics"]}
    assert "HTTP_STATUS" in codes and "ZERO_RESULTS" not in codes


def test_shape_change_is_reported(monkeypatch):
    fake(monkeypatch, 200, '{"hits": []}')
    env = json.loads(run(S.jpsearch_search(S.SearchInput(query="輿地"))))
    assert any(d["code"] == "API_ERROR" for d in env["diagnostics"])


def test_large_window_and_trim(monkeypatch):
    payload = json.loads(fx("search_yochi_ryukoku_ukansai_iiif.json"))
    rec = payload["list"][0]
    rec["common"]["description"] = "長" * 2000
    payload["list"] = [json.loads(json.dumps(rec)) for _ in range(50)]
    payload["hit"] = 6822
    fake(monkeypatch, 200, json.dumps(payload, ensure_ascii=False))
    env = json.loads(run(S.jpsearch_search(S.SearchInput(query="輿地", size=50))))
    validate(env)
    codes = {d["code"] for d in env["diagnostics"]}
    assert {"WINDOW_LIMITED", "RECORDS_TRIMMED"} <= codes
    assert env["result"]["returned"] == len(env["items"]) < 50
    assert len(json.dumps(env, ensure_ascii=False, separators=(",", ":"))) < S.MAX_RESPONSE_CHARS + 4000
    assert env["items"][0]["extra"]["description_truncated"] is True


# ------------------------------------------------------------------ item, database, presets

def test_get_item_kangnido(monkeypatch):
    calls = fake(monkeypatch, 200, fx("item_kangnido.json"))
    env = json.loads(run(S.jpsearch_get_item(S.ItemInput(
        item="https://jpsearch.go.jp/item/ryukoku-R100000135_I000000494_00"))))
    validate(env)
    assert calls[0][0].endswith("/api/item/ryukoku-R100000135_I000000494_00")
    it = env["items"][0]
    assert it["title"]["ja"] == "混一疆理歴代国都之図"
    assert it["title"]["romanized"] == "Konitsu kyōri rekidai kokuto no zu"  # as the holder supplied it
    assert it["ids"]["fulltext_url"] == "https://da.library.ryukoku.ac.jp/iiif/130090/1/manifest.json"
    assert "請求記号：021.1-103-1" in it["extra"]["source_descriptions"]
    assert it["extra"]["extent"] == ["151.0×163.0(cm)", "1（軸）"]
    assert it["extra"]["rights"]["code"] == "nocr_cont"
    assert it["extra"]["source_record"]["dcndl:BibResource"]["dcndl:edition-s"] == "掛物"


def test_get_item_not_found(monkeypatch):
    fake(monkeypatch, 404, fx("item_not_found.json"))
    env = json.loads(run(S.jpsearch_get_item(S.ItemInput(item="ryukoku-NOSUCH_000"))))
    validate(env)
    assert env["items"] == [] and env["diagnostics"][0]["code"] == "NOT_FOUND"


def test_get_item_bad_identifier_makes_no_request(monkeypatch):
    calls = fake(monkeypatch, 200, "{}")
    env = json.loads(run(S.jpsearch_get_item(S.ItemInput(item="not an id"))))
    validate(env)
    assert calls == [] and env["diagnostics"][0]["code"] == "BAD_IDENTIFIER"


def test_database_ryukoku(monkeypatch):
    fake(monkeypatch, 200, fx("database_ryukoku.json"))
    env = json.loads(run(S.jpsearch_database(S.DatabaseInput(database="ryukoku"))))
    validate(env)
    ex = env["items"][0]["extra"]
    assert env["items"][0]["title"]["ja"] == "龍谷大学図書館 貴重資料画像データベース 「龍谷蔵」"
    assert ex["record_count"] == 6927
    assert ex["contents_rights"]["code"] == "nocr_cont"
    assert ex["contents_rights_statement"]["ja_links"] == ["https://da.library.ryukoku.ac.jp/support2.html"]
    assert ex["metadata_rights_statement"]["ja"] == "CC0"
    assert ex["thumbnail_rights_statement"]["en"] == "No Copyright - Contractual Restrictions"
    assert ex["in_presets"] == ["rare_books_maps"]


def test_database_unknown_403_is_reported_as_not_found(monkeypatch):
    fake(monkeypatch, 403, fx("database_unknown_403.json"))
    env = json.loads(run(S.jpsearch_database(S.DatabaseInput(database="nosuchdb"))))
    validate(env)
    d = env["diagnostics"][0]
    assert d["code"] == "NOT_FOUND" and "403" in d["message"]


def test_presets_offline():
    env = json.loads(run(S.jpsearch_presets()))
    validate(env)
    names = [i["extra"]["preset"] for i in env["items"]]
    assert names == ["rare_books_maps", "modern_japan", "reference"]
    assert sum(len(i["extra"]["databases"]) for i in env["items"]) == 46

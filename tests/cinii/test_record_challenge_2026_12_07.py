"""cinii_get_record when CiNii challenges the record page (7 December 2026).

From 4 Dec 2026 cir.nii.ac.jp/crid/<id>.json answered HTTP 202 with an empty
body and the header x-amzn-waf-action: challenge. 202 is under 400, so the
tool parsed the empty body and reported "CiNii did not return a JSON record
for this identifier. Confirm the CRID identifies an indexed record": every
lookup failed and the message blamed the identifier. The search API is not
challenged, so the record is now returned in its search-result form, found
by its own identifier, and flagged. The challenge is never answered.
"""
import asyncio
import json

import httpx
import pytest

from bibliograph.sources.cinii import server as S

CRID = "1970304959829913482"
HIT = {"@id": f"https://cir.nii.ac.jp/crid/{CRID}", "title": "日本の借地", "dc:type": "Book",
       "link": {"@id": f"https://cir.nii.ac.jp/crid/{CRID}"},
       "dc:identifier": [{"@type": "cir:NCID", "@value": "BN13497075"}]}
OTHER = {"@id": "https://cir.nii.ac.jp/crid/1030003658360755715", "title": "someone",
         "dc:type": "Researcher", "link": {"@id": "https://cir.nii.ac.jp/crid/1030003658360755715"}}


@pytest.fixture
def web(monkeypatch):
    box = {"record": None, "search": [], "calls": []}

    def handler(req):
        box["calls"].append(str(req.url))
        if "/crid/" in req.url.path:
            if box["record"] is None:  # the challenge
                return httpx.Response(202, content=b"", headers={"x-amzn-waf-action": "challenge",
                                                                  "content-type": "text/html"})
            return httpx.Response(200, json=box["record"])
        return httpx.Response(200, json={"opensearch:totalResults": str(len(box["search"])),
                                         "items": box["search"]})
    orig = httpx.AsyncClient.__init__

    def init(self, *a, **k):
        k["transport"] = httpx.MockTransport(handler)
        orig(self, *a, **k)
    monkeypatch.setattr(httpx.AsyncClient, "__init__", init)
    monkeypatch.setattr(S, "CINII_APPID", "")
    monkeypatch.delenv("MCP_RECEIPT_DIR", raising=False)
    return box


def _get(ident):
    return json.loads(asyncio.run(S.cinii_get_record(S.RecordLookupInput(record_url=ident))))


def _codes(env):
    return [d["code"] for d in env["diagnostics"] if not d["code"].startswith("RECEIPT_")]


def test_challenged_record_comes_back_from_search(web):
    web["search"] = [OTHER, HIT]  # a search on a number can return records that only mention it
    env = _get(CRID)
    assert env["result"]["total"] == 1
    assert env["items"][0]["title"]["ja"] == "日本の借地"
    assert env["items"][0]["record_type"] == "book"
    assert _codes(env) == ["RECORD_FROM_SEARCH"]
    assert "challenge" in env["diagnostics"][0]["message"]


def test_challenged_and_not_found_is_not_blamed_on_the_identifier(web):
    web["search"] = [OTHER]  # nothing carrying this CRID
    env = _get(CRID)
    assert env["result"]["total"] == 0 and _codes(env) == ["RECORD_PAGE_BLOCKED"]
    d = env["diagnostics"][0]
    assert d["level"] == "error" and "does not show the record is absent" in d["hint"]
    assert "Confirm the CRID" not in json.dumps(env, ensure_ascii=False)


def test_unchallenged_record_page_is_used_as_before(web):
    web["record"] = {"@id": f"https://cir.nii.ac.jp/crid/{CRID}.json", "@type": "Book",
                     "dc:title": [{"@value": "日本の借地", "@language": "ja"}]}
    env = _get(f"https://cir.nii.ac.jp/crid/{CRID}?lang=en")
    assert _codes(env) == ["OK"] and env["result"]["total"] == 1
    assert not any("opensearch" in c for c in web["calls"])


def test_ncid_is_resolved_by_search(web):
    web["search"] = [OTHER, HIT]
    for ident in ("BN13497075", "https://ci.nii.ac.jp/ncid/BN13497075"):
        web["calls"].clear()
        env = _get(ident)
        assert env["result"]["total"] == 1 and _codes(env) == ["RECORD_FROM_SEARCH"], ident
        assert not any("/crid/" in c for c in web["calls"])  # no record page asked for an NCID


def test_ident_parsing():
    assert S._record_ident(CRID) == ("crid", CRID)
    assert S._record_ident(f"https://cir.nii.ac.jp/crid/{CRID}.json#x") == ("crid", CRID)
    assert S._record_ident("BA47186992") == ("ncid", "BA47186992")
    assert S._record_ident("https://ci.nii.ac.jp/ncid/BA47186992#entity") == ("ncid", "BA47186992")
    assert S._record_ident("../opensearch/v2/articles?q=x#")[0] == "crid"  # still encoded into the path


def test_envelope_validates(web):
    jsonschema = pytest.importorskip("jsonschema")
    from pathlib import Path
    schema = json.loads((Path(__file__).parents[1] / "response-schema.json").read_text(encoding="utf-8"))
    web["search"] = [HIT]
    jsonschema.validate(_get(CRID), schema)
    web["search"] = []
    jsonschema.validate(_get(CRID), schema)

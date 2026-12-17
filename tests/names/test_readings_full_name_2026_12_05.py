"""resolve_name_readings on unlisted full names (5 December 2026).

佐藤郁哉 returned no readings and no hint, although JMnedict lists 佐藤 as a
surname and 郁哉 as a given name. An unlisted all-kanji full name is now split
at a listed surname, each part answered on its own, and the split flagged as
inferred. Readings are never joined across the split.

Skipped when the JMnedict index is not built.
"""
import json
import os

import pytest

from bibliograph.sources.names import envelope as E
from bibliograph.sources.names import names as N
from bibliograph.sources.names.db import DEFAULT_DB, NamesDB

pytestmark = pytest.mark.skipif(not os.path.exists(DEFAULT_DB), reason="JMnedict index not built")


@pytest.fixture(scope="module")
def db():
    d = NamesDB(DEFAULT_DB)
    yield d
    d.close()


def test_unlisted_full_name_is_split_per_part(db):
    r = N.resolve_name_readings(db, "佐藤郁哉")
    assert r["found"] and r["split_inferred"]
    assert r["readings"] == []  # nothing joined into a full reading
    sur, giv = r["parts"]["surname"], r["parts"]["given"]
    assert (sur["kanji"], giv["kanji"]) == ("佐藤", "郁哉")
    assert sur["readings"][0]["kana"] == "さとう"
    assert {x["kana"] for x in giv["readings"]} >= {"いくや", "ふみや"}


def test_listed_strings_unchanged(db):
    for s in ("佐藤", "郁哉"):
        r = N.resolve_name_readings(db, s)
        assert r["found"] and "split_inferred" not in r and r["readings"]


def test_listed_full_name_answered_whole(db):
    r = N.resolve_name_readings(db, "丸山眞男")
    if not r["readings"]:
        pytest.skip("this index does not list 丸山眞男 whole")
    assert "split_inferred" not in r


def test_no_split_keeps_zero_with_hint(db):
    r = N.resolve_name_readings(db, "龘龘龘")
    assert r["found"] is False and r["readings"] == []
    assert "name_query_variants" in r["hint"] and "name_authority" in r["hint"]


def test_kana_is_never_split(db):
    r = N.resolve_name_readings(db, "さとういくや")
    assert "split_inferred" not in r


def test_envelope_flags_the_split(db, monkeypatch):
    monkeypatch.delenv("MCP_RECEIPT_DIR", raising=False)
    env = json.loads(E.respond("resolve_name_readings", {"kanji": "佐藤郁哉"},
                               lambda: N.resolve_name_readings(db, "佐藤郁哉")))
    codes = [d["code"] for d in env["diagnostics"]]
    assert "FULL_NAME_SPLIT" in codes and "OK" in codes
    assert env["items"][0]["extra"]["parts"]["given"]["kanji"] == "郁哉"


def test_envelope_zero_carries_hint(db, monkeypatch):
    monkeypatch.delenv("MCP_RECEIPT_DIR", raising=False)
    env = json.loads(E.respond("resolve_name_readings", {"kanji": "龘龘龘"},
                               lambda: N.resolve_name_readings(db, "龘龘龘")))
    z = [d for d in env["diagnostics"] if d["code"] == "ZERO_RESULTS"]
    assert z and "name_authority" in (z[0]["hint"] or "")

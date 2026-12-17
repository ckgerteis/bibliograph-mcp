"""names: cross-check fixes (5 December 2026). No network.

- partial matches a heading that begins with the searched writing, not one
  that merely contains it (林 is not a partial match for 小林, 多喜二);
- within a match tier, headings follow the order of variants["kanji"];
- 々 and ヶ count as name characters for the full-name split (佐々木健);
- kana input gets no "no split was found" wording, since none was tried.
"""
from __future__ import annotations

import os

import pytest

from bibliograph.sources.names import authorities as A
from bibliograph.sources.names import names as N
from bibliograph.sources.names.db import DEFAULT_DB, NamesDB


def _rec(head, ndla, birth=None):
    return {"kanji_name": head, "ids": {"ndla": ndla}, "birth": birth, "death": None,
            "match_basis": {}}


def test_partial_is_prefix_not_substring():
    v = {"input": "林", "kanji": ["林"], "attested_full_names": []}
    assert A.kanji_match(_rec("林, 達夫", "1"), v) == "partial"
    assert A.kanji_match(_rec("小林, 多喜二", "2"), v) == "reading-only"


def test_variant_ties_follow_variant_order():
    v = {"input": "丸山眞男", "kanji": ["丸山眞男", "丸山真男", "丸山真雄"],
         "attested_full_names": []}
    recs = [_rec("丸山, 真雄", "001"), _rec("丸山, 真男", "002")]
    for r in recs:
        r["match_basis"]["kanji_match"] = A.kanji_match(r, v)
    out = A.rank_authorities(recs, v)
    assert [r["kanji_name"] for r in out][:2] == ["丸山, 真男", "丸山, 真雄"]


def test_name_chars_accept_marks():
    assert N._name_chars("佐々木健")
    assert N._name_chars("霞ヶ関")
    assert not N._name_chars("ささき")
    assert not N._name_chars("々々")


def _db():
    if not os.path.exists(DEFAULT_DB):
        pytest.skip("JMnedict index not built")
    return NamesDB(DEFAULT_DB)


def test_sasaki_splits():
    r = N.resolve_name_readings(_db(), "佐々木健")
    if not r.get("split_inferred"):
        assert r["found"]  # listed whole: fine as well
        return
    assert r["parts"]["surname"]["kanji"] == "佐々木"
    assert r["parts"]["given"]["kanji"] == "健"


def test_kana_input_gets_no_split_wording():
    r = N.resolve_name_readings(_db(), "ささきけんじろう")
    if r.get("found"):
        pytest.skip("listed whole")
    assert "no split" not in r.get("hint", "")


# ---- second cross-check (Fable), same day ----

def _m(head, typed, kanji=None):
    v = {"input": typed, "kanji": kanji or [typed], "attested_full_names": []}
    r = {"kanji_name": head}
    k = A.kanji_match(r, v)
    return k, A._confidence(k, r, v)


def test_partial_is_the_surname_field():
    assert _m("林田, 一郎", "林")[0] == "reading-only"
    assert _m("林家, 正蔵", "林")[0] == "reading-only"
    assert _m("林, 達夫", "林")[0] == "partial"
    assert _m("渡辺, 亨二", "渡辺亨")[0] == "partial"


def test_qualifiers_do_not_demote_an_exact_heading():
    for head in ("渡辺, 亨, 機械工学", "渡辺, 亨, 1959- 音楽評論家", "渡辺, 亨, -1896"):
        assert _m(head, "渡辺亨") == ("exact", "high")
    assert _m("林, 万里子, pub. 2022", "林万里子")[0] == "exact"


def test_ndl_glyph_normalisation_is_a_moderate_variant():
    for head, typed in (("森, 鴎外, 1862-1922", "森鷗外"), ("芥川, 竜之介", "芥川龍之介"),
                        ("渋沢, 竜彦", "澁澤龍彦"), ("内田, 百間", "内田百閒")):
        assert _m(head, typed) == ("variant", "moderate")


def test_heading_form_input_matches():
    assert _m("丸山, 真男, 1914-1996", "丸山, 真男")[0] == "exact"


def test_empty_heading_is_reading_only():
    assert _m(None, "林")[0] == _m("", "林")[0] == "reading-only"


def test_alternative_splits_are_listed():
    r = N.resolve_name_readings(_db(), "森英夫")
    if not r.get("split_inferred"):
        pytest.skip("listed whole")
    chosen = f"{r['parts']['surname']['kanji']} | {r['parts']['given']['kanji']}"
    assert "森 | 英夫" in [chosen] + r["alternative_splits"]
    assert chosen not in r["alternative_splits"]


def test_typed_boundary_is_used():
    r = N.resolve_name_readings(_db(), "佐藤 郁哉")
    assert r["found"] and r.get("split_as_typed") and "split_inferred" not in r
    assert r["parts"]["surname"]["kanji"] == "佐藤" and r["readings"] == []


def test_padding_and_separators_do_not_defeat_a_listed_name():
    db = _db()
    plain = N.resolve_name_readings(db, "丸山眞男")
    if not plain["found"] or plain.get("split_inferred"):
        pytest.skip("not listed whole")
    for s in ("丸山眞男 ", " 丸山眞男", "丸山 眞男", "丸山　眞男", "丸山, 眞男"):
        r = N.resolve_name_readings(db, s)
        assert r["found"] and r["readings"] == plain["readings"], s


def test_variants_accept_the_heading_form():
    v = N.name_query_variants(_db(), "丸山, 真男")
    assert v["name_shape"] == "full" and "丸山真男" in v["kanji"]

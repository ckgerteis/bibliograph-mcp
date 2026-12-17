"""name_authority: ranking, confidence and receipt (5 December 2026). No network.

name_authority for 丸山眞男 returned nine Web NDL Authorities headings read
マルヤマ・マサオ. The right one, 丸山, 真男, 1914-1996 (NDLA 00040256), came
seventh, and six of the nine were "high" confidence because confidence meant
"has life dates". The receipt's result_ids was empty.

The records below are those nine headings as the live lookup returned them.
"""
from __future__ import annotations

import json

from bibliograph.sources.names import authorities as A
from bibliograph.sources.names import envelope as E

VARIANTS = {
    "input": "丸山眞男", "name_shape": "full",
    "kanji": ["丸山眞男", "丸山真男"],
    "surname_kanji": ["丸山"], "given_kanji": ["眞男"],
    "attested_full_names": ["丸山眞男", "丸山真男"],
    "kana_split": [["まるやま", "まさお"]],
}


def _rec(name, ndla, birth=None, death=None):
    return {"source": "ndl", "kanji_name": name, "reading": "マルヤマ, マサオ",
            "birth": birth, "death": death,
            "ids": {"ndla": ndla, "viaf": None, "doi": []},
            "match_basis": {"source": "ndl", "key": "authority-label", "value": name}}


NINE = [
    _rec("丸山, 正雄", "00670378"), _rec("丸山, 正男", "01128019"),
    _rec("丸山, 雅夫", "00198952", "1951"), _rec("丸山, 正生", "00040253"),
    _rec("丸山, 昌朗", "00040254", "1917", "1975"),
    _rec("丸山, 政男", "00040255", "1900", "1988"),
    _rec("丸山, 真男", "00040256", "1914", "1996"),
    _rec("丸山, 雅雄", "00040257", "1933"), _rec("丸山, 真央", "01156959"),
]


def _ranked():
    return A.rank_authorities([dict(r, match_basis=dict(r["match_basis"])) for r in NINE], VARIANTS)


def test_right_heading_first_and_high():
    top = _ranked()[0]
    assert top["ids"]["ndla"] == "00040256"
    assert top["match_basis"]["kanji_match"] == "variant"
    assert top["match_basis"]["confidence"] == "high"


def test_reading_only_headings_are_low_and_never_high():
    rest = _ranked()[1:]
    assert all(r["match_basis"]["kanji_match"] == "reading-only" for r in rest)
    assert all(r["match_basis"]["confidence"] == "low" for r in rest)


def test_life_dates_break_ties_only():
    rest = _ranked()[1:]
    dated = [bool(r["birth"] or r["death"]) for r in rest]
    assert dated == sorted(dated, reverse=True)


def test_exact_typed_form_is_high():
    v = dict(VARIANTS, input="丸山真男")
    assert A.rank_authorities([_rec("丸山, 真男, 1914-1996", "00040256")], v)[0][
        "match_basis"]["kanji_match"] == "exact"


def test_composed_variant_is_moderate():
    v = dict(VARIANTS, attested_full_names=[])
    r = A.rank_authorities([_rec("丸山, 真男", "00040256")], v)[0]
    assert r["match_basis"]["kanji_match"] == "variant"
    assert r["match_basis"]["confidence"] == "moderate"


def test_surname_query_is_partial():
    v = {"input": "丸山", "name_shape": "single", "kanji": ["丸山"], "attested_full_names": []}
    r = A.rank_authorities([_rec("丸山, 真男", "00040256")], v)[0]
    assert r["match_basis"]["kanji_match"] == "partial"
    assert r["match_basis"]["confidence"] == "moderate"


def test_error_marker_kept_at_end():
    out = A.rank_authorities([{"source": "ndl", "error": "Timeout"}] + NINE[:1], VARIANTS)
    assert "error" in out[-1] and "error" not in out[0]


def test_receipt_names_each_heading(monkeypatch):
    monkeypatch.delenv("MCP_RECEIPT_DIR", raising=False)
    env = json.loads(E.respond("name_authority", {"name": "丸山眞男"},
                               lambda: {"variants": VARIANTS, "records": _ranked()}))
    assert env["receipt"]["result_ids"][0] == "ndla:00040256"
    assert len(env["receipt"]["result_ids"]) == len(env["items"]) == 9

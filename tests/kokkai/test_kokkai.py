"""kokkai: parameter building, record shaping, envelopes, offline.

Fixtures captured live from kokkai.ndl.go.jp and teikokugikai-i.ndl.go.jp on
12 Dec 2026 from the author's Windows machine; SHA256SUMS beside them is checked first.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
from pathlib import Path

import httpx
import pytest
from pydantic import ValidationError

from bibliograph.sources.kokkai import server as S

FIX = Path(__file__).parent / "fixtures"
SCHEMA = json.loads((Path(__file__).parents[1] / "response-schema.json").read_text(encoding="utf-8"))


def raw(name: str) -> bytes:
    return (FIX / name).read_bytes()


def resp(name: str, status: int = 200) -> httpx.Response:
    return httpx.Response(status, content=raw(name), request=httpx.Request("GET", "https://kokkai.ndl.go.jp/api/x"))


def payload(name: str) -> dict:
    d: list = []
    p = S.read_payload(resp(name), d)
    assert d == []
    return p


def emitted(env: dict) -> dict:
    return json.loads(S._emit(env))


def validate(env):
    jsonschema = pytest.importorskip("jsonschema")
    jsonschema.validate(env, SCHEMA)


def codes(env):
    return [d["code"] for d in env["diagnostics"]]


def test_fixtures_match_their_checksums():
    for line in (FIX / "SHA256SUMS").read_text().splitlines():
        digest, name = line.split("  ", 1)
        assert hashlib.sha256(raw(name)).hexdigest() == digest, name


# ---------------------------------------------------------------- inputs

def test_dates_normalise():
    assert S.date_bound("1960", True) == "1960-01-01"
    assert S.date_bound("1960", False) == "1960-12-31"
    assert S.date_bound("1960-2", False) == "1960-02-29"
    assert S.date_bound("1960-02-05", True) == "1960-02-05"
    with pytest.raises(ValueError):
        S.date_bound("昭和35年", True)


def test_params_cover_ndl_conditions():
    p = S.SpeechSearchInput(query="労働組合 春闘", speaker="池田勇人", house="衆議院",
                            meeting="予算委員会", date_from="1960", date_to="1961-03",
                            session_from=34, session_to=38, speaker_role="参考人",
                            search_range="本文", size=5, start=10)
    a = S.api_params(p)
    assert a["any"] == "労働組合 春闘" and a["speaker"] == "池田勇人"
    assert a["nameOfHouse"] == "衆議院" and a["nameOfMeeting"] == "予算委員会"
    assert a["from"] == "1960-01-01" and a["until"] == "1961-03-31"
    assert (a["sessionFrom"], a["sessionTo"]) == (34, 38)
    assert a["speakerRole"] == "参考人" and a["searchRange"] == "本文"
    assert (a["startRecord"], a["maximumRecords"], a["recordPacking"]) == (11, 5, "json")


def test_search_range_needs_a_query():
    a = S.api_params(S.SpeechSearchInput(speaker="池田", search_range="本文"))
    assert "searchRange" not in a


@pytest.mark.parametrize("kw", [
    {},                                                   # no condition: NDL refuses (19007)
    {"query": "x", "size": 101},                          # over NDL's limit (19005)
    {"query": "x", "house": "貴族院"},                     # not a postwar house
    {"query": "x", "corpus": "teikoku", "house": "参議院"},
    {"query": "x", "corpus": "teikoku", "speaker_role": "証人"},
    {"query": "x", "corpus": "teikoku", "closing": True},
    {"query": "x", "date_from": "1961", "date_to": "1960"},
    {"query": "x", "issue_id": "12345"},
    {"query": "x", "speaker_role": "議員"},
])
def test_bad_conditions_are_refused_before_any_request(kw):
    with pytest.raises(ValidationError):
        S.SpeechSearchInput(**kw)


def test_minutes_references():
    assert S.parse_minutes_ref("103704410X00719601223") == ("103704410X00719601223", None, None)
    assert S.parse_minutes_ref("103704410X00719601223_035") == ("103704410X00719601223", 35, None)
    assert S.parse_minutes_ref("https://kokkai.ndl.go.jp/txt/103704410X00719601223/35") == \
        ("103704410X00719601223", 35, "kokkai")
    assert S.parse_minutes_ref("https://teikokugikai-i.ndl.go.jp/txt/004003242X01619180322") == \
        ("004003242X01619180322", None, "teikoku")
    assert S.parse_minutes_ref("https://kokkai.ndl.go.jp/#/detail?minId=103704410X00719601223&spkNum=57") == \
        ("103704410X00719601223", 57, "kokkai")
    assert S.parse_minutes_ref("not an id") == (None, None, None)

# ---------------------------------------------------------------- speech search

def test_speech_search_postwar():
    p = S.SpeechSearchInput(query="労働組合", date_from="1960", date_to="1960", size=3)
    env = emitted(S.speech_search_envelope(p, payload("speech_kumiai_1960.json"), []))
    validate(env)
    assert env["result"]["total"] == 606 and env["result"]["returned"] == 3
    it = env["items"][0]
    ex = it["extra"]
    assert ex["speech_id"] == "103704410X00719601223_035"
    assert ex["speaker"] == "石田博英" and ex["speaker_position"] == "労働大臣"
    assert ex["speaker_group"] == "自由民主党" and ex["session"] == 37
    assert it["title"]["ja"] == "石田博英 — 衆議院社会労働委員会 第37回国会 第7号（1960-12-23）"
    assert it["authors"] == [{"ja": "石田博英", "en": None}]
    assert it["source"]["year"] == 1960 and it["source"]["pages"] == "6"
    assert it["ids"]["url_ja"].endswith("/txt/103704410X00719601223/35")
    assert ex["speech_length"] == 566 and ex["speech_truncated"] and len(ex["speech"]) == 400
    assert "SPEECH_EXCERPTED" in codes(env)
    assert env["receipt"]["result_ids"][0] == "kokkai:103704410X00719601223_035"
    assert env["matching_mode"] == "speech_text_conjunction"


def test_speech_search_by_speaker_has_no_text_match():
    p = S.SpeechSearchInput(speaker="池田勇人", house="衆議院", session_from=34, session_to=36, size=2)
    env = emitted(S.speech_search_envelope(p, payload("speech_speaker_ikeda.json"), []))
    assert env["result"]["total"] == 709
    assert env["matching_mode"] == "speech_metadata"
    assert all(i["matched_in"] == "speech_metadata" for i in env["items"])


def test_speech_search_within_one_sitting():
    p = S.SpeechSearchInput(query="組合", issue_id="103704410X00719601223", size=5)
    env = emitted(S.speech_search_envelope(p, payload("speech_by_issue.json"), []))
    assert [i["extra"]["speech_order"] for i in env["items"]] == [35, 57, 63, 89]


def test_zero_is_reported_as_zero():
    p = S.SpeechSearchInput(query="ゾゾゾ存在しない語ゾゾ", size=1)
    env = emitted(S.speech_search_envelope(p, payload("speech_zero.json"), []))
    assert env["result"]["total"] == 0 and env["items"] == []
    assert "ZERO_RESULTS" in codes(env)


def test_rejected_query_is_not_a_zero():
    d: list = []
    assert S.read_payload(resp("speech_badparam.json", 400), d) is None
    assert d[0]["code"] == "QUERY_REJECTED" and "19005" in d[0]["hint"]
    env = emitted(S.speech_search_envelope(S.SpeechSearchInput(query="組合"), None, d))
    assert "ZERO_RESULTS" not in codes(env) and env["result"]["total"] == 0


def test_busy_answer_is_recognised():
    r = httpx.Response(503, content='{"message":"(19001)現在、混み合っております。"}'.encode(),
                       request=httpx.Request("GET", "https://kokkai.ndl.go.jp/api/speech"))
    assert S._busy(r)
    assert not S._busy(resp("speech_badparam.json", 400))


def test_imperial_diet_speeches_and_contents_volumes():
    p = S.SpeechSearchInput(corpus="teikoku", query="労働組合", size=3)
    env = emitted(S.speech_search_envelope(p, payload("teikoku_speech_kumiai.json"), []))
    validate(env)
    assert env["result"]["total"] == 3442
    ex = env["items"][0]["extra"]
    assert ex["corpus"] == "teikoku" and ex["image_kind"] == "目次" and ex["date"] is None
    assert "office_term" in ex and "speaker_election" in ex
    assert "CONTENTS_VOLUMES" in codes(env)
    assert env["receipt"]["result_ids"][0].startswith("teikoku:")
    assert env["endpoint"].startswith("https://teikokugikai-i.ndl.go.jp/api/emp/")


def test_big_page_is_trimmed_to_one_call():
    p = S.SpeechSearchInput(corpus="teikoku", query="労働組合", size=3, speech_chars=20_000)
    env = emitted(S.speech_search_envelope(p, payload("teikoku_speech_kumiai.json"), []))
    assert "RECORDS_TRIMMED" in codes(env)
    assert env["result"]["returned"] == len(env["items"]) < 3

# ---------------------------------------------------------------- meeting search

def test_meeting_search_lists_sittings_and_says_matches_are_not_marked():
    p = S.MeetingSearchInput(query="労働組合", date_from="1960-01", date_to="1960-03", size=3)
    env = emitted(S.meeting_search_envelope(p, payload("meetinglist_kumiai_1960.json"), []))
    validate(env)
    assert env["result"]["total"] == 122
    it = env["items"][0]
    assert it["record_type"] == "parliamentary_sitting"
    assert it["extra"]["issue_id"] == "103415254X01219600321"
    assert it["extra"]["speech_count"] == 76
    assert it["extra"]["speakers"] and "会議録情報" not in [s["name"] for s in it["extra"]["speakers"]]
    assert "SITTING_LISTS_ALL_SPEECHES" in codes(env)
    assert len(json.dumps(env, ensure_ascii=False, separators=(",", ":"))) <= S.MAX_RESPONSE_CHARS + 2000


def test_imperial_meeting_search():
    p = S.MeetingSearchInput(corpus="teikoku", query="労働組合", size=2)
    env = emitted(S.meeting_search_envelope(p, payload("teikoku_meetinglist.json"), []))
    assert env["items"][0]["title"]["ja"] == "貴族院本会議 第14回帝国議会 第31号（1900-02-22）"

# ---------------------------------------------------------------- get meeting

def meeting(ref, file, **kw):
    issue, no, corpus = S.parse_minutes_ref(ref)
    p = S.MeetingInput(minutes=ref, **kw)
    return emitted(S.meeting_envelope(p, issue, no, corpus or p.corpus or "kokkai", payload(file), []))


def test_get_meeting_window_and_totals():
    env = meeting("103704410X00719601223", "meeting_103704410X00719601223.json", max_speeches=5)
    validate(env)
    head, speeches = env["items"][0], env["items"][1:]
    assert head["record_type"] == "parliamentary_sitting" and head["extra"]["speech_count"] == 111
    # total counts the sitting plus every speech, so returned never exceeds it.
    assert env["result"]["total"] == 112
    assert env["result"]["returned"] <= env["result"]["total"]
    assert [s["extra"]["speech_order"] for s in speeches] == [0, 1, 2, 3, 4]
    more = next(d for d in env["diagnostics"] if d["code"] == "MORE_SPEECHES")
    assert "first_speech=5" in more["hint"]


def test_get_meeting_from_a_speech_id_starts_there():
    env = meeting("103704410X00719601223_035", "meeting_103704410X00719601223.json", max_speeches=2)
    orders = [s["extra"]["speech_order"] for s in env["items"][1:]]
    assert orders[0] == 35
    assert env["items"][1]["extra"]["speaker"] == "石田博英"


def test_get_meeting_fits_one_call():
    env = meeting("103704410X00719601223", "meeting_103704410X00719601223.json",
                  max_speeches=100, speech_chars=12_000)
    assert "RECORDS_TRIMMED" in codes(env)
    trim = next(d for d in env["diagnostics"] if d["code"] == "RECORDS_TRIMMED")
    assert "first_speech=" in trim["hint"]


def test_get_imperial_meeting_from_url():
    env = meeting("https://teikokugikai-i.ndl.go.jp/txt/004003242X01619180322/3",
                  "teikoku_meeting_004003242X01619180322.json", max_speeches=1)
    sp = env["items"][1]["extra"]
    assert sp["corpus"] == "teikoku" and sp["speaker"] == "徳川家達"
    assert sp["office_term"].startswith("明治23年")


def test_unknown_minutes_id_is_not_found_not_empty_success():
    env = meeting("999999999X99999999999", "meeting_notfound.json")
    assert env["items"] == [] and "NOT_FOUND" in codes(env)


def test_bad_reference_makes_no_request():
    p = S.MeetingInput(minutes="hello world")
    env = asyncio.run(_call(p))
    assert "BAD_IDENTIFIER" in codes(env)


async def _call(p):
    return json.loads(await S.kokkai_get_meeting(p))


# ---------------------------------------------------------------- cross-check, 12 Dec 2026

def test_byte_limit_counts_the_url_encoding():
    # NDL accepted 組 x215 (1,935 bytes encoded) and refused 組 x228 with 19020 (live, 12 Dec 2026).
    S.SpeechSearchInput(query="組" * 200)
    with pytest.raises(ValidationError):
        S.SpeechSearchInput(query="組" * 228)
    with pytest.raises(ValidationError):
        S.SpeechSearchInput(query="労働組合" * 120)


def test_xml_refusal_keeps_its_code():
    body = ('<?xml version="1.0"?><data><message>(19011)検索条件の入力に誤りがあります。</message>'
            '<details>(0) (19020)入力可能文字数を超過しています。</details></data>').encode()
    r = httpx.Response(400, content=body, request=httpx.Request("GET", "https://kokkai.ndl.go.jp/api/speech"))
    d: list = []
    assert S.read_payload(r, d) is None
    assert d[0]["code"] == "QUERY_REJECTED" and "19020" in d[0]["hint"]


@pytest.mark.parametrize("field", ["speaker", "meeting", "speaker_group", "speaker_position"])
def test_blank_conditions_do_not_count(field):
    with pytest.raises(ValidationError):
        S.SpeechSearchInput(**{field: "   "})


def test_page_image_urls_are_not_speech_numbers():
    assert S.parse_minutes_ref("https://kokkai.ndl.go.jp/img/103704410X00719601223/13") == \
        ("103704410X00719601223", None, "kokkai")
    assert S.parse_minutes_ref("https://kokkai.ndl.go.jp/#/detail?minId=103704410X00719601223&current=3&spkNum=5") == \
        ("103704410X00719601223", 5, "kokkai")
    assert S.parse_minutes_ref("https://kokkai.ndl.go.jp/txt/103704410X00719601223XYZ/5") == (None, None, None)


def test_corpus_follows_the_id():
    assert S.corpus_of_id("004003242X01619180322") == "teikoku"
    assert S.corpus_of_id("103704410X00719601223") == "kokkai"


def test_trimmed_window_and_more_speeches_agree():
    env = meeting("103704410X00719601223", "meeting_103704410X00719601223.json",
                  max_speeches=100, speech_chars=12_000)
    hints = {d["code"]: d["hint"] for d in env["diagnostics"]}
    assert "RECORDS_TRIMMED" in hints and "MORE_SPEECHES" in hints
    last = env["items"][-1]["extra"]["speech_order"]
    assert f"first_speech={last + 1}" in hints["MORE_SPEECHES"]
    assert hints["RECORDS_TRIMMED"].startswith(hints["MORE_SPEECHES"])
    assert len(json.dumps(env, ensure_ascii=False, separators=(",", ":"))) <= S.MAX_RESPONSE_CHARS + 1500


def test_speech_id_overridden_by_first_speech_is_said():
    env = meeting("103704410X00719601223_035", "meeting_103704410X00719601223.json", first_speech=0, max_speeches=1)
    assert "FIRST_SPEECH_OVERRIDES" in codes(env)


def test_long_speech_is_split_not_dropped():
    data = json.loads(raw("meeting_103704410X00719601223.json"))
    sp = data["meetingRecord"][0]["speechRecord"]
    sp[5]["speech"] = "あ" * 40_000
    env = emitted(S.meeting_envelope(S.MeetingInput(minutes="103704410X00719601223_005", max_speeches=1,
                                                    speech_chars=12_000),
                                     "103704410X00719601223", 5, "kokkai", data, []))
    assert len(env["items"]) == 2
    got = env["items"][1]["extra"]
    assert got["speech_order"] == 5 and got["speech_length"] == 40_000 and len(got["speech"]) == 12_000
    ex = next(d for d in env["diagnostics"] if d["code"] == "SPEECH_EXCERPTED")
    assert "speech_offset=12000" in ex["hint"]
    env2 = emitted(S.meeting_envelope(S.MeetingInput(minutes="103704410X00719601223_005", max_speeches=1,
                                                     speech_chars=12_000, speech_offset=len(got["speech"])),
                                      "103704410X00719601223", 5, "kokkai", data, []))
    assert env2["items"][1]["extra"]["speech_offset"] == len(got["speech"])


def test_oversized_head_shrinks_the_speech_rather_than_dropping_it(monkeypatch):
    monkeypatch.setattr(S, "MAX_RESPONSE_CHARS", 9_000)
    data = json.loads(raw("meeting_103704410X00719601223.json"))
    data["meetingRecord"][0]["speechRecord"][5]["speech"] = "あ" * 40_000
    env = emitted(S.meeting_envelope(S.MeetingInput(minutes="103704410X00719601223_005", max_speeches=3,
                                                    speech_chars=12_000),
                                     "103704410X00719601223", 5, "kokkai", data, []))
    assert [i["extra"].get("speech_order") for i in env["items"]] == [None, 5]
    n = len(env["items"][1]["extra"]["speech"])
    assert 0 < n < 12_000
    split = next(d for d in env["diagnostics"] if d["code"] == "SPEECH_SPLIT")
    assert f"speech_offset={n}" in split["hint"] and "103704410X00719601223_005" in split["hint"]
    more = next(d for d in env["diagnostics"] if d["code"] == "MORE_SPEECHES")
    assert "first_speech=6" in more["hint"]

"""CiNii search results carry the DOI in dc:identifier, not prism:doi.

Ported from the public cinii-mcp 3.3.1 (27 Nov 2026). Shape taken from a live
record, 27 Nov 2026 (CRID 1390307811297230848).
"""
from bibliograph.sources.cinii import server as S

RAW = {
    "@id": "https://cir.nii.ac.jp/crid/1390307811297230848",
    "title": "教育経験の越境とアイデンティティの再構成―在日コリアンのオーラル・ヒストリーに基づく質的分析―",
    "dc:identifier": [{"@type": "cir:DOI", "@value": "10.69231/eastasianstudies.35.0_1"}],
}


def test_search_item_reads_doi_from_dc_identifier():
    item = S._item_from_cinii(RAW, "article")
    assert item["ids"]["doi"] == "10.69231/eastasianstudies.35.0_1"
    assert item["ids"]["crid"] == "1390307811297230848"


def test_prism_doi_still_wins_when_present():
    raw = dict(RAW, **{"prism:doi": "10.1/x"})
    assert S._item_from_cinii(raw, "article")["ids"]["doi"] == "10.1/x"


def test_no_doi_anywhere_stays_none():
    raw = {k: v for k, v in RAW.items() if k != "dc:identifier"}
    assert S._item_from_cinii(raw, "article")["ids"]["doi"] is None


def test_ncid_and_doi_together():
    raw = dict(RAW, **{"dc:identifier": [{"@type": "cir:NCID", "@value": "BC08431161"},
                                          {"@type": "cir:DOI", "@value": "10.2/y"}]})
    assert S._item_from_cinii(raw, "article")["ids"]["doi"] == "10.2/y"


def test_record_reader_falls_back_too():
    d = {"@id": RAW["@id"] + ".json", "dc:identifier": RAW["dc:identifier"]}
    assert S._item_from_record(d)["ids"]["doi"] == "10.69231/eastasianstudies.35.0_1"


def test_receipt_result_ids_now_use_the_doi():
    from bibliograph import mediation as M
    item = S._item_from_cinii(RAW, "article")
    assert M.make_receipt("x", {}, [item])["result_ids"] == ["10.69231/eastasianstudies.35.0_1"]

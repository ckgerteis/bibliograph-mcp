"""iiif: manifest and info.json reading, delivery arithmetic, envelope, offline.

Ryukoku fixtures captured live on 9 Dec 2026 (SHA-256 checked); the
Presentation 3 and Image 3 documents below are synthetic, written to the
published specifications, and say so.
"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from bibliograph.sources.iiif import server as S

FIX = Path(__file__).parent / "fixtures"
SCHEMA = json.loads((Path(__file__).parents[1] / "response-schema.json").read_text(encoding="utf-8"))


def fx(name):
    return json.loads((FIX / name).read_text(encoding="utf-8"))


def validate(env):
    jsonschema = pytest.importorskip("jsonschema")
    jsonschema.validate(env, SCHEMA)


V3_MANIFEST = {  # synthetic, Presentation 3.0
    "@context": "http://iiif.io/api/presentation/3/context.json",
    "id": "https://example.org/iiif/m1/manifest", "type": "Manifest",
    "label": {"ja": ["試験地図"], "en": ["Test map"]},
    "rights": "http://creativecommons.org/publicdomain/mark/1.0/",
    "requiredStatement": {"label": {"en": ["Attribution"]}, "value": {"ja": ["某図書館所蔵"]}},
    "provider": [{"id": "https://example.org", "type": "Agent", "label": {"en": ["Example Library"]}}],
    "metadata": [{"label": {"en": ["Date"]}, "value": {"none": ["1631"]}}],
    "items": [{
        "id": "https://example.org/iiif/m1/canvas/1", "type": "Canvas", "label": {"none": ["1"]},
        "width": 8000, "height": 6000,
        "items": [{"id": "https://example.org/iiif/m1/page/1", "type": "AnnotationPage", "items": [{
            "id": "https://example.org/iiif/m1/anno/1", "type": "Annotation", "motivation": "painting",
            "target": "https://example.org/iiif/m1/canvas/1",
            "body": {"id": "https://example.org/img/1/full/max/0/default.jpg", "type": "Image",
                     "format": "image/jpeg", "width": 8000, "height": 6000,
                     "service": [{"id": "https://example.org/img/1", "type": "ImageService3",
                                  "profile": "level1"}]}}]}]}],
}
V3_INFO = {  # synthetic, Image API 3.0, area-capped
    "@context": "http://iiif.io/api/image/3/context.json", "id": "https://example.org/img/1",
    "type": "ImageService3", "protocol": "http://iiif.io/api/image", "profile": "level1",
    "width": 8000, "height": 6000, "maxArea": 4_000_000,
    "tiles": [{"width": 512, "scaleFactors": [1, 2, 4, 8]}],
}


def test_kinds():
    assert S.doc_kind(fx("iiif_manifest_130090.json")) == "manifest2"
    assert S.doc_kind(fx("iiif_info_130090.json")) == "image2"
    assert S.doc_kind(V3_MANIFEST) == "manifest3"
    assert S.doc_kind(V3_INFO) == "image3"
    assert S.doc_kind({"hello": 1}) == "unknown"


def test_kangnido_is_capped_at_256_but_tiled_at_full_resolution():
    caps = S.image_caps(fx("iiif_info_130090.json"))
    assert (caps["width"], caps["height"]) == (18724, 17449)
    assert (caps["max_width"], caps["max_height"]) == (256, 256)
    d = S.delivery(caps)
    assert d["single_request_capped"] is True
    assert d["single_request_max"] == {"width": 256, "height": 238}
    assert d["full_resolution_by_tiles"] is True
    assert d["tiles_at_full_resolution"] == 74 * 69


def test_komei_is_capped_at_1500_but_tiled_at_full_resolution():
    caps = S.image_caps(fx("iiif_info_130060.json"))
    d = S.delivery(caps)
    assert (caps["width"], caps["height"]) == (3459, 7369)
    assert d["single_request_max"] == {"width": 704, "height": 1500}
    assert d["full_resolution_by_tiles"] is True and d["tiles_at_full_resolution"] == 14 * 29


def test_v3_area_cap_and_tiles():
    caps = S.image_caps(V3_INFO)
    d = S.delivery(caps)
    assert caps["image_api"] == "3" and caps["level"] == "level1"
    assert d["single_request_max"] == {"width": 2309, "height": 1732}
    assert d["full_resolution_by_tiles"] is True and d["tiles_at_full_resolution"] == 16 * 12


def test_uncapped_service():
    caps = {"width": 1000, "height": 800, "max_width": None, "max_height": None, "max_area": None,
            "tiles": []}
    d = S.delivery(caps)
    assert d["single_request_capped"] is False and d["single_request_max"] == {"width": 1000, "height": 800}
    assert d["full_resolution_by_tiles"] is False


def test_tiles_larger_than_cap_do_not_count():
    caps = {"width": 4000, "height": 4000, "max_width": 256, "max_height": 256, "max_area": None,
            "tiles": [{"width": 512, "height": 512, "scale_factors": [1, 2]}]}
    assert S.delivery(caps)["full_resolution_by_tiles"] is False


def test_manifest2_summary_and_canvases():
    m = fx("iiif_manifest_130090.json")
    s = S.manifest_summary(m, "manifest2")
    assert s["label"] == "混一疆理歴代国都之図"
    assert s["license"] == "https://da.library.ryukoku.ac.jp/support2.html"
    assert s["attribution"] == "龍谷大学図書館"
    assert {"label": "請求記号", "value": "021.1-103-1"} in s["metadata"]
    assert s["viewing_direction"] == "right-to-left"
    cv = S.canvases(m, "manifest2")
    assert len(cv) == 1 and cv[0]["service_kind"] == "image2"
    assert cv[0]["service_id"] == "https://da.library.ryukoku.ac.jp/u-image/?IIIF=/13%2F130090%2F130090-0001.tif"
    assert S.info_url(cv[0]["service_id"]).endswith("130090-0001.tif/info.json")


def test_manifest3_summary_and_canvases():
    s = S.manifest_summary(V3_MANIFEST, "manifest3")
    assert s["label"] == "試験地図 / Test map"
    assert s["rights"].endswith("/mark/1.0/") and s["required_statement"]["value"] == "某図書館所蔵"
    assert s["provider"] == ["Example Library"]
    cv = S.canvases(V3_MANIFEST, "manifest3")
    assert cv[0]["service_id"] == "https://example.org/img/1" and cv[0]["service_kind"] == "image3"


def _run_probe(monkeypatch, url, docs, **kw):
    seen = []

    async def get_json(u):
        seen.append(u)
        return (docs.get(u), 200, []) if u in docs else (None, 404, [S.M.diag("error", "HTTP_STATUS", f"{u} 404", None)])
    monkeypatch.setattr(S, "_get_json", get_json)
    env = json.loads(asyncio.run(S.iiif_probe(S.ProbeInput(url=url, **kw))))
    validate(env)
    return env, seen


def test_probe_kangnido_manifest(monkeypatch):
    m = fx("iiif_manifest_130090.json")
    info = fx("iiif_info_130090.json")
    murl = "https://da.library.ryukoku.ac.jp/iiif/130090/1/manifest.json"
    iurl = "https://da.library.ryukoku.ac.jp/u-image/?IIIF=/13%2F130090%2F130090-0001.tif/info.json"
    env, seen = _run_probe(monkeypatch, murl, {murl: m, iurl: info})
    assert seen == [murl, iurl]
    assert [i["record_type"] for i in env["items"]] == ["iiif_manifest", "iiif_image"]
    img = env["items"][1]["extra"]
    assert img["delivery"]["tiles_at_full_resolution"] == 5106
    codes = {d["code"] for d in env["diagnostics"]}
    assert {"SINGLE_REQUEST_CAPPED", "RIGHTS_AS_STATED"} <= codes
    msg = next(d["message"] for d in env["diagnostics"] if d["code"] == "SINGLE_REQUEST_CAPPED")
    assert "256 × 238" in msg and "18,724 × 17,449" in msg
    assert env["receipt"]["result_ids"] == ["iiif-manifest:" + murl, "iiif-image:" + iurl]
    # 0.1.1: total counts the manifest plus its canvases (0.1.0 gave total 1, returned 2).
    assert env["items"][0]["extra"]["canvas_count"] == 1
    assert (env["result"]["total"], env["result"]["returned"]) == (2, 2)


def test_probe_total_is_never_below_returned(monkeypatch):
    m = json.loads(json.dumps(V3_MANIFEST))
    m["items"] = m["items"] * 5
    murl = "https://example.org/iiif/m1/manifest"
    env, _ = _run_probe(monkeypatch, murl, {murl: m, "https://example.org/img/1/info.json": V3_INFO},
                        max_images=5)
    assert env["result"]["returned"] == 6 and env["result"]["total"] == 6


def test_probe_manifest_only(monkeypatch):
    murl = "https://da.library.ryukoku.ac.jp/iiif/130060/1/manifest.json"
    env, seen = _run_probe(monkeypatch, murl, {murl: fx("iiif_manifest_130060.json")}, max_images=0)
    assert seen == [murl] and len(env["items"]) == 1


def test_probe_info_json_direct(monkeypatch):
    url = "https://da2.library.ryukoku.ac.jp/image/?IIIF=/13%2F130060%2F130060-0001.tif/info.json"
    env, _ = _run_probe(monkeypatch, url, {url: fx("iiif_info_130060.json")})
    assert env["items"][0]["extra"]["delivery"]["single_request_max"] == {"width": 704, "height": 1500}


def test_probe_unreadable_info_is_reported_not_hidden(monkeypatch):
    murl = "https://da.library.ryukoku.ac.jp/iiif/130090/1/manifest.json"
    env, _ = _run_probe(monkeypatch, murl, {murl: fx("iiif_manifest_130090.json")})
    assert any(d["code"] == "HTTP_STATUS" for d in env["diagnostics"])
    assert env["items"][1]["extra"]["image_service"] is None


def test_probe_not_iiif(monkeypatch):
    url = "https://example.org/page.json"
    env, _ = _run_probe(monkeypatch, url, {url: {"hello": "world"}})
    assert any(d["code"] == "NOT_IIIF" for d in env["diagnostics"])


def test_probe_v3_with_partial_probe(monkeypatch):
    m = json.loads(json.dumps(V3_MANIFEST))
    m["items"] = m["items"] * 5
    murl = "https://example.org/iiif/m1/manifest"
    env, seen = _run_probe(monkeypatch, murl, {murl: m, "https://example.org/img/1/info.json": V3_INFO},
                           max_images=2)
    assert len(seen) == 3
    d = next(d for d in env["diagnostics"] if d["code"] == "IMAGES_NOT_PROBED")
    assert "2 of 5" in d["message"] and "first_canvas=3" in d["hint"]


def test_non_http_url_refused():
    with pytest.raises(Exception):
        S.ProbeInput(url="file:///etc/passwd")

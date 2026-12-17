"""Every receipt names the release that issued it (schema 2.4.0, ledger 1.3.0).

Ported from the public cinii-mcp 3.3.1 (27 Nov 2026) and adapted: bibliograph shares
one mediation module across every source, so each source registers its own
release and the receipt names it together with the bibliograph release.
"""
import json
from pathlib import Path

import bibliograph
from bibliograph import ledger, mediation as M
from bibliograph import server as suite


def _env(server):
    return M.build_envelope(
        server=server, operation="search_articles", input_terms="暴走族",
        normalized="暴走族", params={"count": 20}, matching_mode="metadata_conjunction",
        total=0, start=0, items=[], diagnostics=[], attribution="test")


def test_every_loaded_source_registers_its_release():
    s = suite.Suite()
    assert not s.skipped
    from bibliograph.sources.cinii import server as C
    from bibliograph.sources.ndl_dl import server as D
    assert M._SERVER_VERSIONS["cinii"] == C.__version__
    assert M._SERVER_VERSIONS["ndl-dl-mcp"] == D.__version__
    for name in ("ndl", "warp", "jstage", "jdcat", "jpsearch", "iiif", "kokkai", "irdb", "crd", "openalex", "semantic_scholar", "crossref",
                 "jmnedict", "fetch"):
        assert name in M._SERVER_VERSIONS, name


def test_receipt_names_source_and_bibliograph_release():
    from bibliograph.sources.cinii import server as C
    r = _env("cinii")["receipt"]
    assert r["server_version"] == f"cinii {C.__version__}; bibliograph {bibliograph.__version__}"


def test_one_source_does_not_take_another_sources_version():
    from bibliograph.sources.cinii import server as C  # noqa: F401
    from bibliograph.sources.ndl import server as N
    assert _env("ndl")["receipt"]["server_version"].startswith(f"ndl {N.__version__};")


def test_unregistered_server_still_names_bibliograph():
    assert _env("nobody")["receipt"]["server_version"] == f"bibliograph {bibliograph.__version__}"


def test_server_version_is_outside_the_hash():
    a = M.make_receipt("暴走族", {"count": 20}, [], "x 0.0.1")["query_hash"]
    b = M.make_receipt("暴走族", {"count": 20}, [], "x 9.9.9")["query_hash"]
    c = M.make_receipt("暴走族", {"count": 20}, [])["query_hash"]
    assert a == b == c


def test_schema_admits_server_version():
    schema = json.loads((Path(__file__).resolve().parent / "response-schema.json").read_text(encoding="utf-8"))
    assert "server_version" in schema["$defs"]["receipt"]["properties"]
    assert M.SCHEMA_VERSION == "2.4.0"


def test_ledger_line_carries_server_version(tmp_path, monkeypatch):
    monkeypatch.setenv("MCP_RECEIPT_DIR", str(tmp_path))
    monkeypatch.delenv("MCP_RECEIPT_LOG", raising=False)
    line = ledger.record_envelope(_env("cinii"))
    assert line["server_version"].startswith("cinii ")
    assert ledger.LEDGER_VERSION == "1.3.0"
    path = next(tmp_path.glob("*.jsonl"))
    assert ledger.verify_chain(str(path))["ok"] is True

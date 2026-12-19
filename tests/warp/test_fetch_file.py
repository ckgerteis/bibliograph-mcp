"""warp_fetch_file: offline tests, and the stress run.

Nothing here touches the network: WARP asks its users to refrain from large-scale
automated access, so the tool is stressed against a MockTransport and WARP is not.
The response shapes are the ones WARP returned on 20-21 Nov 2026 (a viewer page whose
iframe names /<collection>/<timestamp>/<url>, which serves the file's own bytes) and
on 16 Nov 2026 (the HTTP 403 high-traffic notice).

What is pinned: nothing is requested without a folder to save into; a file is saved
only when it arrived whole and under the size limit; what is saved is byte-for-byte
what was served, named by its hash, inside the folder, with a provenance record; a
premises-only capture, a missing capture and a throttle are told apart and none of
them writes anything; requests stay serial and spaced.
"""
import asyncio
import hashlib
import importlib.util
import json
import os
import random
import time
from pathlib import Path

import httpx
import jsonschema
import pytest

from bibliograph.sources.fetch import server as F
from bibliograph.sources.warp import server as S

_spec = importlib.util.spec_from_file_location(
    "_fetch_test_helpers", Path(__file__).parents[1] / "fetch" / "test_fetch.py")
_ft = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_ft)
PDF = _ft.make_pdf([_ft.LONG, None])
PDF2 = _ft.make_pdf([_ft.LONG])

SCHEMA = json.loads((Path(__file__).parents[1] / "response-schema.json").read_text(encoding="utf-8"))

URL = "https://www.bunka.go.jp/seisaku/bunka_gyosei/yosan/pdf/94360501_01.pdf"
TS = "20260501001404"
INNER = "/20260514/20260501012409/" + URL

THROTTLE = ('<!DOCTYPE html><html lang="ja"><head><meta charset="UTF-8"><title>403 Forbidden</title></head>'
            "<body>ただいまアクセスが集中しており表示が出来ません。しばらく時間をおいてから再度お試しください。<br>"
            "We are currently experiencing high traffic and are unable to display the page. "
            "Please wait a while and try again.</body></html>")
PREMISES_JA = ("<!DOCTYPE html><html lang=\"ja\"><head><meta charset=\"UTF-8\"><title>館内限定公開 | "
               "国立国会図書館インターネット資料収集保存事業（WARP）</title></head><body>館内限定公開："
               "国立国会図書館（東京本館、関西館、国際子ども図書館）で閲覧できます。"
               "※データを館外に持ち出すことはできません。</body></html>")
PREMISES = ("<!doctype html><html><head><title>Available only within the facilities of the National Diet "
            "Library, Japan. | NDL Web Archiving Project (WARP)</title></head><body></body></html>")
NOT_FOUND = "<html><head><title>ページが見つかりません | 国立国会図書館インターネット資料収集保存事業（WARP）</title></head></html>"


def viewer(inner):
    return ('<!DOCTYPE html><html><head><title>WARP</title></head><body><iframe aria-live="polite" '
            f'id="pywb-frame" class="warp-frame" src="{inner}" seamless="seamless"></iframe></body></html>')


def pdf_response(body=PDF, **headers):
    return httpx.Response(200, content=body, headers={"content-type": "application/pdf", **headers})


@pytest.fixture(autouse=True)
def fast(monkeypatch):
    monkeypatch.setattr(S, "MIN_REQUEST_INTERVAL", 0.0)
    monkeypatch.setattr(S, "_lock", None)
    monkeypatch.delenv("MCP_RECEIPT_DIR", raising=False)
    monkeypatch.delenv("MCP_RECEIPT_LOG", raising=False)
    yield
    S._TRANSPORT = None


@pytest.fixture
def folder(tmp_path, monkeypatch):
    monkeypatch.setenv(F.DOWNLOAD_ENV, str(tmp_path))
    return tmp_path


def serve(table, seen=None):
    def handler(req: httpx.Request):
        if seen is not None:
            seen.append(req)
        for prefix, resp in table:
            if str(req.url).startswith(prefix):
                return resp(req) if callable(resp) else resp
        return httpx.Response(404, text="nope")
    S._TRANSPORT = httpx.MockTransport(handler)


def standard(frame_response, inner=INNER, seen=None):
    serve([(S.VIEWER_BASE, httpx.Response(200, text=viewer(inner))), (S.BASE + inner, frame_response)], seen)


def codes(env):
    return [d["code"] for d in env["diagnostics"]]


def valid(env):
    jsonschema.validate(env, SCHEMA)
    return env


def data_files(folder):
    """Everything in the folder that is not a provenance record."""
    return sorted(p for p in folder.iterdir() if not p.name.endswith(".provenance.json"))


async def run(url=URL, ts=TS):
    return valid(await S.fetch_file(url, ts))


# ---------------------------------------------------------------- the three outcomes

async def test_pdf_saved_with_provenance_and_receipt(folder):
    seen = []
    standard(pdf_response(), seen=seen)
    env = await run()
    x = env["items"][0]["extra"]
    saved = Path(x["saved_path"])
    assert x["status"] == "saved" and x["saved"] is True and "SAVED" in codes(env)
    assert saved.parent == folder and saved.read_bytes() == PDF
    assert x["sha256"] == hashlib.sha256(PDF).hexdigest() and x["bytes"] == len(PDF)
    assert saved.name == f"warp-www.bunka.go.jp-20260501012409-{x['sha256'][:12]}.pdf"
    assert x["capture_timestamp"] == "20260501012409" and x["collection"] == "20260514"
    assert x["viewer_url"] == S.VIEWER_BASE + "20260501012409/" + URL
    assert "CAPTURE_TIMESTAMP_DIFFERS_FROM_REQUEST" in codes(env)
    assert x["page_count"] == 2 and x["pages_without_text"]
    prov = json.loads((folder / x["provenance_file"]).read_text(encoding="utf-8"))
    assert prov["file"] == saved.name and prov["sha256"] == x["sha256"] and prov["bytes"] == len(PDF)
    rec = prov["fetches"][0]
    assert rec["resolved_via"] == "warp" and rec["original_url"] == URL
    assert rec["viewer_url"] == x["viewer_url"] and rec["capture_timestamp"] == "20260501012409"
    assert rec["requested_timestamp"] == TS and rec["collection"] == "20260514" and rec["licence"] is None
    assert f"sha256:{x['sha256']}" in env["receipt"]["result_ids"] and x["viewer_url"] in env["receipt"]["result_ids"]
    # two requests, both as this server's own client, the second naming the viewer
    assert len(seen) == 2
    assert all(r.headers["user-agent"] == S.USER_AGENT for r in seen)
    assert seen[1].headers["referer"] == S.VIEWER_BASE + TS + "/" + URL


async def test_saved_pdf_is_readable_by_fetch_pdf_text(folder):
    standard(pdf_response())
    name = (await run())["items"][0]["extra"]["file"]
    out = json.loads(await F.fetch_pdf_text(F.PdfTextInput(file=name)))
    assert out["items"] and _ft.LONG[:20] in json.dumps(out, ensure_ascii=False)


async def test_the_same_capture_is_not_requested_twice(folder):
    seen = []
    standard(pdf_response(), seen=seen)
    first = await run()
    second = await run()
    x = second["items"][0]["extra"]
    assert "ALREADY_SAVED" in codes(second) and x["already_saved"] is True and x["refetched"] is False
    assert x["file"] == first["items"][0]["extra"]["file"] and x["sha256"] == hashlib.sha256(PDF).hexdigest()
    assert f"sha256:{x['sha256']}" in second["receipt"]["result_ids"]
    # viewer and file the first time, the viewer alone the second
    assert len(seen) == 3 and len(data_files(folder)) == 1


async def test_a_damaged_copy_is_not_believed_and_the_capture_is_fetched_again(folder):
    seen = []
    standard(pdf_response(), seen=seen)
    first = (await run())["items"][0]["extra"]
    Path(first["saved_path"]).write_bytes(PDF[:-40])
    second = await run()
    x = second["items"][0]["extra"]
    assert len(seen) == 4 and x["sha256"] == hashlib.sha256(PDF).hexdigest()
    assert Path(x["saved_path"]).read_bytes() == PDF and Path(x["saved_path"]) != Path(first["saved_path"])
    assert Path(first["saved_path"]).read_bytes() == PDF[:-40]


async def test_same_bytes_from_a_later_capture_written_once_and_both_fetches_recorded(folder):
    later = "/20261114/20261101012040/" + URL
    standard(pdf_response())
    first = await run()
    standard(pdf_response(), inner=later)
    second = await run(ts="20261101012040")
    x = second["items"][0]["extra"]
    assert "ALREADY_SAVED" in codes(second) and x["already_saved"] is True
    assert x["file"] == first["items"][0]["extra"]["file"] and len(data_files(folder)) == 1
    prov = json.loads((folder / x["provenance_file"]).read_text(encoding="utf-8"))
    assert [f["capture_timestamp"] for f in prov["fetches"]] == ["20260501012409", "20261101012040"]


@pytest.mark.parametrize("page", [PREMISES, PREMISES_JA])
async def test_premises_only_is_a_finding_and_saves_nothing(folder, page):
    standard(httpx.Response(403, text=page))
    env = await run()
    x = env["items"][0]["extra"]
    assert x["status"] == "ndl_premises_only" and x["saved"] is False and "NDL_PREMISES_ONLY" in codes(env)
    assert list(folder.iterdir()) == []


async def test_viewer_404_is_no_capture_not_absence(folder):
    serve([(S.VIEWER_BASE, httpx.Response(404, text=NOT_FOUND))])
    env = await run()
    assert env["items"] == [] and {"VIEWER_404", "NO_CAPTURE_AT_THIS_ADDRESS"} <= set(codes(env))
    assert env["suggestions"] and list(folder.iterdir()) == []
    msg = next(d["message"] for d in env["diagnostics"] if d["code"] == "NO_CAPTURE_AT_THIS_ADDRESS")
    assert "not evidence" in msg


async def test_viewer_500_not_found_page_is_no_capture(folder):
    serve([(S.VIEWER_BASE, httpx.Response(500, text=NOT_FOUND))])
    env = await run()
    assert {"VIEWER_500", "NO_CAPTURE_AT_THIS_ADDRESS"} <= set(codes(env)) and list(folder.iterdir()) == []


async def test_frame_404_is_no_capture(folder):
    standard(httpx.Response(404, text=NOT_FOUND))
    env = await run()
    assert env["items"][0]["extra"]["status"] == "archived_error_status"
    assert {"CAPTURE_404", "NO_CAPTURE_AT_THIS_ADDRESS"} <= set(codes(env)) and list(folder.iterdir()) == []


async def test_plain_403_is_neither_premises_nor_throttle(folder):
    standard(httpx.Response(403, text="<html>Forbidden</html>"))
    env = await run()
    assert "CAPTURE_403" in codes(env) and "NDL_PREMISES_ONLY" not in codes(env)
    assert "WARP_UNAVAILABLE" not in codes(env) and list(folder.iterdir()) == []


# ---------------------------------------------------------------- throttling

async def test_throttle_notice_on_the_file_is_unavailable_not_refusal(folder):
    standard(httpx.Response(403, text=THROTTLE))
    env = await run()
    assert "WARP_UNAVAILABLE" in codes(env) and "CAPTURE_403" not in codes(env)
    msg = next(d["message"] for d in env["diagnostics"] if d["code"] == "WARP_UNAVAILABLE")
    assert "throttle" in msg and "not an absence" in msg and list(folder.iterdir()) == []


async def test_throttle_notice_on_the_viewer(folder):
    serve([(S.VIEWER_BASE, httpx.Response(403, text=THROTTLE))])
    env = await run()
    assert "WARP_UNAVAILABLE" in codes(env) and "VIEWER_403" not in codes(env)


async def test_throttle_notice_on_the_timemap_reaches_the_older_tools():
    serve([(S.TIMEMAP_BASE, httpx.Response(403, text=THROTTLE))])
    assert "WARP_UNAVAILABLE" in codes(await S.list_captures("https://www.ndl.go.jp/"))
    assert "WARP_UNAVAILABLE" in codes(await S.nearest_capture("https://www.ndl.go.jp/", "2026"))


@pytest.mark.parametrize("status", [429, 503])
async def test_slow_down_statuses_on_the_file(folder, status):
    standard(httpx.Response(status))
    assert "WARP_UNAVAILABLE" in codes(await run()) and list(folder.iterdir()) == []


async def test_timeout_and_broken_stream_leave_nothing_behind(folder):
    def boom(req):
        raise httpx.ReadTimeout("slow", request=req)
    standard(boom)
    assert "WARP_UNAVAILABLE" in codes(await run())

    async def half():
        yield PDF[:200]
        raise httpx.ReadError("connection reset")
    standard(httpx.Response(200, content=half(), headers={"content-type": "application/pdf"}))
    env = await run()
    assert "WARP_UNAVAILABLE" in codes(env) and "nothing was saved" in json.dumps(env)
    assert list(folder.iterdir()) == []


async def test_deadline_stops_a_file_that_never_finishes(folder, monkeypatch):
    monkeypatch.setattr(S, "FILE_DEADLINE", 0.15)

    async def drip():
        while True:
            yield b"x" * 10
            await asyncio.sleep(0.05)
    standard(httpx.Response(200, content=drip(), headers={"content-type": "application/pdf"}))
    t0 = time.monotonic()
    env = await run()
    assert "WARP_UNAVAILABLE" in codes(env) and time.monotonic() - t0 < 3 and list(folder.iterdir()) == []


# ---------------------------------------------------------------- what is not saved

async def test_no_folder_means_no_request(monkeypatch):
    monkeypatch.delenv(F.DOWNLOAD_ENV, raising=False)
    seen = []
    standard(pdf_response(), seen=seen)
    env = await run()
    assert env["items"] == [] and "DOWNLOAD_DIR_NOT_SET" in codes(env) and seen == []


async def test_declared_size_over_the_limit(folder, monkeypatch):
    monkeypatch.setattr(S, "MAX_FILE_BYTES", 100)
    standard(pdf_response())
    env = await run()
    x = env["items"][0]["extra"]
    assert "FILE_TOO_LARGE" in codes(env) and x["status"] == "too_large" and x["declared_bytes"] == len(PDF)
    assert list(folder.iterdir()) == []


async def test_undeclared_size_passes_the_limit_while_arriving(folder, monkeypatch):
    monkeypatch.setattr(S, "MAX_FILE_BYTES", 1000)

    async def big():
        for _ in range(50):
            yield b"%PDF-" + b"x" * 95
    standard(httpx.Response(200, content=big(), headers={"content-type": "application/pdf"}))
    env = await run()
    assert "FILE_TOO_LARGE" in codes(env) and list(folder.iterdir()) == []


async def test_short_body_is_incomplete_not_saved(folder):
    standard(httpx.Response(200, content=PDF[:300], headers={"content-type": "application/pdf",
                                                            "content-length": str(len(PDF))}))
    env = await run()
    x = env["items"][0]["extra"]
    assert "FILE_INCOMPLETE" in codes(env) and x["received_bytes"] == 300 and list(folder.iterdir()) == []


async def test_empty_body(folder):
    standard(httpx.Response(200, content=b"", headers={"content-type": "application/pdf"}))
    assert "EMPTY_FILE" in codes(await run()) and list(folder.iterdir()) == []


async def test_redirect_loop_is_capped_and_saves_nothing(folder):
    seen = []
    standard(httpx.Response(302, headers={"location": INNER}), seen=seen)
    env = await run()
    assert "REDIRECT_HOP_LIMIT" in codes(env)
    assert env["items"][0]["extra"]["status"] == "archived_redirect_unresolved"
    assert len(seen) == 2 + 2 * S.MAX_REDIRECT_HOPS and list(folder.iterdir()) == []


@pytest.mark.parametrize("url,ts", [
    (URL, "2026"), (URL, "20261301000000"), (URL, ""), ("javascript:alert(1)", TS),
    ("https://warp.ndl.go.jp/web/20260501001404/https://a.go.jp/x.pdf", TS), ("", TS), ("file:///c:/x.pdf", TS),
])
async def test_bad_arguments_request_nothing(folder, url, ts):
    seen = []
    standard(pdf_response(), seen=seen)
    env = valid(await S.fetch_file(url, ts))
    assert "INVALID_INPUT" in codes(env) and seen == [] and list(folder.iterdir()) == []


# ---------------------------------------------------------------- what the file is

async def test_archived_redirect_is_followed_through_the_viewer(folder):
    inner2 = "/20260514/20260502000000/https://www.bunka.go.jp/new/x.pdf"
    seen = []
    serve([
        (S.VIEWER_BASE + "20260501012409/https://www.bunka.go.jp/new/x.pdf", httpx.Response(200, text=viewer(inner2))),
        (S.VIEWER_BASE, httpx.Response(200, text=viewer(INNER))),
        (S.BASE + inner2, pdf_response()),
        (S.BASE + INNER, httpx.Response(301, headers={"location": "/20260514/20260501012409/https://www.bunka.go.jp/new/x.pdf"})),
    ], seen)
    env = await run()
    x = env["items"][0]["extra"]
    assert x["status"] == "saved" and x["original_url"] == "https://www.bunka.go.jp/new/x.pdf"
    assert x["capture_timestamp"] == "20260502000000" and len(x["redirects"]) == 1 and len(seen) == 4
    assert Path(x["saved_path"]).read_bytes() == PDF


async def test_error_page_served_in_place_of_a_pdf_is_saved_as_what_it_is(folder):
    page = "<html><body>お探しのページは見つかりませんでした</body></html>".encode("utf-8")
    standard(httpx.Response(200, content=page, headers={"content-type": "text/html; charset=utf-8"}))
    env = await run()
    x = env["items"][0]["extra"]
    assert x["file"].endswith(".html") and {"CONTENT_NOT_AS_NAMED", "HTML_AS_REPLAYED"} <= set(codes(env))
    assert "page_count" not in x


async def test_pdf_bytes_win_over_a_wrong_header(folder):
    inner = "/1/20200101000000/https://a.go.jp/dl.php?id=3"
    standard(httpx.Response(200, content=PDF, headers={"content-type": "application/octet-stream"}), inner=inner)
    x = (await run("https://a.go.jp/dl.php?id=3", "20200101000000"))["items"][0]["extra"]
    assert x["file"].endswith(".pdf") and x["page_count"] == 2


@pytest.mark.parametrize("path,ctype,ext", [
    ("/t/hyo1.xls", "application/vnd.ms-excel", ".xls"),
    ("/t/hyo1.xlsx", "application/octet-stream", ".xlsx"),
    ("/t/kisha.jtd", "application/octet-stream", ".jtd"),
    ("/t/data", "application/x-unknown", ".bin"),
    ("/t/tokei.csv", "text/csv; charset=Shift_JIS", ".csv"),
    ("/t/a.JPG", "image/jpeg", ".jpg"),
])
async def test_other_file_types_keep_a_sensible_extension(folder, path, ctype, ext):
    inner = "/1/20200101000000/https://a.go.jp" + path
    body = b"\xd0\xcf\x11\xe0 not a pdf " + path.encode()
    standard(httpx.Response(200, content=body, headers={"content-type": ctype}), inner=inner)
    env = await run("https://a.go.jp" + path, "20200101000000")
    x = env["items"][0]["extra"]
    assert x["file"].endswith(ext) and Path(x["saved_path"]).read_bytes() == body
    assert "CONTENT_NOT_AS_NAMED" not in codes(env) and "page_count" not in x


async def test_garbage_that_claims_to_be_a_pdf_is_saved_and_said_to_be_unread(folder):
    body = b"%PDF-1.7\n" + bytes(range(256)) * 4
    standard(pdf_response(body))
    env = await run()
    x = env["items"][0]["extra"]
    assert x["status"] == "saved" and Path(x["saved_path"]).read_bytes() == body
    assert x.get("text_layer") != "full"


async def test_gzip_encoded_body_is_not_called_incomplete(folder):
    import gzip
    gz = gzip.compress(PDF)
    standard(httpx.Response(200, content=gz, headers={"content-type": "application/pdf", "content-encoding": "gzip",
                                                     "content-length": str(len(gz))}))
    env = await run()
    assert "FILE_INCOMPLETE" not in codes(env) and Path(env["items"][0]["extra"]["saved_path"]).read_bytes() == PDF


# ---------------------------------------------------------------- the folder

HOSTILE = [
    "https://a.go.jp/../../../../Windows/System32/x.pdf",
    "https://a.go.jp/dl.php?file=..%2F..%2F..%2Fsecret.pdf",
    "https://a.go.jp/%2e%2e/%2e%2e/x.pdf",
    "https://a.go.jp/a\\..\\..\\x.pdf",
    "https://a.go.jp/報告書（最終版）.pdf",
    "https://a.go.jp/" + "x" * 900 + ".pdf",
    "https://a.go.jp/con.pdf",
    "https://a.go.jp/x.pdf:stream",
    "https://xn--wgv71a119e.go.jp/x.pdf",
    "https://user:pw@a.go.jp:8443/x.pdf",
]


@pytest.mark.parametrize("url", HOSTILE)
async def test_no_address_can_name_a_file_outside_the_folder(folder, url):
    def frame(req):
        return pdf_response()

    def view(req):
        target = str(req.url)[len(S.VIEWER_BASE) + 15:]
        return httpx.Response(200, text=viewer("/1/20200101000000/" + target))
    serve([(S.VIEWER_BASE, view), (S.BASE + "/1/", frame)])
    before = set(folder.parent.rglob("*"))
    env = valid(await S.fetch_file(url, "20200101000000"))
    for it in env["items"]:
        if it["extra"].get("saved"):
            p = Path(it["extra"]["saved_path"])
            assert p.parent == folder and p.read_bytes() == PDF and len(p.name) < 120
            assert all(ch.isalnum() or ch in "._-" for ch in p.name)
    new = set(folder.parent.rglob("*")) - before
    assert all(p.parent == folder for p in new)


async def test_write_failure_is_reported_and_nothing_is_claimed(folder, monkeypatch):
    standard(pdf_response())

    def refuse(path, data):
        raise PermissionError("locked")
    monkeypatch.setattr(F, "write_atomic", refuse)
    env = await run()
    x = env["items"][0]["extra"]
    assert "DOWNLOAD_DIR_UNUSABLE" in codes(env) and x["saved"] is False and "SAVED" not in codes(env)
    assert "sha256" not in x and not any(i.startswith("sha256:") for i in env["receipt"]["result_ids"])


async def test_provenance_failure_does_not_unsay_the_save(folder, monkeypatch):
    standard(pdf_response())
    real = F.write_atomic

    def picky(path, data):
        if path.name.endswith(".provenance.json"):
            raise OSError("disk full")
        return real(path, data)
    monkeypatch.setattr(F, "write_atomic", picky)
    env = await run()
    x = env["items"][0]["extra"]
    assert x["saved"] is True and x["provenance_file"] is None and "PROVENANCE_NOT_WRITTEN" in codes(env)
    assert Path(x["saved_path"]).read_bytes() == PDF


async def test_folder_that_is_a_file(tmp_path, monkeypatch):
    f = tmp_path / "not-a-folder"
    f.write_text("x")
    monkeypatch.setenv(F.DOWNLOAD_ENV, str(f))
    seen = []
    standard(pdf_response(), seen=seen)
    env = await run()
    assert "DOWNLOAD_DIR_UNUSABLE" in codes(env) and seen == []


async def test_a_file_already_there_under_the_same_name_but_different_bytes_is_not_trusted(folder):
    standard(pdf_response())
    sha = hashlib.sha256(PDF).hexdigest()
    impostor = folder / f"warp-www.bunka.go.jp-20260501012409-{sha[:12]}.pdf"
    impostor.write_bytes(b"%PDF- something else entirely")
    env = await run()
    x = env["items"][0]["extra"]
    assert x["already_saved"] is False and Path(x["saved_path"]).read_bytes() == PDF
    # the file that was there is left exactly as it was, and the new one sits beside it
    assert impostor.read_bytes() == b"%PDF- something else entirely"
    assert Path(x["saved_path"]).name == impostor.stem + "-2.pdf"
    again = (await run())["items"][0]["extra"]
    assert again["already_saved"] is True and again["file"] == x["file"] and len(data_files(folder)) == 2


# ---------------------------------------------------------------- serial and spaced

async def test_requests_never_overlap_and_keep_their_spacing(folder, monkeypatch):
    monkeypatch.setattr(S, "MIN_REQUEST_INTERVAL", 0.05)
    S._last_request_at = 0.0
    live, peak, starts = 0, 0, []

    async def handler(req: httpx.Request):
        nonlocal live, peak
        live += 1
        peak = max(peak, live)
        starts.append(time.monotonic())
        await asyncio.sleep(0.02)
        live -= 1
        u = str(req.url)
        if u.startswith(S.TIMEMAP_BASE):
            return httpx.Response(200, text="")
        if u.startswith(S.VIEWER_BASE):
            return httpx.Response(200, text=viewer(INNER))
        return pdf_response()
    S._TRANSPORT = httpx.MockTransport(handler)
    await asyncio.gather(
        S.fetch_file(URL, TS), S.fetch_file(URL, TS), S.list_captures(URL),
        S.read_capture(URL, TS), S.fetch_file(URL, TS))
    # nine requests if every fetch asks for the file, seven if the later two find it saved
    assert peak == 1 and 7 <= len(starts) <= 9
    gaps = [b - a for a, b in zip(starts, starts[1:])]
    # Windows on Python <= 3.12 ticks time.monotonic() at 15.6 ms, so allow two ticks.
    tol = 2 * max(time.get_clock_info("monotonic").resolution, 0.001)
    assert min(gaps) >= 0.05 - tol, gaps
    assert len(data_files(folder)) == 1


# ---------------------------------------------------------------- size

async def test_twenty_megabytes_arrive_whole(folder):
    rng = random.Random(7)
    body = b"%PDF-1.4\n" + rng.randbytes(20 * 1024 * 1024)

    async def chunks():
        for i in range(0, len(body), 65536):
            yield body[i:i + 65536]
    standard(httpx.Response(200, content=chunks(), headers={"content-type": "application/pdf"}))
    env = await run()
    x = env["items"][0]["extra"]
    assert x["bytes"] == len(body) and x["sha256"] == hashlib.sha256(body).hexdigest()
    assert F._sha_file(Path(x["saved_path"])) == x["sha256"]


# ---------------------------------------------------------------- the stress run

STATUSES = [200] * 12 + [301, 302, 403, 403, 404, 429, 500, 503, 206, 204]
TYPES = ["application/pdf", "text/html", "text/html; charset=Shift_JIS", "application/octet-stream", "",
         "application/vnd.ms-excel", "image/jpeg", "APPLICATION/PDF", "text/plain", "application/x-lzh"]
PIECES = ["a", "報告", "..", "%2e%2e", " ", "x.pdf", "y.xls", "index.html", "dl.php?f=1&g=../z", "A" * 60, "%00", "~"]


STRESS_N = int(os.environ.get("WARP_STRESS_N", "120"))
STRESS_SEED = int(os.environ.get("WARP_STRESS_SEED", "20261121"))


async def test_stress_random_captures_keep_every_invariant(folder):
    """Random statuses, types, bodies, lengths and addresses. Whatever WARP is made to
    say, the tool answers with a valid envelope, and either saves exactly what was served
    (inside the folder, named by its hash, with a provenance record) or saves nothing.
    120 captures by default; WARP_STRESS_N and WARP_STRESS_SEED set a longer run."""
    rng = random.Random(STRESS_SEED)
    saved = unsaved = refused = 0
    for i in range(STRESS_N):
        status = rng.choice(STATUSES)
        ctype = rng.choice(TYPES)
        kind = rng.randrange(6)
        body = (PDF if kind == 0 else PDF2 if kind == 1 else b"%PDF-" + rng.randbytes(rng.randrange(0, 600))
                if kind == 2 else rng.randbytes(rng.randrange(0, 3000)) if kind == 3
                else THROTTLE.encode() if kind == 4 else PREMISES.encode())
        headers = {"content-type": ctype} if ctype else {}
        if rng.random() < 0.15:
            headers["content-length"] = str(len(body) + rng.choice([-1, 1, 500]))
        if status in (301, 302):
            headers["location"] = rng.choice([INNER, "/1/20200101000000/https://b.go.jp/z.pdf", "nonsense", ""])
        url = "https://" + rng.choice(["a.go.jp", "www.city.x.lg.jp", "b.go.jp:8080"]) + "/" + "/".join(
            rng.choice(PIECES) for _ in range(rng.randrange(1, 5)))
        ts = rng.choice([TS, "20100412040708", "20261101012040"])
        frame_resp = httpx.Response(status, content=body, headers=headers)

        def view(req, _u=url):
            return httpx.Response(200, text=viewer("/7/20200101000000/" + str(req.url)[len(S.VIEWER_BASE) + 15:]))
        serve([(S.VIEWER_BASE, view), (S.BASE + "/7/", frame_resp), (S.BASE + "/1/", frame_resp),
               (S.BASE + INNER, frame_resp)])
        before = set(data_files(folder))
        env = valid(await S.fetch_file(url, ts))
        new = set(data_files(folder)) - before
        assert not list(folder.glob(".*.part")) and all(p.parent == folder for p in new), (i, url)
        if not env["items"]:
            refused += 1
            assert not new, (i, codes(env))
            continue
        x = env["items"][0]["extra"]
        if x.get("saved"):
            saved += 1
            p = Path(x["saved_path"])
            assert p.parent == folder and (status == 200 or x.get("refetched") is False), (i, status)
            assert hashlib.sha256(p.read_bytes()).hexdigest() == x["sha256"], i
            if x.get("refetched") is False:
                continue  # an address already saved from; the mock serves it other bytes, WARP would not
            assert x["sha256"] == hashlib.sha256(body).hexdigest(), i
            assert x["sha256"][:12] in p.name and new <= {p}, (i, new)
            prov = json.loads((folder / x["provenance_file"]).read_text(encoding="utf-8"))
            assert prov["file"] == p.name and prov["sha256"] == x["sha256"], i
        else:
            unsaved += 1
            assert not new and "sha256" not in x, (i, codes(env))
    # the run must actually have exercised all three branches
    assert saved > STRESS_N // 10 and unsaved > STRESS_N // 10, (saved, unsaved, refused)
    print(f"stress: n={STRESS_N} seed={STRESS_SEED} saved={saved} unsaved={unsaved} refused={refused}")


# ---------------------------------------------------------------- the contract

def test_the_tool_is_registered_and_the_three_older_tools_remain():
    from bibliograph import server as suite
    names = set(suite._registry(suite.Suite().mcp))
    assert {"warp_list_captures", "warp_nearest_capture", "warp_read_capture", "warp_fetch_file"} <= names


# ---------------------------------------------------------------- found by the stress run

async def test_japanese_file_name_in_the_address_no_longer_breaks_reading_or_saving(folder):
    """Until 0.3.0 an address with a kanji file name raised UnicodeEncodeError out of
    warp_read_capture: the viewer URL went into the Referer header unencoded."""
    u = "https://www.city.example.lg.jp/kouhou/報告書（最終版）.pdf"
    seen = []

    def view(req):
        return httpx.Response(200, text=viewer("/1/20200101000000/" + str(req.url)[len(S.VIEWER_BASE) + 15:]))
    serve([(S.VIEWER_BASE, view), (S.BASE + "/1/", pdf_response())], seen)
    read = valid(await S.read_capture(u, "20200101000000"))
    assert read["items"][0]["extra"]["status"] == "non_html"
    env = valid(await S.fetch_file(u, "20200101000000"))
    x = env["items"][0]["extra"]
    assert x["status"] == "saved" and Path(x["saved_path"]).read_bytes() == PDF
    assert all(r.headers.get("referer", "").isascii() for r in seen)
    assert "%E5%A0%B1" in seen[1].headers["referer"]


# ---------------------------------------------------------------- found by the live run

async def test_read_capture_recognises_the_japanese_premises_only_page():
    """WARP served this page in Japanese on 21 Nov 2026 (title 館内限定公開). The English
    marker alone made every premises-only capture a CAPTURE_403."""
    inner = "/20100417/20100412040708/https://www.mhlw.go.jp/"
    standard(httpx.Response(403, text=PREMISES_JA), inner=inner)
    env = valid(await S.read_capture("https://www.mhlw.go.jp/", "20100412040708"))
    assert env["items"][0]["extra"]["status"] == "ndl_premises_only"
    assert "NDL_PREMISES_ONLY" in codes(env) and "CAPTURE_403" not in codes(env)


BLOCKED = ('<!DOCTYPE HTML PUBLIC "-//W3C//DTD HTML 4.01 Transitional//EN"><HTML><HEAD><TITLE>ERROR: The request '
           "could not be satisfied</TITLE></HEAD><BODY><H1>403 ERROR</H1><H2>The request could not be satisfied.</H2>"
           "Request blocked. We can't connect to the server for this app or website at this time. There might be "
           "too much traffic or a configuration error. Try again later, or contact the app or website owner."
           "</BODY></HTML>")


async def test_front_end_refusal_is_about_the_client_not_the_capture(folder):
    """CloudFront's own 403 page, as served to the fetch source's requests on 21 Nov 2026."""
    standard(httpx.Response(403, text=BLOCKED))
    env = await run()
    msg = next(d["message"] for d in env["diagnostics"] if d["code"] == "WARP_UNAVAILABLE")
    assert "refusal of this client" in msg and "CAPTURE_403" not in codes(env) and list(folder.iterdir()) == []
    serve([(S.VIEWER_BASE, httpx.Response(403, text=BLOCKED))])
    read = valid(await S.read_capture(URL, TS))
    assert "WARP_UNAVAILABLE" in codes(read) and "VIEWER_403" not in codes(read)

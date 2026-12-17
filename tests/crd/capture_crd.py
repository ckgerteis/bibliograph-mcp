"""Capture Reference Kyōdō (CRD) API 2.0 fixtures for tests/crd.

    .venv/bin/python tests/crd/capture_crd.py            (all)
    .venv/bin/python tests/crd/capture_crd.py NAME ...   (only those; a dated log is written)

Requests are serial and SPACING seconds apart. Each response is written as
CRD sent it, with capture-log.json (URL, status, content type, bytes) and
SHA256SUMS. Nothing is edited.
"""
from __future__ import annotations

import datetime as _dt
import hashlib
import json
import sys
import time
from pathlib import Path

import httpx

URL = "https://crd.ndl.go.jp/api/refsearch"
SPACING = 2.0
UA = "bibliograph-mcp crd fixture capture (interactive scholarly use; serial requests 2 s apart)"
OUT = Path(__file__).parent / "fixtures"
REF = "1000364268"  # 赤坂にあった引揚者寮、引揚者住宅について知りたい。(港区立みなと図書館)

# (file name, params)
REQUESTS = [
    ("reference_hikiage_n20_p1.xml",
     {"type": "reference", "query": 'anywhere all "引揚"', "results_num": "20", "results_get_position": "1"}),
    ("reference_hikiage_n20_p21.xml",
     {"type": "reference", "query": 'anywhere all "引揚"', "results_num": "20", "results_get_position": "21"}),
    ("reference_question_hikiage_ryo.xml",
     {"type": "reference", "query": 'question all "引揚者 寮"', "results_num": "20"}),
    ("reference_hikiage_academic.xml",
     {"type": "reference", "query": 'anywhere all "引揚"', "lib-group": "academic", "results_num": "20"}),
    ("reference_zero.xml",
     {"type": "reference", "query": 'anywhere all "zzqqxxjjvvkk"', "results_num": "20"}),
    ("reference_beyond_end.xml",
     {"type": "reference", "query": 'anywhere all "引揚"', "results_num": "20", "results_get_position": "100001"}),
    ("manual_hikiage.xml",
     {"type": "manual", "query": 'anywhere all "引揚"', "results_num": "20"}),
    ("collection_hikiage.xml",
     {"type": "collection", "query": 'anywhere all "引揚"', "results_num": "20"}),
    ("profile_kobunsho.xml",
     {"type": "profile", "query": 'anywhere all "公文書"', "results_num": "20"}),
    (f"reference_sysid_{REF}.xml",
     {"type": "reference", "query": f'sys-id = "{REF}"'}),
    ("reference_sysid_unknown.xml",
     {"type": "reference", "query": 'sys-id = "9999999999"'}),
    ("error_unknown_field.xml",
     {"type": "reference", "query": 'nosuchfield all "引揚"', "results_num": "20"}),
    ("error_all_with_field.xml",
     {"type": "all", "query": 'question all "引揚"', "results_num": "20"}),
    ("error_no_query.xml",
     {"type": "reference", "results_num": "20"}),
    ("rss_hikiage_n5.xml",
     {"type": "reference", "query": 'anywhere all "引揚"', "results_num": "5", "results_format": "rss"}),
    ("manual_sysid_2000030589.xml",
     {"type": "manual", "query": 'sys-id = "2000030589"'}),
    ("collection_sysid_3000004663.xml",
     {"type": "collection", "query": 'sys-id = "3000004663"'}),
    ("profile_libid_only_9000007.xml",
     {"type": "profile", "lib-id": "9000007"}),
    ("profile_libid_regdate_9000007.xml",
     {"type": "profile", "lib-id": "9000007", "reg-date_from": "19000101"}),
    ("reference_hikiage_crt2020.xml",
     {"type": "reference", "query": 'anywhere all "引揚"', "crt-date_from": "20200101",
      "crt-date_to": "20201231", "results_num": "20"}),
    ("reference_hikiage_any_phrase.xml",
     {"type": "reference", "query": 'question any "引揚 復員"', "results_num": "5"}),
    # added after review: the parameters the tool always sends, exact match, one library
    ("reference_hikiage_n20_p1_sorted.xml",
     {"type": "reference", "query": 'anywhere all "引揚"', "sort": "fit", "sort_order": "desc",
      "results_num": "20", "results_get_position": "1"}),
    ("reference_exact_hikiagesha.xml",
     {"type": "reference", "query": 'anywhere = "引揚者"', "sort": "fit", "sort_order": "desc",
      "results_num": "20", "results_get_position": "1"}),
    ("reference_hikiage_libid_2300158.xml",
     {"type": "reference", "query": 'anywhere all "引揚"', "lib-id": "2300158", "sort": "fit",
      "sort_order": "desc", "results_num": "20", "results_get_position": "1"}),
]


def main(argv: list[str]) -> int:
    only = set(argv)
    OUT.mkdir(parents=True, exist_ok=True)
    log = {"captured_at": _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="seconds"),
           "user_agent": UA, "spacing_seconds": SPACING, "requests": []}
    with httpx.Client(timeout=60.0, follow_redirects=True, headers={"User-Agent": UA}) as client:
        todo = [r for r in REQUESTS if not only or r[0] in only]
        for i, (name, params) in enumerate(todo):
            if i:
                time.sleep(SPACING)
            resp = client.get(URL, params=params)
            (OUT / name).write_bytes(resp.content)
            log["requests"].append({"file": name, "url": str(resp.request.url), "status": resp.status_code,
                                    "content_type": resp.headers.get("content-type"),
                                    "bytes": len(resp.content), "final_url": str(resp.url)})
            print(f"{resp.status_code} {len(resp.content):>8} {name}")
    log_path = OUT / ("capture-log.json" if not only else
                      f"capture-log-{_dt.datetime.now(_dt.timezone.utc):%Y%m%dT%H%M%SZ}.json")
    log_path.write_text(json.dumps(log, ensure_ascii=False, indent=1), encoding="utf-8")
    names = sorted(p.name for p in OUT.iterdir() if p.is_file() and p.name not in ("SHA256SUMS", ".gitattributes"))
    (OUT / "SHA256SUMS").write_text(
        "".join(f"{hashlib.sha256((OUT / n).read_bytes()).hexdigest()}  {n}\n" for n in names),
        encoding="utf-8", newline="\n")
    print(f"Wrote {len(names)} files and SHA256SUMS to {OUT}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

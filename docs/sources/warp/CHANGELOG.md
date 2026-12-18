# Changelog

## 0.3.1 - 2026-12-17

Released in shoshi 1.12.1 (public in bibliograph 2.1.0).

- **User-Agent names the project, not a person.** The header sent to WARP
  read `warp-mcp/<version> (... contact <the author's institutional email address>)`. It now reads
  `bibliograph-mcp warp/<version> (scholarly research, one page at a time;
  +https://github.com/ckgerteis/bibliograph-mcp)`, the form the other sources use.
  No request changes otherwise.

## 0.3.0 - 2026-11-21

Not yet in a bibliograph release.

- **New tool: `warp_fetch_file`.** Saves one archived file from a capture into
  `BIBLIOGRAPH_DOWNLOAD_DIR`, with its SHA-256 and a provenance record in the fetch
  source's shape. This changes an undertaking: until now the server stored
  nothing but the receipt line and answered a PDF with `NON_HTML`. The file is
  read through this server's own client, serial and spaced like every other
  request, because WARP's front end refuses the fetch source's requests
  (HTTP 403 "Request blocked" on a frame address this client was served,
  21 Nov 2026; their User-Agent and Accept header both differ from this
  client's, and which decides was not isolated). Saved, premises-only and
  no-capture are told apart; only a whole HTTP 200 body under 100 MB is saved;
  a file already in the folder under the same name with other bytes is left
  alone. See the README's "Saving a file".
- **Fixed: an address with a non-ASCII character raised `UnicodeEncodeError`
  out of `warp_read_capture`.** The viewer URL went into the `Referer` header
  unencoded, so any capture whose address carries a kanji file name failed
  before the second request was made. Found by the stress run; the header is
  now percent-encoded.
- **WARP's high-traffic notice is throttling.** An HTTP 403 whose body reads
  「ただいまアクセスが集中しており表示が出来ません」 is reported as
  `WARP_UNAVAILABLE` from every tool and named for what it is. A read used to
  report it as `VIEWER_403` or `CAPTURE_403`, and the TimeMap tools as a bare
  "answered HTTP 403".
- **Fixed: premises-only captures were reported as `CAPTURE_403`.** WARP now serves
  its premises-only page in Japanese (title 「館内限定公開」, seen 21 Nov 2026), and
  the server looked only for the English wording it saw on 18 Sep. Both are
  recognised, in `warp_read_capture` and `warp_fetch_file`.
- A capture already saved is not requested again: `warp_fetch_file` makes the
  viewer request, finds the capture's address in a provenance record, checks
  the file on disk still has the recorded SHA-256, and answers `ALREADY_SAVED`
  with `refetched: false`. A damaged copy is not believed; the file is fetched
  again and saved beside it.
- **A refusal by WARP's front end is named as one.** CloudFront's own HTTP 403
  page ("Request blocked") is reported as `WARP_UNAVAILABLE` with a message
  saying the client was refused, where it was `VIEWER_403` or `CAPTURE_403`.
  Measured 21 Nov 2026: the fetch source's requests got that page for a
  frame address, pinned to an IP or not, and this server's were served the
  file. The two differ in User-Agent and Accept header, changed together in
  the test, so which of them decides was not isolated (corrected 24 Nov 2026).
- `NON_HTML` now points to `warp_fetch_file`.

## 0.2.1 - 2026-10-07

Repairs of 7 October 2026, released in shoshi 1.2.0 (public in bibliograph 2.0.0). See bibliograph's CHANGELOG for the detail.

## 0.2.0 — 2026-09-24
- **Family envelope adopted.** All three tools now answer through
  `mediation.build_envelope`/`mediation.emit`, matching the rest of the
  family (cinii, jstage, ndl, ndl_dl): `matching_mode` `"exact_url"`, one
  item per capture (`record_type: "web_capture"`, URL in `ids.url_ja`/
  `url_en`, capture-specific fields in `extra`), typed `diagnostics[]`,
  `suggestions[]` for alternate URL spellings, a receipt, and attribution.
  This is a breaking change from 0.1.0's bespoke JSON shape.
- The separate `ledger.record_request` call is gone; `mediation.emit()`
  deposits the receipt once, so nothing is recorded twice.
- See `README.md`'s "Response format" section for the field mapping and the
  diagnostic code registry.

## 0.1.0 — 2026-09-18
- First version: `warp_list_captures`, `warp_nearest_capture`, `warp_read_capture` over WARP's Memento TimeMap and viewer pages.
- Serial requests, 3 s floor, redirect cap 3, no caching; premises-only captures reported as such; family ledger vendored.

# crd — Reference Kyōdō Database (レファレンス協同データベース)

Search and record reads over the Reference Kyōdō Database (CRD), the National
Diet Library's shared record of the reference questions Japanese libraries
have answered, with the sources they used, and of their research guides
(調べ方マニュアル), special collections and library profiles. No key, no
configuration.

| Endpoint | What it is | Documented |
|---|---|---|
| `GET https://crd.ndl.go.jp/api/refsearch` | API 2.0: CQL query, XML or RSS 2.0 | yes: [help page 7](https://crd.ndl.go.jp/jp/help/general/help_07.html) and the [API 2.0 specification](https://crd.ndl.go.jp/jp/help/general/help_07_api_2.html), read 13 December 2026 |

Endpoint knowledge was first read from jp-lit-mcp 0.19.2 (`src/sources/crd`,
MIT; its notice is in NOTICE). The module is a rewrite to bibliograph's contract.
jp-lit asked for RSS and split the description text back into fields; this
source asks for the XML format, which gives every field as its own element.

## Terms

From help page 7 (read 13 December 2026):

- The API may be used only where no economic return is received
  (営利を目的としない). The coverage note of every envelope says so. Do not
  use these records in paid work.
- Displays must say that the CRD API is used, and must name the library that
  contributed each record, which holds its copyright. Every envelope's
  attribution says this, and each record names its library in
  `source.holding_org`.
- The NDL asks continuous users to tell its secretariat who they are. This
  source is for interactive use and never pages by itself.

## Tools

| Tool | Returns |
|---|---|
| `crd_search` | Matching records of one type: the question (or guide theme, collection name, library name), the contributing library, keywords, NDC, creation and update dates, the registration number, and the record's other fields cut short (main text to 300 characters, other texts to 150, three cited sources; `bibl_count` gives them all) |
| `crd_get_record` | One record in full: for a reference case the question, answer, answering process, prior research, every cited source with ISBN and page note, referrals, contributors, keywords and NDC. The main text (answer, guide, outline or feature) is read in windows of 12,000 characters with `text_offset`; other texts are cut at 3,000 |

`crd_get_record` takes the record URL a hit gives
(`https://crd.ndl.go.jp/reference/detail?page=ref_view&id=1000364268`), the
10-digit registration number (`1000364268`), or a library profile's 7-digit
library code (`9000007`).

## Conditions (`crd_search`)

| Parameter | API 2.0 | Notes |
|---|---|---|
| `query` | the CQL term | double quotes are removed; the words go inside one quoted term |
| `type` | `type` | `reference` (default), `manual`, `collection`, `profile`; `all` is not offered, because it allows `anywhere` only |
| `field` | the CQL index | `anywhere` (default) or one field of the type, as the specification lists them; any other is refused before a request |
| `match` | the CQL relation | `all` (every word), `any` (one word or more), `exact` (`=`, a phrase) |
| `library_group` | `lib-group` | `ndl`, `public`, `academic`, `special`, `school`, `archives` |
| `library_id` | `lib-id` | a 7-digit library code |
| `created_from`, `created_to` | `crt-date_from`, `crt-date_to` | reference and manual only |
| `sort`, `sort_order` | `sort`, `sort_order` | the sort keys the specification gives for the type; `fit desc` (most relevant first) by default |
| `size`, `start` | `results_num`, `results_get_position` | `size` 1–50, default 10; `start` 0-based |

## Behaviour probed on 13 December 2026

Every point here rests on a response saved in `tests/crd/fixtures`, captured
by `tests/crd/capture_crd.py` (serial, two seconds apart). `capture-log*.json`
records each request's URL, status and size, and `SHA256SUMS` covers every
file.

- **Totals.** For 引揚, `anywhere all` finds 407 reference cases. The plan's
  probe, `question any 引揚`, found 136; that probe was not repeated here.
  `question any "引揚 復員"` finds
  149; `question all "引揚者 寮"` finds 3, one of which is written
  引き揚げ者寮, so the index folds okurigana. With `lib-group=academic`
  every hit is a university library's. With 2020 creation dates: 25.
  `exact` on 引揚者 finds 94; one library (`lib-id` 2300158) finds 1.
  `sort=fit desc` sent explicitly returns the same 20 records as the
  default, two tied pairs in the other order.
- **Paging.** `results_num` is honoured as sent (5 and 20 were sent).
  `results_get_position` is echoed, and a mismatch would be reported as
  `PAGING_MISMATCH`. A position past the end (100,001) answers no records
  with the true `hit_num` (407): `START_BEYOND_TOTAL`.
- **Refusals.** Every answer is HTTP 200. A refused request says
  `results_cd` 1 and names the error: `0101` no condition, `0309` a field
  other than `anywhere` under `type=all`, `0502` an unknown field. This
  source reports them as `QUERY_REJECTED` with the code, never as zero.
- **Records.** A `sys-id` query answers one record, or `hit_num` 0 for an
  unknown number (`NOT_FOUND`). Registration numbers start with 1 for
  reference cases, 2 for research guides and 3 for special collections, which
  is how a bare number's type is told. Library profiles have no `sys-id`;
  `lib-id` alone is refused (`0101`), and `lib-id` with
  `reg-date_from=19000101` answers the one profile, which is how this
  source reads them.
- **Size.** One research guide (`2000000755`) runs to 211,287 characters and
  another (`2000030589`) to 63,144. The 17 research guides for 引揚 come to
  960 KB of XML. Hence the cuts in search hits and the windows in
  `crd_get_record`.
- **RSS** (`results_format=rss`) gives the title as 質問（提供館名） and the
  other fields run together in one description. It is captured for
  reference only; this source never asks for it.
- An `NDC` classification element carries its edition (`version` 7, 8, 9
  and 10 were seen in the captures). Each is kept as `{value, edition}` in
  `extra.ndc`; any other scheme goes to `extra.other_classification`.

## Field mapping

| Envelope field | CRD |
|---|---|
| `title.ja` | `question`, `theme`, `col-name` or `lib-name`, by type |
| `authors` | none: a case is a library's answer, named in `source.holding_org` |
| `source.holding_org` | `system/lib-name`, the contributing library (for a profile, the library itself) |
| `source.year` | the year of `crt-date` (reference, manual) |
| `ids.url_ja` | `url`, the public record page |
| `record_type` | `reference_case`, `research_guide`, `special_collection`, `library_profile` |
| `matched_in` | `metadata_any_field` for `anywhere`, else the field name |
| `extra` | `crd_type`, `sys_id`, `lib_id`, `reg_id`, `record_url`, `keywords`, `ndc`, `created`, `registered`, `last_updated`, `solved` (reference), `complete` (manual), `main_text_field`, `bibl_count`, `truncated_fields`, `text_window` (records), `other_classification`, and `fields`, the record's other elements not promoted above (`bibl` as `{description, isbn, note}`). Search hits leave out empty keys |

Receipts name records as `crd:<sys-id>`, and library profiles as
`crd:lib/<library code>`.

## Diagnostic registry

| Code | Level | Meaning |
|---|---|---|
| `OK` | info | Records returned, nothing to report |
| `ZERO_RESULTS` | info | `hit_num` 0: no participating library published such a record |
| `TEXT_TRUNCATED` | info | Texts in the hits, or a record's secondary fields, were cut; `extra.truncated_fields` names them |
| `TEXT_WINDOW` | info | The record's main text continues; the hint gives the next `text_offset` |
| `START_BEYOND_TOTAL` | warning | `start` is past the last record |
| `EMPTY_PAGE` | warning | CRD reports records but returned none; not a zero |
| `PAGING_MISMATCH` | warning | CRD's `results_get_position` is not the one asked for |
| `RECORDS_TRIMMED` | warning | The page was cut to fit one tool call; says where to continue |
| `RECORD_UNREADABLE` | warning | Records of an unexpected shape were left out and counted |
| `TOTAL_UNREPORTED` | warning | No `hit_num` |
| `OFFSET_BEYOND_TEXT` | warning | `text_offset` is past the end of the main text |
| `NOT_FOUND` | warning | No public record with that number |
| `BAD_IDENTIFIER` | error | Not a record URL, registration number or library code; no request made |
| `QUERY_REJECTED` | error | `results_cd` 1, with CRD's error code, field and message |
| `UPSTREAM_LAYOUT_CHANGED` | error | The answer is not XML or not a `result_set`; never a zero |
| `RATE_LIMITED` | error | CRD answered 429 |
| `READ_TIMEOUT`, `TRANSPORT_ERROR`, `HTTP_STATUS` | error | The query did not run or its answer could not be read; never a zero |

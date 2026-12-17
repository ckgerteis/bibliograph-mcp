# irdb — IRDB, Japan's institutional repositories

Search and record reads over IRDB (学術機関リポジトリデータベース), the
National Institute of Informatics' portal to what Japan's institutional
repositories hold: journal articles, departmental bulletin papers (紀要論文),
theses, research reports and datasets. No key, no configuration.

| Endpoint | What it is | Documented |
|---|---|---|
| `https://irdb.nii.ac.jp/opensearch/search` | OpenSearch, RSS 2.0 or Atom | yes: [OpenSearch manual](https://support.irdb.nii.ac.jp/ja/about/manual/opensearch), read 13 December 2026 |
| `https://irdb.nii.ac.jp/<repository>/<item>` | the record's public page (HTML) | no; layout probed 13 December 2026 |

Endpoint and field knowledge was first read from jp-lit-mcp 0.19.2
(`src/sources/irdb`, MIT; its notice is in NOTICE). The module is a rewrite
to bibliograph's contract.

## Tools

| Tool | Endpoint | Returns |
|---|---|---|
| `irdb_search` | OpenSearch, `format=atom` | Matching records: title, creators as IRDB lists them, journal, volume, number, pages, publication date, ISSN, the repository holding it, its subjects, the IRDB record URL and the repository's own page (`source_uri`) |
| `irdb_get_record` | the record page | One record: titles in each language, creators with readings (`ja-Kana`), resource type, version, dates, identifiers (DOI, URI, JaLC), journal with NCID or ISSN, rights, subjects, links to the repository's files; every row of the page's table is also kept, in page order, in `extra.fields` as `{label, groups, links}`, where each group is the label/value pairs of one list item |

`irdb_get_record` takes the URL an `irdb_search` hit gives in `ids.url_ja`
(`https://irdb.nii.ac.jp/06924/0007511552`) or the bare ID
(`06924/0007511552`: a five-digit repository code and a ten-digit item
number).

## Conditions (`irdb_search`)

| Parameter | IRDB | Notes |
|---|---|---|
| `query` | `q` | across titles, creators, contributors, subjects, publishers, journal names, notes, degree-granting bodies and identifiers |
| `title` | `title` | title only |
| `author` | `author` | creator name only, as the repository wrote it |
| `keyword` | `keyword` | subject (主題) only |
| `journal` | `journal` | journal or bulletin name only |
| `issn` | `issn` | PISSN, EISSN, ISSN or NCID |
| `publisher` | `publisher` | publisher only |
| `fulltext_only` | `fulltext=1` | only records with a full-text file |
| `size`, `start` | `count`, `start` | `size` 1–100, default 10; `start` is 0-based, at most 100,000 |

A search with no condition is refused before any request: IRDB answers one
with its whole database.

## Behaviour probed on 13 December 2026

From a Claude Code cloud session whose network allowed `irdb.nii.ac.jp`.
Points marked *(fixture)* rest on a response saved in `tests/irdb/fixtures`
with a `SHA256SUMS` file; points marked *(observed)* were seen in a live
response that was not kept.

- *(fixture)* `q=引揚` found 297 records, as the plan's probe from the author's laptop found the
  same day.
- *(fixture)* `format` defaults to RSS 2.0. `format=atom` works, against the plan's note
  that the probe saw RSS only (it had not asked for Atom), and is what
  jp-lit-mcp 0.19.2 asks for. Atom carries the journal fields RSS lacks
  (`prism:publicationName`, `prism:issn`, `prism:volume`, `prism:number`,
  pages, `prism:publicationDate`), the language and the record's update
  date, and keeps the English contributor that RSS drops. It does not carry
  RSS's `<category>`, the NII resource type, so `irdb_search` reports none
  and `irdb_get_record` reads it from the record page (`extra.resource_type`).
  This source asks for Atom.
- *(observed)* `format=json` is ignored: RSS comes back.
- *(fixture)* `count` takes 20, 50 or 100 (manual). `count=2` returned 20 records, as the
  plan found. This source asks for the smallest of the three that holds
  `size` and cuts the page to `size` itself.
- *(fixture, except start=0: observed)* `start` is any 1-based offset: `start=7` began at the seventh record of
  the first page. `start=0` is read as 1. A `start` past the end
  (`start=10001`) answers 200 with no entries and the true total; this is
  reported as `START_BEYOND_TOTAL`, not as a zero.
- *(observed)* A request with no condition answers 4,866,776 records, the whole database.
- *(observed)* Nothing is refused with an error status: unknown or malformed parameters
  are ignored. There is therefore no refused-parameter fixture.
- *(fixture for `06924/0000000001`; observed for an unknown repository code,
  `99999/0007511552`)* An unknown record answers 404.
- *(fixture)* IRDB lists the Japanese and English forms of a creator's name as separate
  `<author>` entries without saying which belong together.
  `irdb_search` reports them as listed, one author per name
  (`extra.authors_as_listed` keeps the raw list); the record page groups
  them, so `irdb_get_record` gives one author per creator, and keeps each
  creator's pairs (name, reading, any affiliation) in `extra.creators`.
- *(fixture)* A record page can carry two 日付 Issued dates (06924/0007511552:
  1959-03-30 and 2026-09-02, the deposit). `source.year` comes from the
  first; `extra.dates` keeps both.
- *(fixture)* Some cells hold several list items with a URL before each
  language label (権利情報). Values are grouped by list item, so a URL is
  never glued to the text of the item before it.
- *(observed)* The `lang=en` parameter changed nothing in the Atom record for 引揚.
- The support site (`support.irdb.nii.ac.jp`) was refused by the cloud
  session's network proxy; the manual was read through a fetch service.

## Field mapping

| Envelope field | Search (Atom) | Record page |
|---|---|---|
| `title.ja` / `title.en` | `<title>`, slotted by script: Latin script goes to `en`, anything else (including a romaji-free Korean or Chinese title) to `ja` | タイトル, by its `ja` / `en` / `ko` label; a title in another language only is slotted by script |
| `authors[]` | each `<author><name>`, slotted by script | 作成者, one entry per creator |
| `source.journal_ja` / `journal_en` | `prism:publicationName` by its `lang` | 収録誌情報 `ja` / `en` |
| `source.volume`, `issue`, `pages`, `year` | `prism:volume`, `prism:number`, start–end page, year of `prism:publicationDate` | 巻, 号, 開始ページ–終了ページ, year of the first 日付 Issued |
| `source.holding_org` | `<irname>` | — |
| `ids.doi` | — | the first DOI found in a value labelled DOI, JaLC, Crossref or DataCite, or in a doi.org link; handles and other URIs are not read as DOIs |
| `ids.issn` | `prism:issn` | 収録誌情報 ISSN |
| `ids.url_ja` | `<link href>` (the IRDB record) | the IRDB record |
| `ids.fulltext_url` | — | the first file link under ファイル |
| `record_type` | `repository_item` | `repository_item` (the resource type is in `extra.resource_type`) |

Receipts name records by DOI where the record page gives one, otherwise as
`irdb:<repository>/<item>`.

## Diagnostic registry

| Code | Level | Meaning |
|---|---|---|
| `OK` | info | Records returned, nothing to report |
| `ZERO_RESULTS` | info | IRDB found nothing for these conditions |
| `START_BEYOND_TOTAL` | warning | `start` is past the last record; the total is IRDB's |
| `PAGING_MISMATCH` | warning | IRDB's `startIndex` differs from the `start` asked for |
| `EMPTY_PAGE` | warning | IRDB reports records but returned none from a `start` below its total; not a zero |
| `RECORDS_TRIMMED` | warning | The page was cut to fit one tool call (with room left for the receipt); says where to continue |
| `RECORD_UNREADABLE` | warning | Entries of an unexpected shape were left out and counted |
| `TOTAL_UNREPORTED` | warning | No usable `opensearch:totalResults` came back |
| `NOT_FOUND` | warning | IRDB answered 404 for the record |
| `BAD_IDENTIFIER` | error | Not an IRDB record URL or ID; no request made |
| `UPSTREAM_LAYOUT_CHANGED` | error | The feed was not Atom with a total, or the record page had no item table: IRDB may have changed its output; never a zero |
| `RATE_LIMITED` | error | IRDB answered 429; the query was not run |
| `READ_TIMEOUT`, `TRANSPORT_ERROR`, `HTTP_STATUS` | error | The query did not run or its answer could not be read; never a zero |

## Access

The manual states no rate limit. This source sends serial requests at least
two seconds apart, one page per call, and never pages by itself; there is no
harvest tool. Metadata comes from each repository through NII; the full
text belongs to, and is licensed by, the repository that holds it.

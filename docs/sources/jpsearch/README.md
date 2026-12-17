# jpsearch — Japan Search

Item search across ジャパンサーチ (Japan Search), the National Diet Library's
cross-sector portal over some 327 partner databases, through its documented
簡易Web API (https://jpsearch.go.jp/static/developer/webapi/ja.html, read
9 December 2026). No key, no configuration.

## Tools

| Tool | Endpoint | Returns |
|---|---|---|
| `jpsearch_search` | `/api/item/search/jps-cross` | Items, total hit count, facets (rights, contents, type, db, cm, tempo) |
| `jpsearch_get_item` | `/api/item/<id>` | One item with the partner's own record under `extra.source_record` |
| `jpsearch_database` | `/api/database/<id>` | A partner's name, record count, site, and its declared rights statements for content, thumbnails and metadata |
| `jpsearch_presets` | none | The three named database sets |

## Field mapping (search and item)

| Envelope field | Japan Search field |
|---|---|
| `title.ja` / `title.en` | `common.title` (slot by script), `common.titleEn` |
| `title.romanized` | the Latin part of `common.titleYomi`, only where the holder supplied one; nothing is transliterated here |
| `authors[]` | `common.contributor`, one entry per string, unsplit |
| `ids.url_ja` | `common.linkUrl` (the holder's page), else the Japan Search item page |
| `ids.fulltext_url` | `common.iiifUrl` (the IIIF manifest) |
| `source.holding_org` | the database name where this source knows it (the 46 preset databases), else the database id |
| `record_type` | first `rdfindex.type`, else first `common.category` |
| `extra.rights` | `common.contentsRightsType`, with Japan Search's Japanese label (guide table 3.2.2.1) and an English gloss |
| `extra.source_descriptions`, `extra.extent`, `extra.edition` | from the partner's record (`<db>-rdf:RDF`) |
| `extra.ndlsearch_url` | the NDL Search record the partner's metadata came through, where there is one |

## Filters and their behaviour

`query` terms separated by a space are ANDed. `databases` and `preset` are
ORed together. `iiif_only` sends `f-contents=iiif`. `rights`, `item_type` and
`era` take one code each, because Japan Search ANDs repeated values of those
filters (輿地 with `f-rights=pdm&f-rights=ccby` returned 0 on 9 December
2026, against 598 and 111 separately). Repeated `f-db` values are ORed
(ryukoku 8 + ukansai 9 = 17).

Rights facet counts overlap: `com`, `noncom` and `edu` are groupings. On
9 December nine PDM items were also counted under each.

## Diagnostic registry

| Code | Level | Meaning |
|---|---|---|
| `OK` | info | Records returned, nothing to report |
| `ZERO_RESULTS` | info | No items for this query and filter set; with databases given, the hint says an unknown id also gives zero |
| `DATABASE_NO_HITS` | info | Named requested databases returned nothing for this query (or the id is wrong) |
| `WINDOW_LIMITED` | info | More than 2,000 items match; offset paging stops there |
| `RIGHTS_ARE_PARTNER_CODES` | info | Rights are partner codes; check the holder's terms |
| `RECORDS_TRIMMED` | warning | The page was cut to fit one tool call; says where to continue |
| `RECORD_UNREADABLE` | warning | Records of an unexpected shape were left out and counted |
| `TOTAL_UNREPORTED` | warning | No usable hit count came back |
| `NOT_FOUND` | warning | Item 404, or database 403 (Japan Search's answer for an unknown id) |
| `API_NOT_PERMITTED` | warning | Item 403, or a database whose apiType is not `ok` |
| `BAD_IDENTIFIER` | error | Not an item id or item URL; no request made |
| `RATE_LIMITED` | warning / error | 429 once (backed off and retried) or twice (not run) |
| `READ_TIMEOUT`, `TRANSPORT_ERROR`, `HTTP_STATUS`, `API_ERROR` | error | The query did not run or its answer could not be read; never a zero |

## Access

Serial requests, at least two seconds apart; at most 50 items a call; no
auto-pagination; no harvest tool. The guide (1.4) asks for suitable
intervals and gives no number. Japan Search's site policy: metadata without
stated conditions is CC0, and each content item's own conditions take
precedence over a database's.

## Not covered

Kyoto University RMDA, the Waseda Kotenseki Sōgō Database, Tenri, Tōyō
Bunko, the Imperial Household Agency Shoryōbu and JACAR were not found among
Japan Search's 327 databases on 9 December 2026. Use `iiif_probe` on their
manifests. Japan Search's image-similarity, gallery and SPARQL interfaces
are not wrapped.

## Reachability

jpsearch.go.jp answered from the author's Windows machine and desktop browser on
9 December 2026; the cloud sandbox's proxy refused it. Tests run offline on
fixtures captured from the jpsearch.go.jp origin that day and checked by
SHA-256 after transfer.

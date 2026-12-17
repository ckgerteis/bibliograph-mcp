# kokkai — Diet minutes

Speech and sitting search over the National Diet Library's two minutes
databases. No key, no configuration.

| corpus | Database | Covers | API |
|---|---|---|---|
| `kokkai` (default) | 国会会議録検索システム | the National Diet, from its first session (May 1947) | `https://kokkai.ndl.go.jp/api/` |
| `teikoku` | 帝国議会会議録検索システム | the Imperial Diet, sessions 1–92 (1890–1947) | `https://teikokugikai-i.ndl.go.jp/api/emp/` |

The two are separate databases: pick the corpus by date. The postwar API is
documented at https://kokkai.ndl.go.jp/api.html (read 12 December 2026). The
Imperial Diet system's API page answered 403 to every client tried that day.
Its `speech` and `meeting` endpoints are those jp-lit-mcp 0.19.2 uses; its
`meeting_list` endpoint and the behaviour below were probed live.

## Tools

| Tool | Endpoint | Returns |
|---|---|---|
| `kokkai_search_speeches` | `speech` | Matching speeches: speaker with reading, group and title, the sitting, start page, an excerpt (`speech_chars`, default 400), links to the text and page image |
| `kokkai_search_meetings` | `meeting_list` | Matching sittings: house, meeting, session, issue, date, number of speeches, speakers ranked by how often they spoke |
| `kokkai_get_meeting` | `meeting` | One sitting: the sitting first, then a window of its speeches in order (`first_speech`, `max_speeches`, `speech_chars` up to 12,000, `speech_offset`) |

`kokkai_get_meeting` takes a minutes ID (`103704410X00719601223`), a speech
ID (`103704410X00719601223_035`, which starts the window at speech 35), or a
minutes URL from either system. A URL's host sets the corpus; otherwise the
ID does (postwar IDs begin 1, Imperial Diet IDs begin 0). A page-image URL
(`…/img/<ID>/<page>`) is read as its sitting, since its number is a page. An
explicit `first_speech` overrides a speech number and says so.

A long speech is read in parts: pass its speech ID with `max_speeches=1`
and step `speech_offset` by `speech_chars`. If the sitting and one speech
still exceed one tool call, the speech is shortened rather than dropped and
`SPEECH_SPLIT` gives the exact next call. `MORE_SPEECHES` always names the
speech after the last one returned, after any trimming.

## Conditions (both searches)

| Parameter | NDL | Notes |
|---|---|---|
| `query` | `any` | words in the speech, space-separated words ANDed, partial match |
| `speaker` | `speaker` | partial; hiragana works for members; space-separated names ORed |
| `house` | `nameOfHouse` | kokkai: 衆議院, 参議院, 両院, 両院協議会; teikoku: 貴族院, 衆議院 |
| `meeting` | `nameOfMeeting` | partial; space-separated names ORed |
| `date_from`, `date_to` | `from`, `until` | YYYY, YYYY-MM or YYYY-MM-DD, Western calendar |
| `session_from`, `session_to` | `sessionFrom`, `sessionTo` | one alone means that session only |
| `issue_from`, `issue_to` | `issueFrom`, `issueTo` | contents, index and appendix volumes are issue 0 |
| `speaker_group`, `speaker_position` | `speakerGroup`, `speakerPosition` | partial; NDL holds formal group names only |
| `speaker_role` | `speakerRole` | kokkai only: 証人, 参考人, 公述人 |
| `search_range` | `searchRange` | 冒頭, 本文 or 冒頭・本文; sent only with a query |
| `closing` | `closing` | kokkai only: sittings in recess |
| `contents_and_index`, `supplement_and_appendix` | `contentsAndIndex`, `supplementAndAppendix` | limit to those volumes |
| `issue_id` | `issueID` | one sitting; with `query`, finds which of its speeches match |
| `size`, `start` | `maximumRecords`, `startRecord` | at most 100; `start` is 0-based |

Conditions are checked before any request: a search with no condition
(blank strings do not count), a house the corpus does not have, a
kokkai-only parameter on teikoku, a size over 100, an inverted date range,
or conditions over NDL's 2,000-byte limit is refused with the reason. The
limit is on the URL-encoded query string, where a kanji counts 9 bytes, so
roughly 200 kanji is the most a query can hold. NDL itself refuses an
inverted session range (19031) and an impossible date (19018, 19019); those
come back as `QUERY_REJECTED`, never as a zero.

## Field mapping

| Envelope field | NDL field |
|---|---|
| `title.ja` | speaker — house + meeting 第N回国会/帝国議会 issue（date） |
| `authors[]` | `speaker` (absent for the front matter, 会議録情報) |
| `source.journal_ja`, `source.issue`, `source.pages`, `source.year` | house + meeting, `issue`, `startPage`, year of `date` |
| `ids.url_ja` | `speechURL` (search, speech), `meetingURL` (sitting) |
| `ids.fulltext_url` | `pdfURL`, the page image |
| `record_type` | `parliamentary_speech` or `parliamentary_sitting` |
| `extra` | `speech_id`, `issue_id`, `session`, `house`, `meeting`, `issue`, `date`, `closing`, `image_kind`, `speech_order`, `speaker`, `speaker_yomi`, `speaker_group`, `speaker_position`, `speaker_role`, teikoku's `speaker_election` and `office_term`, `speech`, `speech_length`, `speech_truncated`, `start_page`, `speech_url`, `meeting_url`, `pdf_url`; sittings add `speech_count`, `speaker_count`, `speakers` |

Receipts name speeches as `kokkai:<speech ID>` or `teikoku:<speech ID>`, and
sittings by their minutes ID with the same prefix.

`kokkai_get_meeting`'s `result.total` is the sitting plus all its speeches,
so `returned` never exceeds it. Its `result.start` is the speech number
(発言番号) the window starts from, not an offset into the items: speech
numbers start at 0 with the front matter, so the two coincide unless the
minutes skip a number.

## Behaviour probed on 12 December 2026

- The sitting list (`meeting_list`) lists every speech in each sitting, not
  only the matching ones, although NDL's specification says otherwise
  (minutes ID 103704410X00719601223 with `any=組合`: 111 listed, 4 found by
  the speech API). `kokkai_search_meetings` therefore gives counts and
  speakers, says so in `SITTING_LISTS_ALL_SPEECHES`, and points to
  `kokkai_search_speeches` with `issue_id`, which the speech API accepts.
- The `meeting` endpoint ignores `speechNumber`: the whole sitting comes
  back, and speech windows are cut here from that one request.
- An unknown minutes ID answers 200 with zero records, reported as
  `NOT_FOUND`.
- The Imperial Diet API ignores `closing`, refuses `speakerRole`, and adds
  `speakerElection` and `officeTerm`. Its contents volumes (imageKind 目次)
  carry no date and can be tens of thousands of characters long.
- A `maximumRecords` over the limit answers 400 with NDL code 19005.
- Conditions over 2,000 bytes URL-encoded answer 400 with 19020 (組 ×215
  accepted, ×228 refused), and that refusal comes back as XML even with
  `recordPacking=json`; its code is read from the XML.

## Diagnostic registry

| Code | Level | Meaning |
|---|---|---|
| `OK` | info | Records returned, nothing to report |
| `ZERO_RESULTS` | info | No speeches or sittings for these conditions in this corpus |
| `SPEECH_EXCERPTED` | info | Speech text was cut at `speech_chars`; `speech_length` has the full length |
| `SITTING_LISTS_ALL_SPEECHES` | info | A sitting's counts describe all its speeches, not the matches |
| `CONTENTS_VOLUMES` | info | Contents or index volumes are among the results |
| `MORE_SPEECHES` | info | The sitting continues past this window; the hint gives `first_speech` |
| `CORPUS_FROM_URL` | info | The URL's host overrode the `corpus` given |
| `FIRST_SPEECH_OVERRIDES` | info | `first_speech` was given and differs from the speech named in the ID or URL |
| `SPEECH_SPLIT` | warning | One speech was shortened to fit one tool call; the hint gives the call that reads on |
| `RECORDS_TRIMMED` | warning | The page was cut to fit one tool call; says where to continue |
| `RECORD_UNREADABLE` | warning | Records of an unexpected shape were left out and counted |
| `TOTAL_UNREPORTED` | warning | No usable `numberOfRecords` came back |
| `NOT_FOUND` | warning | No sitting with that minutes ID in this corpus |
| `NO_SUCH_SPEECH` | warning | The sitting has no speech at or after `first_speech` |
| `BAD_IDENTIFIER` | error | Not a minutes ID, speech ID or minutes URL; no request made |
| `QUERY_REJECTED` | error | NDL refused the conditions (400), with its code and message |
| `RATE_LIMITED` | warning / error | NDL answered busy (19001) or 429 once (backed off 20 s and retried) or twice (not run) |
| `READ_TIMEOUT`, `TRANSPORT_ERROR`, `HTTP_STATUS`, `API_ERROR` | error | The query did not run or its answer could not be read; never a zero |

## Access and copyright

NDL's specification (section 4) asks automated clients not to send parallel
requests and to wait some seconds after each answer, and says NDL may block
a source that loads the system. This source sends serial requests at least
three seconds apart across both databases, one page per call, and never
pages by itself; there is no harvest tool.

The database and NDL staff's speeches are NDL's copyright. Every other
speech is its speaker's: quotation, political speeches, reporting,
computational analysis and expired terms fall within the Copyright Act's
exceptions, other reuse needs the speaker's permission. Search runs over
NDL's machine-readable text; check the page image before quoting.

## Credit

Endpoint and field knowledge for both databases was first read from
jp-lit-mcp 0.19.2 (https://github.com/itarunnn/jp-lit-mcp, MIT). This module
is a rewrite to bibliograph's contract; jp-lit's licence notice is in NOTICE.

## Reachability and tests

Both APIs answered from the author's Windows machine on 12 December 2026. Tests run
offline on eleven fixtures captured from both systems that day, checked
against `tests/kokkai/fixtures/SHA256SUMS`.

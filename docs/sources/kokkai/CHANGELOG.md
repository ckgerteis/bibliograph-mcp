# kokkai changelog

## 0.1.0 — 2026-12-12

First version, written as a bibliograph source and released in shoshi 1.9.0 (public in bibliograph 2.1.0):
`kokkai_search_speeches`, `kokkai_search_meetings`, `kokkai_get_meeting`,
over the National Diet (1947 onward) and Imperial Diet (1890–1947) minutes.
Revised the same day after an independent cross-check: the 2,000-byte
limit is measured URL-encoded, XML refusals keep their NDL code, page-image
URLs are no longer read as speech numbers, the continuation hint follows
trimming, long speeches are read in parts with `speech_offset`, and the
corpus follows the minutes ID. See bibliograph's CHANGELOG for the detail.

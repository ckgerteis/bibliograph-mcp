# iiif — IIIF probe

`iiif_probe` reads a IIIF Presentation manifest (2.x or 3.0), or an Image API
info.json or image-service base URL (2.x or 3.0), and reports what the holder
actually serves. It reads JSON only: one manifest and at most ten info.json
documents a call, serially, a second apart. It downloads no image, tile or
thumbnail. No key, no configuration.

## What it reports

For the manifest (first item, `record_type: iiif_manifest`): label, summary
or description, `license` (2.x) or `rights` (3.0), `attribution` (2.x) or
`requiredStatement` (3.0), provider, homepage or related links, reading
direction, metadata pairs (up to 40), the canvas count and how many canvases
carry an image service.

For each probed canvas (`record_type: iiif_image`): the canvas, its image
service, and `delivery`:

- `single_request_max`: the largest image one request returns, after
  `maxWidth`, `maxHeight` and `maxArea` (2.x reads these from the profile
  description, 3.0 from the top level; a missing `maxHeight` defaults to
  `maxWidth`);
- `single_request_capped`: whether that is smaller than the master;
- `full_resolution_by_tiles` and `tiles_at_full_resolution`: whether a tile
  size at scale factor 1 fits within the caps, and how many such tiles cover
  the master.

## Diagnostic registry

| Code | Level | Meaning |
|---|---|---|
| `SINGLE_REQUEST_CAPPED` | info | One request returns less than the master; says whether tiles reach full resolution |
| `CANVAS_SIZE_DIFFERS` | info | Canvas and image service declare different sizes; the service's is the pixel size |
| `IMAGES_NOT_PROBED` | info | Canvases beyond `max_images` were not read; says where to continue |
| `NO_IMAGE_SERVICE` | info | A canvas has a static image only |
| `RIGHTS_AS_STATED` | info | License, rights or attribution reported as the holder states them |
| `RIGHTS_NOT_STATED` | warning | The manifest states none |
| `COLLECTION_NOT_PROBED` | warning | The URL is a Collection; probe one of its manifests |
| `NOT_IIIF` | error | Not JSON, or JSON that is neither a manifest nor an image service |
| `TOO_LARGE` | error | Body over 8 MB, not read |
| `HTTP_STATUS`, `READ_TIMEOUT`, `TRANSPORT_ERROR` | error | Not read; not evidence the image is absent |

## Rights

The probe quotes what the manifest states and points to it. It never
characterises an image as cleared or free to use: that is the holder's
statement to read.

## Example (9 December 2026)

Ryukoku's 混一疆理歴代国都之図 (`https://da.library.ryukoku.ac.jp/iiif/130090/1/manifest.json`):
an 18,724 × 17,449 master; one request returns at most 256 × 238; the full
resolution is served as 5,106 tiles of 256 pixels. Its 皇明輿地之図 (130060):
a 3,459 × 7,369 master; one request returns at most 704 × 1,500; 406 tiles
at full resolution.

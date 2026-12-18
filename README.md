# Fisch Event Hub

A single-process Windows/LAN service that captures a selected chat region, reconstructs Fisch announcements, and publishes observed catches. It contains no competition, scoring, leaderboard, prize, database, or OBS presentation logic. Clients interpret events independently.

## Run or update

Double-click **Update-And-Run.bat**. The existing updater pulls with `git pull --ff-only`, prepares Python 3.10 x64 and locked dependencies, and opens the local capture window. Close the app before updating. Use `Update-And-Run.bat -SkipUpdate` offline after setup. Git/network access is needed for initial setup and updates, not normal capture or LAN clients.

Source installs require Tesseract with English language data. Existing Tesseract discovery and packaged runtime support are preserved; set an executable path in the desktop window if automatic discovery fails. Packaged installations bundle Tesseract and RapidOCR models.

1. Select a monitor and click **Select Chat Region**. Drag around complete chat announcements. Existing physical-pixel/DPI-aware region selection is reused.
2. Choose Tesseract, RapidOCR, or Hybrid; set capture interval and preprocessing. Save settings while stopped.
3. Click **Test OCR** to inspect text without publishing events, then **Start Monitoring**.
4. Open `http://LAPTOP-IP:8765/client` on the other PC. The standalone [reference-client.html](reference-client.html) also accepts a server URL.

The first readable viewport publishes visible complete catches. Stop/start retains tracking for the same region to avoid replaying visible announcements. A new server process starts a new UUID session with event ID 1 and empty history.

Headless launch with a saved region:

```powershell
.venv\Scripts\python.exe spacegoat_fisch_server.py --headless --start --host 0.0.0.0 --port 8765
```

Or specify physical capture pixels with `--region LEFT TOP WIDTH HEIGHT`. Without `--start`, HTTP runs while capture remains stopped. Default binding is `0.0.0.0:8765`; clients must use the laptop's actual LAN address, not `0.0.0.0`. Run exactly **one process/worker**. The GUI is local; ordinary HTTP clients have read-only access.

## Architecture

- `fisch_service.py`: local JSON configuration, independent capture/OCR worker threads, a one-frame latest-view queue, meaningful image change detection, transient failure recovery, bounded diagnostics.
- `fisch_ocr.py`: common row/result interface, reused Tesseract executable discovery, TSV confidence/boxes, preprocessing, RapidOCR physical row grouping, and selective Hybrid fallback. Hybrid runs a secondary engine on questionable primary output, not every frame; disagreement remains visible in inspection notes.
- `fisch_catalog.py` / `fisch_catalog.json`: validated, immutable vocabulary cached at startup (1,651 species, 404 mutations, 7 attributes, 18 rarities).
- `fisch_events.py`: longest species suffix resolution, whole-token modifier classification, ordered viewport tracking, immutable history, and subscriber fan-out.
- `fisch_resolution.py`: deterministic-first resolver and optional configured model fallback; off by default.
- `spacegoat_fisch_server.py`: FastAPI GET endpoints and native async SSE. Commits precede publication. A shared lock atomically captures replay and registers a live subscriber. Every client has its own bounded queue and bounded thread-to-loop bridge; slow clients receive a reset and reconnect through history.
- `fisch_desktop.py`: local capture settings, reused screen selector, OCR preview and diagnostic log.
- `reference-client.html`: dependency-free demonstration client; loads retained history, joins live delivery from that cursor, deduplicates IDs within a session, reconnects, and detects gaps/session changes. It renders JSON using text nodes and keeps at most 500 records in the DOM.

## Read-only API

Interactive API schema: `/docs`; machine-readable schema: `/openapi.json`.

| GET endpoint | Response |
| --- | --- |
| `/api/health` | Process health, session, retained event range |
| `/api/status` | Capture/OCR state, counters, last catch, bounded rejection diagnostics, session/range |
| `/api/catches` | All retained events in ascending event ID order, session/range |
| `/api/catches?after_id=1042&session_id=UUID` | Retained events after that cursor |
| `/api/catches/latest` | Latest event or `null`, session/range |
| `/api/events` | SSE session metadata, replay, then live catches and 10-second heartbeats |
| `/api/debug` | Bounded OCR rows/boxes/confidence and cropped JPEGs, only when local debug is enabled |
| `/client` | Reference client; `/` and `/admin` are aliases |

History/status include `session_id`, `oldest_event_id`, `latest_event_id`, and `retained_events`. Event range values are `null` before the first catch. Weight is numeric; confidence is actual normalized engine output or `null`.

```json
{
  "schema_version": 1,
  "session_id": "server-session-uuid",
  "event_id": 1,
  "event_type": "fish_caught",
  "observed_at": "2026-12-17T21:00:00.000Z",
  "username": "gambit",
  "species": "Santa Walrus",
  "rarity": "Limited",
  "weight_kg": 4.0,
  "modifiers": ["Nuclear"],
  "perfect_catch": true,
  "raw_text": "[System] gambit has perfectly caught a Limited 4.0kg Nuclear Santa Walrus!",
  "ocr_engine": "tesseract",
  "ocr_confidence": 0.97,
  "inspection_reasons": [],
  "ocr_box": [0, 0, 500, 20]
}
```

Additional fields `mutations`, `attributes`, `unrecognized_text`, `resolution_method`, `inspection_reasons` and `ocr_box` extend schema version 1. `modifiers` remains the ordered combined mutation/attribute list for existing clients. The observation timestamp is captured with the screenshot, before OCR. Raw text retains original line breaks. Unknown species or rarity is `null`; known modifiers are classified into mutation and attribute arrays, and unresolved words are retained in `unrecognized_text`, original `raw_text`, and inspection notes. Explicit absence of `perfectly` produces `false`; no perfect status is inferred from game state. A malformed announcement envelope, missing username or invalid numeric weight stays in bounded rejection diagnostics; an unfamiliar species, rarity or modifier does not discard a parseable catch. Complete parseable low-confidence records are retained with inspection notes; consumers decide whether to use them.

Replay procedure:

1. GET `/api/catches`; save the session and latest ID (use 0 for empty history).
2. Open `/api/events?after_id=ID&session_id=UUID`. This covers events arriving between history retrieval and subscription.
3. SSE `fish_caught` has a numeric `id` and the complete contract in `data`. EventSource sends `Last-Event-ID` when reconnecting; the header overrides the initial `after_id` query parameter. Keep the session in the URL.
4. A `session` event describes the current session/range. A `reset` event reports `session_changed`, `session_id_required`, `history_unavailable`, `invalid_cursor`, or `slow_subscriber`, then closes that stream. Close the old EventSource and reload history or retry the last cursor as appropriate. The reference client implements this.

Incremental REST requests require `session_id` so a cursor from another server session cannot silently skip catches. REST cursor/session/history errors are HTTP 409 with `error` and available range. Malformed typed query parameters return 422; malformed Last-Event-ID returns 400. SSE replay errors are named `reset` events. A cursor immediately before the oldest retained event is valid. History loss is never silently treated as complete replay.

## Configuration and network

Settings: `%LOCALAPPDATA%\SpaceGoatFisch\event-hub.json`, or the directory supplied with `--data-dir`. Capture-only settings migrate from an existing `config.json`; old history is not loaded. Nothing creates a SQL database. Event retention defaults to **50,000** and is reset on process restart. Close the app before editing configuration directly.

Useful settings (restart after changing network, retention, queues, or dictionaries):

```json
{
  "host": "0.0.0.0",
  "port": 8765,
  "cors_origins": ["http://192.168.1.60:8080"],
  "capture_interval": 2.0,
  "ocr_engine": "hybrid",
  "hybrid_primary": "tesseract",
  "preprocessing": "Color",
  "scale": 2,
  "psm": 6,
  "min_confidence": 0.85,
  "max_events": 50000,
  "subscriber_capacity": 256,
  "debug": false,
  "debug_history": 20
}
```

Existing migrated preprocessing choices are preserved. The supplied `fisch_catalog.json` is loaded once at startup and shared across parses. Optional legacy lists `species`, `rarities`, and `modifiers` now extend the catalog instead of replacing it. `catalog_path` can select another catalog with the same schema; restart to reload it. An unreadable/invalid catalog reports an error rather than silently reverting to a tiny vocabulary. Species matching uses the longest whole-token suffix, then resolves the remaining prefix into catalog mutations and attributes. Unknown words are preserved and equally valid modifier segmentations are flagged. Species rarity metadata is only a hint and never overrides the observed announcement rarity. Catalog notes/source descriptions are data, not executable instructions. Supported preprocessing: Color, Contrast (maximum RGB channel), Grayscale, Threshold, Red, Green and Blue. Upscaling and Tesseract page segmentation are configurable; RapidOCR retains its detector-based segmentation.

On Windows, mark the LAN as **Private**. Allow the packaged executable (or the Python interpreter used by the launcher) through Windows Defender Firewall for **Private networks only**, with inbound TCP on the configured port. Both machines must be able to reach each other; guest Wi-Fi/client isolation can prevent this. No router port forwarding or public exposure is needed. This service has no authentication: use a trusted LAN and a restricted private-network firewall rule.

CORS origins are exact browser origins (`scheme://host:port`). Same-origin `/client` needs no CORS entry. For a separately hosted client add its origin. For a standalone `file://` reference client, browsers typically send origin `null`; add `"null"` only if that workflow is needed. Ordinary remote clients cannot change capture settings or access desktop controls through this API.

## Optional LLM fallback

The LLM fallback is **off by default**, as requested. Exact catalog resolution is always attempted first; fully resolved catches never invoke a model, even when OCR confidence is low. Only unresolved vocabulary or ambiguous modifier interpretations qualify. Hybrid OCR retries are separate and do not invoke the model.

To configure a provider later, set these fields in `event-hub.json` and restart:

```json
{
  "llm_enabled": true,
  "llm_endpoint": "http://127.0.0.1:1234/v1/chat/completions",
  "llm_model": "YOUR_CONFIGURED_MODEL",
  "llm_api_key_env": "FISCH_LLM_API_KEY",
  "llm_timeout_seconds": 3.0
}
```

The adapter accepts an OpenAI-compatible [Chat Completions JSON interface](https://developers.openai.com/api/reference/resources/chat), including JSON-object response mode. Set the exact endpoint/model supported by your provider. If authentication is required, put the key in the named environment variable, not configuration or Git. The example is a local endpoint placeholder; no model is bundled or selected automatically. There are no model calls or network requirements while disabled.

Only the observed description/rarity, unresolved words, and vocabulary are sent to the configured endpoint. Returned names must exist in the catalog. Suggestions cannot change a resolved species/rarity, username, weight, perfect-catch status or original raw text; they must retain known modifiers and pass conservative character-level evidence checks without adding/deleting words. Unsupported suggestions, timeouts, malformed JSON and provider errors leave the deterministic catch intact with inspection notes. Accepted assistance is labeled `resolution_method: "llm_assisted"` and remains flagged for review. The callback can disambiguate valid modifier segmentation or repair minor spelling errors; it is intentionally not an unrestricted catch rewriter.

Requests run in the background OCR worker, never the HTTP/capture acquisition thread, with a configurable socket timeout, a bounded response, no redirects and no automatic retries. A slow enabled provider can still delay OCR and increase `frames_dropped`. Status exposes catalog counts/date plus LLM call, resolution, failure and disabled/oversized skip counters. No real provider has been contacted in validation; adapter requests and responses are tested locally with mocks.

For example, `Cookie Ginger Snapper` resolves entirely offline to species `Ginger Snapper`, mutations `["Cookie"]`, attributes `[]`, and `unrecognized_text: []`. `Giant Void Wood` retains attribute `Giant`, null species and unresolved `Void Wood` until the vocabulary is extended or a supported resolution becomes available.

## Diagnostics and limitations

Status reports frames captured, skipped frames, dropped frames, OCR executions/latency/failures, reconstructed messages, parsed catches, rejected/ambiguous messages, suppressed duplicate observations, subscribers, retention and last catch. Optional debug keeps at most `debug_history` captures in RAM; image dimensions are capped at 1280×720. Debug is off by default and encodes only processed frames in the OCR worker, outside HTTP/capture acquisition. Logs rotate at 2 MB with three backups.

Tracking combines normalized/fuzzy text (without fuzzing numeric values or usernames), relative ordering, bounding-box vertical movement, scrolling overlap, and bounded recent viewport history. It does not permanently deduplicate catch fields. Distinct identical messages appended or revealed by ordered scrolling are separate events. Entirely identical viewports cannot show that another identical catch arrived. Rapid scrolling between captures, obstruction, changed wrapping, OCR mistakes, or messages clipped across several frames can lose or misidentify observations. These are reported as tracking/rejection diagnostics; no claim of perfect delivery from unseen game frames is made. Slower OCR can replace queued frames with newer views; `frames_dropped` exposes this.

The stored fixture contains six catch messages and a catch-streak notification. With the supplied catalog, Tesseract Color matched **5/6**, RapidOCR Color **2/6** exactly on this machine. All six Tesseract catches are retained: the remaining description, `Void Wood`, is absent from the catalog and is correctly left unresolved. The fixture now classifies Subspace as a mutation on Pufferfish, correcting the earlier starter-list label. See [OCR-Results.md](OCR-Results.md) for all preprocessing results, misses, incorrect records and latency. One screenshot is a regression sample, not a general accuracy guarantee. No fresh screenshot was attached to the refactor request; the existing repository validation crop was preserved.

## Test and package

```powershell
Update-And-Run.bat -SkipUpdate -SelfTest
Update-And-Run.bat -SkipUpdate -SmokeTest
.venv\Scripts\python.exe evaluate_ocr.py --output .verification\ocr-results.json
powershell -NoProfile -ExecutionPolicy Bypass -File .\spacegoat-build.ps1
```

Tests cover parser variations, physical row reconstruction, partial messages, duplicate frames, identical catch insertions, immutable retention, concurrent producers, per-client fan-out, replay/session changes, slow clients, transient OCR failures, HTTP/CORS, real network SSE disconnect/reconnect, and the preserved screenshot through both engines. Smoke checks additionally launch real OCR engines, a loopback HTTP server and the desktop window. Build validation bundles models/Tesseract, runs packaged tests, and checks launch with Python removed from PATH.

The build produces `dist\SpaceGoatFisch` and a Windows x64 ZIP. Run `Install-SpaceGoat.cmd` from the extracted full folder. Legacy executable filenames and updater entry points are retained for installation compatibility. Old tournament/overlay utilities and stale generated data are moved into the ignored `.trash` directory during this refactor; active environments, current source/tests and deployment tools remain.

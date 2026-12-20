# Changelog

All notable changes to TorrAi are documented here.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/)
and the project uses [Conventional Commits](https://www.conventionalcommits.org/).
Behavior, API and architecture details live in the bilingual documentation:
[README](README.md), [docs/README.ru.md](docs/README.ru.md),
[docs/README.en.md](docs/README.en.md),
[docs/ARCHITECTURE.ru.md](docs/ARCHITECTURE.ru.md),
[docs/ARCHITECTURE.en.md](docs/ARCHITECTURE.en.md).

## [Unreleased]

### Fixed

- Public catalog dialog no longer crashes when starting a new search after a
  previous search worker finished and Qt already deleted its C++ thread object
  (`RuntimeError: Internal C++ object (_CatalogSearchWorker) already deleted`).
  `PublicCatalogDialog.start_search()` now ignores stale deleted worker
  references, and the URL import dialog uses the same guard.

### Added

- Automatic public IP detection for public DHT when the external node address
  is left empty (HTTPS ipify/checkip/ifconfig.me with validation and fallback
  to the local LAN IP). Settings now include a "Detect" button for the
  external address field; manual address/hostname still takes priority.

- Best-effort UPnP IGD automatic port mapping for public DHT/layer node on
  startup (TCP `layer_node_port` + UDP `layer_node_dht_port`), with clear
  success/failure log messages. This helps on routers with UPnP enabled; manual
  port forwarding is still required when UPnP/CGNAT is unavailable.

- Portable/exe PyInstaller build now collects native `libtorrent` files
  (`collect_all`) so public DHT support can be bundled into the packaged app.

- Bundle creation dialog simplified: only model, agent folder, name and
  description are shown by default; advanced fields (URL/SHA, release id,
  versions, license, quantization, piece/layer sizing) are hidden behind an
  "Advanced options" toggle. Selecting a model file auto-fills the bundle name.

## [0.5.0] - 2026-12-18

### Added

- Public release catalog in DHT (PUB-01): publishing a release now also places
  its signed manifest in the shared public DHT catalog (8 signed BEP44 slots
  with up to 4 entries each, TTL 3600 s; the gzip-compressed manifest is stored
  as HMAC-signed chunks under its own keys). On another machine with the same
  `mesh_secret` and public DHT enabled, the new **🌐 Network catalog** button
  lists published releases, shows the publisher key for confirmation, imports
  the manifest after verifying its Ed25519 signature, pins that key and tries
  to download layers over DHT. Duplicates and forged/corrupt catalog entries
  are rejected. Publishing over the Internet also requires an external
  `layer_node_host` address and forwarded TCP/UDP node ports for layer RPC;
  startup now warns when a private/LAN address is advertised without an
  external host. See `docs/README.ru.md`/`docs/README.en.md` and
  `docs/ARCHITECTURE.*.md`.

### Removed

- Demo mode is gone entirely (DEMO-01): there is no `DemoAdapter`, `demo`
  inference mode, automatic demo release/bootstrap, demo button, sample
  manifest, demo image/audio generation, demo fallbacks, `GenerationStats.demo`
  or `demo` field in the API. `inference_mode` now defaults to `distributed`;
  legacy `"demo"` values in `settings.json` migrate to `"distributed"` on load,
  and old stats rows containing the `demo` key are filtered instead of raising.
  Distributed inference answers only via real forward; when the GGUF, a layer
  or a node is unavailable, the stream ends with an explicit
  `real_forward_unavailable` / `tokenizer_error` chunk.

### Fixed

- Real-DHT catalog publish on Ubuntu (OPS-15): `LibtorrentDhtSession.put()` no longer
  gives up on the first `dht_put_alert` with `num_success=0`; it retries
  `dht_put_mutable_item` until the deadline and still reports success only when a
  remote node accepted the item. Retries are spaced 2 seconds apart: each
  attempt sends a get+put cycle to every DHT node, and libtorrent's DOS blocker
  bans an IP above 5 packets/s for 300 s (on Ubuntu the three loopback sessions
  share one IP, so faster retries made all replies disappear). The loopback
  round-trip test uses timeouts sufficient on Ubuntu, while the
  no-peers-failure check is unchanged.
- Qt worker-dialog crash and DHT alert race (ERR-14):
  `PublicCatalogDialog` / `_CatalogSearchWorker` (and `ImportModelUrlDialog` /
  `_ImportUrlWorker` / `_LocalImportWorker`) could leave a running `QThread`
  alive after the dialog closed, causing Qt to abort the process
  (`QThread: Destroyed while thread is still running`, `0xC0000409`). Running
  workers are now kept alive until `finished`, cancelled by dialogs on close
  (with cancellation checked between catalog slots), disconnected from late
  signals, and awaited before application exit. `LibtorrentDhtSession` now
  serializes `put`/`get`/`add_node`/`stop` with an `RLock`, so UI catalog search
  and the background catalog publisher no longer steal each other's libtorrent
  alerts via `pop_alerts()`. Covered by a subprocess dialog-close regression,
  a concurrent put/get serialization test and a catalog-cancel test.
- Public catalog DHT publication honesty (PUB-02): `LibtorrentDhtSession.put()` no
  longer treats a `dht_put_complete` alert with `num_success=0` as success
  (zero remote nodes now returns False), and `_publish_catalog_entry()` no
  longer writes the catalog slot when any manifest chunk failed to publish.
  PUB-01 is now covered by a real libtorrent DHT loopback test with three
  sessions (publish → search → fetch of a multi-chunk signed manifest) plus
  failure-path tests; physical two-machine Internet/NAT verification remains
  manual. See `docs/PLAN.*.md` PUB-02.
- Deleting the last chat no longer recreates a chat (CHAT-01): `ChatView`
  starts with an unsaved draft `ChatSession(id="")` and does not persist a
  session on startup or after deletion. A session is created only by the first
  message or an explicit "New chat"; changing the model updates the draft
  without writing to SQLite.
- Startup after deleting all releases (ERR-13): startup no longer bootstraps
  any release, so a quota or cache problem cannot kill it. Startup still warns
  about unreferenced cache directories, and the "Clean unreferenced cache"
  button (`orphan_cache_dirs` / `cleanup_orphan_cache`) reclaims their space
  without touching live releases (matched by the `models--<release>` parent of
  `snapshots`).

## [0.4.3] - 2026-12-11

### Fixed

- Frozen build startup crash (ERR-12, caught by install verification):
  deferred verification verdicts were built positionally as
  `VerificationVerdict(False, ["reason"], [])`, putting a list into
  `integrity` so `ok` returned a list; the chat then crashed on
  `QWidget.setEnabled(list)` at startup in the PyInstaller build.
  `VerificationVerdict.ok` is now always bool, deferred verdicts are
  keyword-built, and chat availability is coerced to bool in every mode.
- Crash when switching between downloaded models (ERR-11, follow-up to
  ERR-10, same Qt6Core access violation reproduced on a real window with
  real data): bisection fingered `TorrentTableModel.refresh()` emitting a
  bare `layoutChanged` every 200 ms from the UI timer — combined with
  selection switching in the table this crashed natively in Qt6Core.
  Refresh now uses the sanctioned paths: `beginResetModel/endResetModel`
  when the row set/order changes (entry-id signature), ranged
  `dataChanged` when only values change. Empirically: crashed on the
  first switch before the fix; 3/3 runs of 30 model switches survived
  after it.

## [0.4.2] - 2026-12-11

### Fixed

- Native Qt6Core crash when selecting a model / clicking detail tabs
  (ERR-10, confirmed in the Windows event log as access violation
  0xc0000005 in Qt6Core.dll and reproduced locally): the 200 ms UI timer
  fully rebuilt every details table on each tick, opened a modal
  confirmation from the timer when a model became ready, and let Python
  exceptions escape into the C++ sort. Details updates are now throttled
  (selection change or every 5th tick), readiness is announced with a
  toast instead of a modal, `lessThan`/`data` never raise into Qt, table
  fills run with updates disabled, and the toast auto-dismiss timer is
  bound to the host's lifetime.

### Added

- Mouse-click switching stress in UI smoke (TEST-15): real QTest clicks
  on torrent table rows and the details Peers tab — the exact user path
  behind the ERR-11 crash reports. Verified locally on real data with a
  windowed soak (15 click cycles, timer on) and in CI on both OSes.
- Windows portable build in CI (OPS-14): a dedicated `portable-windows`
  job builds the PyInstaller onedir on `windows-latest`, smoke-launches
  `TorrAi.exe` offscreen (must still be alive after 25 s — catches
  frozen-startup crashes of the ERR-12 class) and publishes
  `TorrAi-windows-x64.zip` as a workflow artifact.
- Model-switching stress in UI smoke (TEST-14): the smoke scenario now
  adds a second demo entry and cycles table selection between models plus
  the details Peers tab 12 times with the main-window timer running —
  the ERR-11 crash regression (previously this hung offscreen and crashed
  natively on the windowed backend).
- LAN-IP node RPC coverage (TEST-13): `LayerNodeTests` now probes and
  fetches a layer over the host's non-loopback IPv4 address — the closest
  single-host approximation of two physical machines. The pinned-certificate
  TLS (`check_hostname=False`) and the 0.0.0.0 bind make the LAN path work;
  the test skips only when no non-loopback interface exists.

### Fixed

- Dead `ChatParams.context_policy` removed, old sessions still load
  (ERR-09): the field was read nowhere. `StateStore._normalize_params`
  now filters unknown keys from older session JSON before
  `ChatParams(**raw)`, instead of raising TypeError and breaking session
  listing (same fragility class as ERR-07).
- Dead localization keys removed (ERR-08): an audit of all 729 RU/EN keys
  found `dlg.refresh` and `set.min_suffix` referenced nowhere (the other
  seemingly unused keys are dynamic constructions). Removed from both
  dictionaries; `I18nTests` now guards against dead keys appearing again.
- Dead settings removed and settings loading hardened (ERR-07): an audit of
  all 128 `Settings` fields found `refresh_hz`, `trusted_peers` and
  `banned_peers` read nowhere (no logic, UI, or tests) — removed.
  `SettingsStore.load` now filters unknown keys from older JSON instead of
  failing into a silent all-defaults rollback, so removing or renaming a
  field can no longer discard the user's settings.
- The import wizard's "allow partial model" checkbox now takes effect
  (ERR-06): `_ImportUrlWorker`, `_LocalImportWorker` and the URL dialog's
  background path hardcoded `allow_partial=True`, and the wizard preset
  was not carried into the URL dialog's options — unchecking the box was
  silently ignored. Workers now read the option (default True for the
  standalone URL dialog, preserving TEST-11 behaviour), and the URL
  dialog propagates the preset value.

## [0.4.1] - 2026-12-11

### Fixed

- Probe snapshots now replace stale layer telemetry (ERR-05):
  `Orchestrator.observe()` unioned every peer's advertised layers forever,
  so a layer dropped by its owner stayed "available" for the whole session
  and kept being selected for replication (the 404s behind ERR-03). A probe
  (`source="probe"`) is the node's authoritative full layer list, so its
  non-empty list now replaces telemetry; per-release DHT/LAN advertisements
  keep the union behaviour.
- Heal cycles no longer spam the log with R1 SHA-less layer skips (ERR-04):
  `download_from_webseeds`/`download_from_dht`/`fetch_layer`/
  `_replicate_layer` logged "у слоя нет SHA-256…" for every affected layer
  on every periodic heal pass (76 repeats in a live event log). All four
  sites now go through a shared `_log_once` helper that deduplicates
  identical lines per key over a 600 s window (the ERR-03 mechanism,
  factored out of the replication failure path).
- Replication no longer retries a peer that 404s on a layer every cycle
  (ERR-03): a peer advertising a layer it does not serve was resurrected by
  each fresh DHT advertisement (`observe()` resets `alive`), producing
  hundreds of identical "не отдал слой … 404" events. Replication now keeps
  a per-(release, layer, peer) cooldown with exponential backoff (base
  `replication_retry_s`, capped at 3600 s, reset on success), selection for
  replication skips cooling peers in favour of healthy ones, and identical
  failure log lines are deduplicated over a 600 s window.
- Failed background URL imports no longer leave ghost releases (ERR-02):
  the placeholder manifest of `start_url_import_background` was persisted
  to the state DB before downloading, so a worker failure (e.g. quota)
  left an empty entry (total_size=0, no files) that survived every restart.
  Placeholders now live only in-session, and startup purges any such rows.
- Already-downloaded releases load at startup regardless of quota (ERR-02):
  `StorageManager.reserve` double-counted its own files (full size required
  plus full size already on disk) and `add_torrent` quota-checked the full
  manifest size when restoring entries, so a model set larger than the
  quota failed to load at every startup with R5 errors. Quota checks now
  run on missing bytes excluding the release itself, and DB restoration
  skips the quota gate entirely.

## [0.4.0] - 2026-12-10

### Added

- macOS portable build in CI (OPS-13): a dedicated `portable-macos` job
  builds the PyInstaller onedir on `macos-latest`, smoke-launches the
  binary offscreen (must still be alive after 20 s) and publishes
  `TorrAi-macos-arm64.tar.gz` as a workflow artifact.
- Linux portable build in CI (OPS-12): a dedicated `portable-linux` job
  builds the PyInstaller onedir on Ubuntu, smoke-launches the binary
  offscreen (must still be alive after 25 s) and publishes
  `TorrAi-linux-x64.tar.gz` as a workflow artifact. The spec now applies
  the Windows icon only on Windows and UPX only when the binary exists.
- Live mode-switch coverage in UI smoke (TEST-12): `tests/smoke_ui.py` now
  cycles demo → openai → llama-server → distributed → demo on a live
  window, asserting the gateway adapter type, the mode hint text, the
  real/fallback probe hint for distributed, and input availability
  (disabled without a llama-server binary) — in CI on both operating
  systems.
- No KV hashing in omit-mode RPC responses (PERF-07): when a client
  advertises `kv_accept`, the server skips `canonical_json(updated_kv)`
  entirely and sends an empty `kv_sha256` — the omit-mode client does not
  verify it because the whole body is already HMAC-signed. The SmolLM2
  distributed benchmark (15 remote blocks, 32 tokens) drops a further
  18.6 s → 13.5 s with identical tokens. Older clients never send the flag
  and keep the full-KV exchange with hash verification unchanged.
- KV omitted from session-mode RPC responses (PERF-06): clients advertising
  `kv_accept` receive `kv=[]` plus `kv_len` instead of the full KV (the KV
  hash stays in the response and the body remains HMAC-signed), complementing
  DIST-14's request-side omission. The SmolLM2 distributed benchmark (15
  remote blocks, 32 tokens) drops 35.8 s → 19.1 s with identical tokens.
  The flag is optional, so older nodes/clients keep the previous full-KV
  exchange in both directions.
- Vectorized KV/activation cleaning and greedy sampling (PERF-05):
  `_clean_activation` and `_kv_rows` now validate via a single numpy
  `asarray` + `isfinite` pass instead of per-element Python loops (the
  profile showed ~2.5 s cumulative over just 16 generated tokens), and the
  greedy sampler picks its argmax via numpy. SmolLM2 32-token generation:
  8.70 s → 7.55 s with identical text. The unreferenced prefix-only
  `download_model_from_url` helper was removed.
- Space limit for local file imports (TEST-11): `import_local_model_file`
  honors `max_size_gb`/`allow_partial` with the same sparse tensor-range
  copy as URL import, and both UI workers (wizard file import and the
  foreground URL dialog) now pass the limit through. Previously the local
  branch silently ignored the limit and the foreground URL worker rejected
  over-limit files instead of going partial.
- Sparse piece mode proven for the rest of the catalog (TEST-10):
  SmolLM2-360M (89 MiB kept of 369 MiB) and Qwen2.5-1.5B (449 MiB kept of
  1066 MiB) both generate identically to their full local runs with the
  remaining blocks served by a separate node process; catalog rows updated.
- Sparse partial import by tensor ranges (TEST-09): a size-limited URL
  import now keeps header + embedding/output/output_norm + whole block
  groups within the limit as a sparse file (holes where the rest will be
  healed from nodes), instead of a plain file prefix. This makes piece
  mode work for converters that scatter mandatory tensors across the file
  (Qwen2.5: 264 MiB kept of 469 MiB, distributed generation identical to
  the full local run). Supersedes the TEST-08 prefix limitation below.
- Partial-prefix limitation documented (TEST-08): a downloaded file prefix
  only works as a "piece" when header + embedding table + `output_norm`
  are inside it (SmolLM2 verified). The Qwen2.5 converter places
  `output_norm` at the very end of the file, so prefixed copies cannot run
  distributed generation — the catalog now says so plainly instead of
  implying every model supports pieces.
- Catalog verification (TEST-07): Qwen2.5-1.5B-Instruct Q4_K_M from the model
  catalog verified against llama.cpp b12977 — identical tokenization, same
  top-1 ("Paris") and top-4; prefill takes ~2 minutes on the built-in CPU
  kernel, which the catalog now states openly.
- Catalog verification (TEST-06): SmolLM2-360M-Instruct Q8_0 from the model
  catalog verified against llama.cpp b12977 — identical prompt tokenization
  and first-step top-1 ("Paris") with the same top-5 set; catalog status
  raised to "verified locally".

## [0.3.0] - 2026-12-10

### Added

- Model catalog (BETA-01): `docs/MODELS.ru.md` / `docs/MODELS.en.md` list
  direct Hugging Face GGUF links (SmolLM2-135M/360M, Qwen2.5-0.5B/1.5B,
  HEAD-verified) with an honest verification status per model and a
  plain-language "download a piece" guide: import by URL with a small size
  limit keeps the file prefix (header + embedding table) locally while
  other nodes compute the missing layers (verified cross-process on
  SmolLM2: 48 MB of 105 MB local, 23 blocks remote, identical text).
- Qwen2 support (BETA-01): architecture-prefixed GGUF metadata
  (`qwen2.attention.*`, rope freq base, RMSNorm epsilon), NeoX-style RoPE
  pairs for qwen2 (llama keeps interleaved — both verified against
  llama.cpp b12977), q/k/v bias application, and a raised 100k element cap
  in metadata array reading that previously desynced headers of
  large-vocabulary models (Qwen 151936 tokens).

### Fixed

- Cancelled/failed URL imports no longer leave multi-GB `.part` files in
  downloads (ERR-01): the streaming loop cleans up its `.part` and `.probe`
  files in a `finally` block. Regression test asserts a cancelled import
  leaves neither behind.
- Sparse partial entries survive restart as PARTIAL (ERR-01): the
  background verification recounts pieces by hash when integrity fails, so
  a sparse partial (full apparent size, missing pieces) returns to PARTIAL
  with wait-for-peers instead of being marked UNVERIFIED — previously the
  size-based partial check could not see sparseness and R13 stayed blocked
  with a misleading status.
- Tokenizer failures in distributed real forward (TEST-04): a prompt token
  missing from the GGUF vocabulary (e.g. the default Russian system prompt
  against a tiny-vocabulary model) now ends the stream with a clean
  `tokenizer_error` terminal chunk instead of crashing through the generic
  gateway error path. Covered by a new all-mode transition audit flow in
  `tests/simulate_process.py` (demo/openai/llama-server/distributed
  switching, not-ready gating, dead-server and missing-binary errors,
  stream cancel, torrent lifecycle) — all 11 simulation flows green.
- Frozen startup race after install: the entry point now waits (≤15 s) for
  the Qt/shiboken directories to become readable before importing PySide6.
  The very first launch right after a silent install could otherwise die
  with "shiboken6/libshiboken does not exist" while antivirus scans the
  freshly unpacked DLLs; a relaunch always worked.

## [0.2.1] - 2026-12-10

## [0.2.0] - 2026-12-10

### Added

- Cross-process wide activations (TEST-05): `tests/simulate_two_nodes.py
  --wide` reruns the two-process kill/reroute scenario on a hidden=64
  fixture (RPC activations wider than the old 256 cap), wired into the CI
  E2E step on both operating systems.
- Session KV omitted from RPC request bodies (DIST-14): in session mode the
  client now sends `kv=[]` because the layer owner ignores the body and
  loads KV from its own store (DIST-05). The SmolLM2 distributed benchmark
  (15 remote blocks, 32 tokens) drops 44.9 s → 36.9 s (~18%) with identical
  tokens. Stateless mode is unchanged; older nodes accept the empty KV too.
- Vectorized kernel hot path (PERF-04): RoPE rotates interleaved pairs in
  batched numpy instead of per-pair Python loops, attention runs all heads
  through one einsum (same GQA head mapping), and activation/logit rounding
  uses `np.round` instead of per-element Python `round`. SmolLM2 16-token
  generation: 6.98 s → 5.77 s with identical tokens; the llama.cpp
  token-for-token comparison still passes with the same 0.00036 first-step
  probability diff.
- GGUF header parsed once per process (PERF-03): `GgufFile` caches parsed
  metadata/tensor index by (path, mtime_ns, size), and numeric metadata
  arrays are bulk-read. Tokenizer + kernel + benchmark previously re-parsed
  ~100k header elements 2–3 times per process; a repeat in-process SmolLM2
  benchmark call drops 4.80 s → 4.09 s (single-shot CLI timings are within
  run-to-run noise, tokens unchanged).
- Process simulation on Linux CI (OPS-11): the `Process simulation` step
  (`tests/simulate_process.py`, all 10 flows) now runs on `ubuntu-latest`
  too — verified `completed/success` via the jobs API. No Windows-only
  steps remain in CI.
- UI smoke on Linux CI (OPS-10): the `UI smoke test` step no longer runs
  only on Windows; verified green on `ubuntu-latest` (jobs API) as well as
  `windows-latest`.
- Full block offload verified (DIST-13): SmolLM2-135M generation with all
  30 blocks served over RPC (`benchmark.py --distributed --remote-start 0
  --remote-count 30`, owner-side session KV, 270 calls) reproduces the local
  tokens exactly in 12.9 s with zero errors; the coordinator keeps only
  embedding lookup and the LM head.
- Web-seed byte ranges by layer offset (TEST-03): `WebSeedClient` now
  requests `[layer.offset, offset+size)` instead of the whole piece span, so
  layers sharing a piece no longer receive each other's bytes and fail hash
  checks. Covered by a two-service E2E scenario
  (`tests/simulate_webseed_services.py`: publish on A, HTTP Range serving,
  full download on B, byte-identical file, verified pieces, refreshed
  verification, chat answer) now running in CI alongside the two-node and
  two-service scenarios.
- Distributed benchmark mode (PERF-02): `tools/benchmark.py --model PATH
  --distributed --remote-start N --remote-count K` runs greedy generation
  with a consecutive block range served over RPC by a local layer node and
  reports elapsed time, tokens/s (overall and generation-only), error count
  and the text sample; the served range is clamped to available blocks.
- Multi-layer RPC ranges verified on a real model (DIST-12): SmolLM2-135M
  generation with 15 consecutive blocks (blk.10–blk.24) served over RPC with
  owner-side session KV produces exactly the local tokens ("Paris. Paris
  is", 8.2 s on the dev machine).
- RPC activations at real hidden sizes (DIST-11): `MAX_ACTIVATION_DIM`
  256 → 16384 (matching the local kernel) and `MAX_FORWARD_BODY` 2 → 16 MB.
  Distributed generation on real models (e.g. SmolLM2 hidden=576) previously
  failed on the first RPC layer with "activation must contain 1..256
  numbers"; it now produces identical tokens to the local path. Stateless
  KV at very large hidden sizes remains bounded by the request body —
  session KV (DIST-05) is the intended mode.
- Verification refresh after layer download (TEST-02): `download_from_dht`
  and `download_from_webseeds` recompute `entry.verification` once every
  piece is present. Previously the verdict computed at `add_torrent` time
  (file absent → integrity=False) stayed stale after a complete download,
  so R13 blocked runs on a READY entry whose pieces all verified.
- Two-service E2E scenario (TEST-01): `tests/simulate_two_services.py` — one
  service imports and publishes a GGUF, a second service (separate data dir)
  downloads all layers via DHT, the assembled file matches the original
  byte-for-byte, pieces verify and chat answers. Building it exposed and
  fixed real bugs: `SwarmService.add` clobbered VERIFIED pieces of a local
  import (so published manifests had no layer hashes), layers had no byte
  offset (layers sharing a piece overwrote each other and the GGUF header
  belonged to no layer) — `LayerInfo.offset` now carries the real span, with
  zero offsets omitted from signatures for backward compatibility — a piece
  was marked VERIFIED after its first stored layer instead of only when all
  covering layers match the manifest hashes, and the DIST-09 import quant
  list still rejected supported Q4_1/Q5_0/Q5_1 tensors.

## [0.1.0] - 2026-12-10

### Added

- Release tooling (OPS-04): `tools/release.py` bumps `__version__` and the
  installer define together and cuts `[Unreleased]` into a dated release
  section; the accumulated history is cut as `[0.1.0] - 2026-12-10`. Note the
  existing `v0.1.0` git tag still points at the initial prototype commit —
  published tags are not moved.
- Dequantized-tensor cache (PERF-01): `GgufFile.tensor()` caches dequantized
  arrays in an LRU capped at 256M float32 elements (~1 GB worst case), so
  repeated tokens pay only matvec instead of re-dequantizing every weight.
  SmolLM2-135M prefill+4 tokens: 24.9 s → 4.3 s on the dev machine, identical
  tokens. A smaller cap (64M) measured only ~5% — cyclic per-layer access
  thrashes an undersized LRU.
- Two-node E2E on Linux CI (OPS-09): the `Two-node E2E simulation` step now
  runs on `ubuntu-latest` too (green on run `ceba2b9`, both OSes). OPS-05 is
  closed: real-data verification is complete (SmolLM2 vs llama.cpp b12977,
  two-process E2E in CI) — remaining machine dependence of benchmark numbers
  is inherent, not unverified state.
- Two-node E2E in CI (OPS-08): the Windows CI job now runs
  `tests/simulate_two_nodes.py` alongside the smoke and process-simulation
  steps.
- Two-node E2E scenario (DIST-10 ✅): `tests/simulate_two_nodes.py` runs layer
  nodes as separate processes — generation via RPC to the primary node, kill
  it, observe the error chunk and clone-down telemetry, reroute to the backup
  clone and regenerate identical text. Covered in-process by
  `DistributedRerouteTests`. Caveat: localhost processes, not two machines.
- Real-model benchmarks and legacy quants (OPS-05 🧪): `tools/benchmark.py
  --model PATH.gguf` runs greedy generation on a real GGUF through the
  DistributedAdapter (verified on SmolLM2-135M-Instruct Q4_K_M: token-for-token
  agreement with llama.cpp b12977, ~0.35 tok/s generation on the dev machine —
  the Python kernel dequantizes on every token). The kernel now decodes
  Q4_1/Q5_0/Q5_1 (in ggml block order d[,m],qh,qs) and reads Q4_0 in the true
  ggml split-half layout; the local kernel no longer truncates activations to
  256 dims, and `parse_gguf_layers` computes layer spans by file offset (real
  GGUF tensor order differs from logical order). RPC activations stay capped
  at 256 dims.
- Append-only DHT catalog journal (DHT-01): per-node monotonic-seq records
  read as a union, avoiding shared-index publish races (TRUST-04 follow-up).
- Windows installer (OPS-07): Inno Setup script + build wrapper producing
  `dist/TorrAi-Setup.exe` from the portable build.
- GPU offload and attachment limits (INFER-08/09): llama-server GPU args from
  settings and enforced OpenAI attachment size limits, covered by tests.
- Local benchmarks (OPS-05/DIST-10 🧪): `tools/benchmark.py` measures import,
  kernel forward and RPC RTT on the synthetic fixture (machine-dependent).
- Portable Windows build (OPS-03): PyInstaller onedir spec/script
  (`tools/build_portable.ps1`) producing `dist/TorrAi/TorrAi.exe` with icon.
- OpenAPI schema (OPS-06): `GET /openapi.json` serves an OpenAPI 3.0 document
  describing all local API routes.
- Takedown and license decisions (TRUST-03): a settings takedown list
  (release_id/infohash) blocking publish/seed, and a per-release license
  decision log in the details panel.
- Signed trust export/import (TRUST-02): Ed25519-signed credit/reputation
  snapshots with monotonic-balance import and tamper rejection.
- Narrow-window support (UI-14): main window minimum lowered to 520×340.
- Log tools and stats export (UI-12/13): level/text log filtering with copy
  and save-to-file, plus per-release statistics CSV export.
- Unsupported-quant refusal (DIST-09): GGUF imports with Q2_K/Q3_K/IQ tensors
  are rejected with a clear message instead of silently degrading.
- Import recommendations (MODEL-09): piece size and layer count tiers by model
  size, auto-applied in the import wizard for local sources.
- Full release removal (MODEL-10): optional complete deletion of cache files,
  seed view, .torrent, kernel and chat history from the delete dialog.
- Onboarding quota (UI-08): first-launch dialog now lets the user pick the
  model disk quota before consenting.
- Orchestrator tools (UI-07): text filter over clone/peer/route lists,
  selected-route explanation, and per-layer replication from the UI
  (`ApplicationService.replicate_layer`).
- Chat drag&drop and edit (UI-05): dropping files attaches them (typed by
  extension, size-limited); user messages get an Edit button that prefills
  the input for resending.
- Release details actions (UI-04): Open folder / Re-verify / Heal buttons and an
  honest empty state; also fixes the missing `DetailsPanel.set_entry`.
- Import pause and ETA (UI-02): URL downloads can pause/resume between chunks
  (`pause_cb` in the service, worker flag, dialog button) and show ETA.
- Settings tools (UI-06): live search over labelled rows, save-time validation
  of server/cache paths and web-seed URLs, and JSON export/import that never
  carries or overwrites secrets (`mesh_secret`).
- Accessibility (UI-09): interface font scale setting applied without restart,
  visible focus outlines, accessible names for tables/inputs, keyboard
  shortcuts (Ctrl+1–6 tabs, Ctrl+F search, Delete, Esc stop), and WCAG-AA
  palette contrast covered by tests.
- Torrent table tools (UI-03): live search, status filter, numeric column
  sorting, column visibility menu and a row context menu (chat, pause/resume,
  verify, seed, publish, open folder, copy magnet/ID, delete).
- Toasts and error centre (UI-11): overlay toasts with auto-dismiss, a 100-entry
  error log dialog (copy/clear) and a status-bar badge; wired into import,
  bundle, seeding, publishing and reverify flows.
- Interface themes (UI-10): dark/light/system palettes in `ui/theme.py`, applied
  app-wide without restart via `Settings.ui_theme` and the settings combo.
- Interface localisation (UI-01 ✅): `ui/i18n.py` RU/EN dictionary with live
  language switching (no restart), `Settings.ui_language` and a settings combo;
  main window, all views, all dialogs, tables, status bar, size/time units and
  model statuses fully migrated.
- Full CI (OPS-01/02): GitHub Actions now run docs checks plus Windows/Linux
  compileall, mojibake (`tools/check_mojibake.py`), F821 undefined-name checks,
  unit tests, UI smoke and process simulation.
- Honest real/demo mode indicator (DIST-08): `ChatGateway.real_forward_probe`
  reports whether distributed mode will run the real forward or fall back to the
  demo protocol (with reason), shown in chat and release details before sending.
- Forward correctness vs llama.cpp (DIST-07 ✅): independent position-0 block
  math plus fixed-seed determinism, and a token-for-token comparison against a
  real llama.cpp b12977 binary via `tools/compare_llama.py` (greedy ids matched
  for 6 steps, first-step probabilities within 4e-4). To get there the kernel
  now reads tensors in ggml layout, applies true SwiGLU and interleaved RoPE,
  reads the RMSNorm epsilon from metadata and applies the final output norm;
  the old 0.75/0.25 KV mixing in the real kernel was removed.
- RPC hardening (DIST-06): forward RPC retries transient failures with a freshly
  signed request per attempt, surfaces HTTP error bodies, and honours a cancel
  event between attempts.
- Owner-side session KV (DIST-05): layer nodes store KV per RPC session (LRU,
  sliding window), verified by `kv_sha256`; clients may omit KV from requests.
- Real distributed forward (DIST-04): when a GGUF tokenizer and kernel are
  available, the coordinator encodes the prompt, walks planned layer ranges
  (local kernel or remote RPC), applies the LM head and sampler, and streams
  decoded tokens; otherwise the honest stub path remains (`demo=True`).
- Token sampler (DIST-03): `inference/sampler.py` with temperature/top-k/top-p,
  repetition penalty, seeded sampling and stop-string helpers; `ChatParams`
  gains `top_k`, `repetition_penalty` and `stop`.
- GGUF embeddings and LM head (DIST-02): `embedding_info` validation (shapes,
  dtypes, tied embeddings, vocab expectations), `embedding_vector`/`logits` on
  the layer kernel, and registration-time rejection of mismatched tensors.
- GGUF tokenizer (DIST-01): new `inference/tokenizer.py` loads vocab/merges/scores
  and special tokens from GGUF metadata, with byte-level BPE encode/decode and a
  SentencePiece fallback. Covered by `GgufTokenizerTests`.
- GGUF kernel hardening (INFER-07): per-call mmap tensor reads, strict supported-
  dtype gating in `supports()`, and logged warnings when falling back to the stub
  transform instead of silently swallowing kernel load failures.
- Unified generation errors (INFER-06): `GenerationChunk.error/error_code`
  (`runtime_timeout`, `runtime_unavailable`, `runtime_http_*`, …), a chat
  "↻ Повторить" retry button after errors, and SSE `error` objects in the API.
- Streaming cancel final chunks (INFER-05): demo/distributed/OpenAI adapters now
  always finish a cancelled stream with a final stats chunk (TTFT/tok/s).
- Honest demo marking (INFER-04): `GenerationStats.demo` flags demo/distributed-demo
  generations, shown in chat stats and the local API (`"demo": true`).
- OpenAI adapter retry and model list (INFER-03): connections retry before the
  first byte (refused/timeout/502/503/504) without duplicating streamed tokens,
  plus `list_models()` over `GET /models`.
- llama-server crash handling (INFER-02): clearer crash/timeout/refused-connection
  errors, optional one-shot auto-restart (`llama_auto_restart`), `restart()` and a
  restart counter.
- llama-server runtime lifecycle (INFER-01): `/health` polling with configurable
  timeout/port, process logs in `logs/llama-server.log`, early-exit errors carry the
  last log line, and unhealthy processes are stopped/restarted. Covered by
  `LlamaServerRuntimeTests`.
- Catalog dedupe and manifest exchange (MODEL-08): dedupe by infohash in
  save/load/upsert, `export_manifest`/`import_manifest` for `manifest.json` with
  duplicate rejection and an optional strict signature gate. Covered by
  `CatalogDedupeTests`.
- Seeding gates (MODEL-07): `publish_release` requires explicit consent (R3),
  restricted licenses block seeding in `can_seed` (R12), hardlink-view fallback
  copies are read-only, and the upload limit applies to the live libtorrent
  session without restart. Covered by `SeedingGateTests`.
- Structured recheck report (MODEL-06): `recheck_report` covers signature verdict,
  file SHA-256, per-piece and per-layer integrity (`layer_integrity_map`), shown as a
  multiline report in the UI. Covered by `RecheckReportTests`.
- Partial/healing resume after restart (MODEL-05): background startup verification now
  marks only hash-verified pieces (`verify_piece_map`), derives progress from disk,
  re-arms wait-for-peers auto-resume, and `heal_incomplete` runs under a HEALING status
  finishing as PARTIAL or READY. Covered by `PartialHealTests`.
- GGUF layer-map validation (MODEL-03): `parse_gguf_layers` now reads tensor dtypes
  through a shared index and rejects offsets outside the file or empty layers;
  `gguf_tensor_summary` reports tensor types and import warns on unknown dtype codes.
- Hugging Face import normalisation (MODEL-02): `blob`/`raw` links are rewritten to
  direct `/resolve/` downloads (`hf.co` included), repo landing pages are rejected
  with a hint, and agent fetch uses the same normalisation.
- Unified import wizard (MODEL-01): `ImportWizardDialog` (source → details → review)
  for URL, local `.gguf`, `.torrent` and magnet, backed by one service-side validation
  path (`ApplicationService.import_model`, `validate_import_source`,
  `parse_magnet_infohash`); local `.gguf` files import in a background worker with
  progress. Covered by `ImportSourceTests`.
- Unified release layout (MODEL-04): release directory + `model/<name>` is the single
  source of truth in `torr_ai/core/paths.py` (`model_relative_path`,
  `torrent_root_name`, `torrent_save_path`) with a shared `build_torrent_bytes` in
  `torr_ai/swarm/bep19.py`; demo and magnet manifests now also place files under
  `model/`. Covered by `ModelLayoutTests`.
- Bilingual development plan (`docs/PLAN.md`, `docs/PLAN.en.md`) with a verified gap
  analysis, P0 blockers, milestones M0–M6, task IDs and acceptance criteria, a full UI/UX
  specification, testing strategy, risks and the first sprint.
- Workflow rule **W7**: agents and contributors must follow the development plan, keep task
  statuses current in the same commit, and never present a demo/imitation as a real result.
- Logical torrent-layer orchestrator (`LayerOrchestrator`): per-layer clone catalog,
  disk vs RAM/VRAM readiness, live ping/queue/load telemetry, replication targets and
  rare-layer prioritization.
- Cost-aware `build_plan()`: minimum total ping/cost routing, completeness and hop
  limits, R16-compatible rerouting, and KV-cache preservation.
- Signed node telemetry and `POST /v1/ping`; only verified local layers are advertised.
- `GET /v1/orchestrator/state` and an orchestrator summary in `/v1/status`.
- UI "Orchestrator" tab with clones, storage state, live pings, seed/route reasons,
  queues, speeds, quotas and reroute events.
- Per-peer model completeness (`release_totals`, `release_shares`,
  `release_memory_shares`) from `/v1/node/info`, used by seed and route costs.
- Demand-driven hot-layer and overloaded-clone replication, load spreading between
  equal clones and a bandwidth-aware clone cost.
- First-launch onboarding with mandatory consent, a "More details" screen and no
  manual network-mode selection; the default is hybrid LAN + Internet.
- "RAM + HDD" details tab with download/load progress, "Ready OK" status and a RAM
  volatility warning.
- Token counters ("requested from network" / "served to network") in the status bar,
  orchestrator summary, chat metrics, statistics and the heal window.
- Contextual "?" help for RAM + HDD, clones/load, route, healing and the full
  security/storage description in settings.
- `tests/simulate_process.py` coverage for add/download, clone equalization,
  nearest-route selection, rerouting and completeness-driven routing.

### Changed

- `route_ping_budget_ms` is checked against pure network RTT (`route_ping_ms`);
  queue/load/cold-disk penalties remain in `total_cost_ms`.
- Gateway reroutes in place through `InferencePlan.apply_routing()`, and
  `DistributedAdapter` resolves `plan.remote_node(index)` dynamically during generation.
- `bandwidth_mbps` is Mbit/s everywhere (node telemetry and UI conversion), and
  orchestrator tables sort numerically while showing the selected release.
- Failed clones reset `failures` after a successful RPC and refresh latency; hot
  layers are counted from recent demand events instead of a clock-sensitive decay.

### Fixed

- URL import no longer crashes: `FileInfo` is imported, bencode comes from
  `torr_ai.swarm.bep19`, and the manifest is signed after `infohash` is set.
- URL import builds a multi-file `.torrent` that matches the release layout
  (`snapshots/model/<name>`), so libtorrent `save_path` and verification agree.
- Bundle `.torrent` root name equals the release directory name (`snapshots`)
  instead of a slug, keeping seeding and `save_path` consistent.
- URL import uses `parse_gguf_layers(..., total_size=...)` for real GGUF files and
  falls back to a synthetic layer map only when the header is incomplete.
- `llama-server` mode no longer fails with `NameError`: `pathlib.Path` is imported
  and covered by a runtime test.
- Restored readable Russian strings in URL import and replaced the mojibake
  `"?????"` status in the simulated swarm with `ModelStatus.READY`.
- Orchestrator rare-layer prioritization stays deterministic when multiple layers
  have the same recent demand and telemetry reports a coarse system clock.
- Telemetry and liveness match the exact `host:port` instead of merging nodes that
  share a host.
- Replication only counts and selects alive clones and is throttled per release, so one
  greedy release cannot block replication of other incomplete models.
- Missing-layer readiness and dead-clone filtering in seed/route selection.

### Documentation

- RU/EN architecture and README updates for orchestrator routing, telemetry, the
  network-ping budget split and exact-address matching.
- Documented hybrid networking, first-launch consent, the RAM + HDD cycle, token
  counters, contextual help and the full security/storage description.

<!-- Replace [Unreleased] with a version heading (e.g. [0.2.0] - 2026-12-05) when tagging. -->

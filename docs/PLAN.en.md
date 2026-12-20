# TorrAi — development plan (functionality and interface)

> 🌐 **Language / Язык:** **English** · [Русский](PLAN.md) · [Rules](RULES.en.md) · [Architecture](ARCHITECTURE.en.md) · [Detailed guide](README.en.md)

**Status:** living document. Updated in the same commit as the code (rule W7).
**Plan version:** 2.21 · 2026-12-20
**Goal:** take TorrAi from an end-to-end demo prototype to a fully working local and
distributed prototype with a clear, predictable interface.

---

## 0. How to use this plan

The plan is the single source of priorities. Before starting work an agent must read this
file (and its Russian mirror), pick a task by priority and mark its status.

### 0.1. Legend

| Marker | Meaning |
|---|---|
| ✅ | done and covered by tests |
| 🟨 | in progress (PR names the owner/branch) |
| ⬜ | planned |
| ⛔ | blocked (reason stated) |
| 🧪 | implemented but needs verification on real data |
| **P0** | blocker: the prototype does not work without it |
| **P1** | required for a "fully working prototype" |
| **P2** | important improvement, after P0/P1 |
| **P3** | research and future work |

### 0.2. Plan rules

1. Every piece of work has an ID (`FIX-01`, `MODEL-03`, `UI-07`, …), a priority and acceptance criteria.
2. The PR/commit references the task ID; the status in the plan changes in the same commit.
3. Work cannot start "outside the plan": add a task with an ID and criteria first.
4. A task cannot be closed without meeting its acceptance criteria and updating RU/EN docs.
5. P0 is done before P1, P1 before P2. Exception: an explicit user decision.
6. The Russian and English plans must match in meaning and IDs.

---

## 1. Definition of Done

The prototype is "fully working" only when all of the following hold.

### 1.1. Functionality

- [ ] Clean install on Windows 10/11 + Python 3.10+ from `requirements.txt`; `run.py` starts.
- [ ] A real GGUF model is imported from a file, `.torrent`, magnet or HTTP(S) URL.
- [ ] Import verifies SHA-256, manifest signature, quota and license; progress, pause,
      resume, cancel and healing work without data loss.
- [ ] A correct `.torrent` is built from the imported model; libtorrent sees the same file
      layout as the manifest and does not reset progress to 0.
- [ ] A second app instance discovers the release (LAN/DHT/web-seed), downloads, verifies
      and runs it.
- [ ] Chat produces real tokens in at least one mode (`llama-server` or `openai`);
      streaming, Stop, retry and errors behave predictably.
- [ ] `distributed` mode either produces real text on a supported model or is clearly
      labelled experimental and never imitates an answer.
- [ ] The local OpenAI-compatible API answers `/v1/models`, `/v1/status`,
      `/v1/chat/completions` (SSE) and returns correct errors.
- [ ] Publishing and seeding require explicit consent; quarantine and rules R1–R33 are not weakened.

### 1.2. Interface

- [ ] No dead buttons, placeholder tabs or menu items without an action.
- [ ] Every long action has progress, cancel and a clear error.
- [ ] Empty, loading and error states are designed and translated.
- [ ] The interface switches between Russian and English without a restart.
- [ ] Keyboard navigation, focus, screen-reader labels and font scaling work.
- [ ] Light and dark themes; the UI survives 125–200% scaling and a narrow window.

### 1.3. Quality

- [ ] `python tools/check_docs.py` — clean.
- [ ] `python -m unittest discover -s tests -v` — green.
- [ ] `python tests/smoke_ui.py` — green.
- [ ] `$env:PYTHONPATH='.'; python tests/simulate_process.py` — all scenarios pass.
- [ ] GitHub Actions CI repeats these checks on Windows and Linux (where applicable).
- [ ] No mojibake (`?????`), secrets, weights or torrents in the repository.

---

## 2. Current state and gaps

### 2.1. Verified baseline (at audit time)

- Local `main` matches `origin/main` (commit `c7debe2`).
- 147 unit/integration tests pass; `tests/smoke_ui.py` and `tests/simulate_process.py` pass.
- `python tools/check_docs.py` passes.
- Demo mode, UI, signatures, quotas, planner, orchestrator and the local API broadly work.

### 2.2. P0 blockers (confirmed in code)

| ID | Defect | Location | Impact | Fix |
|---|---|---|---|---|
| FIX-01 | `FileInfo` is used but not imported | `torr_ai/app/service.py:727` (imports at `:13`) | `NameError` on URL import | Import `FileInfo` from `torr_ai.core.models` |
| FIX-02 | Import of the missing `torr_ai.pack.bencode` module | `torr_ai/app/service.py:738` | `ModuleNotFoundError` on URL import | Use `torr_ai.swarm.bep19.encode_bencode` (or add a thin re-export) |
| FIX-03 | Manifest is signed before `infohash` is set | `service.py:735` → `:747` | Signature becomes invalid | Compute `infohash`, set the field, then sign |
| FIX-04 | `.torrent` layout does not match the manifest | `service.py:739-747` | libtorrent writes to the wrong place, progress resets to 0 | One layout: multi-file torrent rooted at `release_id` with `model/<name>`, matching `save_path`; real libtorrent test |
| FIX-05 | `Path` is not imported | `torr_ai/inference/adapters.py:635` | `llama-server` mode crashes on start | `from pathlib import Path` + start test |
| FIX-06 | Mojibake `?????` in strings | `service.py:468-558,826-842`, `swarm/backend.py:127,154` | Users see `?????` instead of text | Restore UTF-8 strings; add a static check |
| FIX-07 | URL import builds a synthetic layer map | `service.py:715-728` | Layers do not match the real GGUF | Use `parse_gguf_layers()`; keep synthetic only as a logged fallback |
| FIX-08 | No regression tests for URL import and llama-server | `tests/` | Defects come back | Add tests with a local HTTP server and a fake binary |

### 2.3. Functional gaps

| Area | Today | Needed for the prototype |
|---|---|---|
| Model import | URL import is broken; file/`.torrent`/magnet partially | One import wizard: file, `.torrent`, magnet, URL, Hugging Face; validation and preview |
| Layout and torrent | Manifest and torrent layouts diverge | A single source of truth for paths, pieces and `save_path` |
| Healing | Partial download exists but is fragile | Resume after restart, per-piece verification, clear status |
| Real GGUF | Parser exists, but URL import does not use it | Layer map from tensors, quantisation check, warnings |
| Local inference | `llama-server` is broken; `openai` and `demo` work | Stable start/stop, health check, logs, timeouts, restart |
| Distributed inference | Deterministic imitation; no tokenizer, embeddings, LM head or sampler | Real forward: tokenizer → embeddings → layers → LM head → sampler → detokenizer |
| Tokenizer | Missing | Read the tokenizer from GGUF (BPE/SentencePiece) or use an optional dependency |
| Sampler | Missing | temperature, top-p, top-k, repetition penalty, seed, stop strings |
| Trust | Many R12–R33 rules, no global consensus | Document the limits honestly; never promise Byzantine consensus |
| API | Basic OpenAI-compatible set | Parameter validation, error codes, cancellation, OpenAPI schema |
| Packaging | Run from source | Portable build and Windows installer |

### 2.4. UI/UX gaps

| Area | Today | Needed |
|---|---|---|
| UI localisation | Strings hard-coded in Russian | RU/EN switch without restart |
| Import wizard | One dialog with few states | Step-by-step wizard, progress, pause, cancel, errors, license |
| Release table | 13 columns, no filters/settings | Search, filters, sorting, column choice, context actions |
| Release details | Some tabs are read-only | Real data, empty states, "open folder", "recheck" |
| Chat | Works, but errors are unclear | Model readiness, error banners, retry, edit, drag&drop |
| Settings | Many flat toggles | Groups, search, validation, reset, import/export |
| Orchestrator | Table exists | Filters, route explanation, clone actions |
| Accessibility | Not verified | Keyboard, focus, contrast, screen readers, scaling |
| Themes | One theme | Light/dark/system |
| Notifications | Log only | Toasts, error centre, "do not disturb" |

---

## 3. Roadmap

| Milestone | Goal | Exit criterion | Priority |
|---|---|---|---|
| **M0. Stabilisation** | Remove P0 defects and cover them with tests | URL import and `llama-server` work; no mojibake; tests green | P0 |
| **M1. Model lifecycle** | Real import, verification, layout, healing, seeding | A model goes file/URL → verify → torrent → second node | P0/P1 |
| **M2. Local inference** | Reliable `llama-server`/`openai` and real forward only | Real tokens, streaming, Stop, errors, metrics | P1 |
| **M3. Distributed inference** | Real layer forward | Tokenizer + embeddings + LM head + sampler + RPC | P1 |
| **M4. Interface and UX** | Complete, clear, localised UI | Definition of Done §1.2 | P1 |
| **M5. Trust and credits** | Honest limits and robustness | No false promises; critical flows covered | P2 |
| **M6. Release and CI** | Reproducible build and checks | CI, portable build, installer, release notes | P2 |

---

## 4. Tasks by milestone

> Format: `ID · P · task → acceptance criterion (files)`.
> Status is ⬜ by default unless stated otherwise.

### M0. Stabilisation (P0)

| ID | P | Status | Task and acceptance criterion | Files |
|---|---|---|---|---|
| FIX-01 | P0 | ✅ | Import `FileInfo`; URL import no longer raises `NameError` | `torr_ai/app/service.py` |
| FIX-02 | P0 | ✅ | Replace the bencode import with `torr_ai.swarm.bep19`; `.torrent` is built | `torr_ai/app/service.py`, `torr_ai/swarm/bep19.py` |
| FIX-03 | P0 | ✅ | Sign the manifest after `infohash`; `verify_manifest()` passes | `torr_ai/app/service.py`, `torr_ai/trust/signing.py` |
| FIX-04 | P0 | ✅ | One torrent/manifest layout; libtorrent does not reset progress; integration test | `service.py`, `pack/bundle.py`, `swarm/backend.py`, `tests/` |
| FIX-05 | P0 | ✅ | Import `Path`; `llama-server` passes `ensure()` with a fake binary | `torr_ai/inference/adapters.py`, `tests/` |
| FIX-06 | P0 | ✅ | Remove all `?????`; strings are readable in the UI and logs | `service.py`, `swarm/backend.py` |
| FIX-07 | P0 | ✅ | URL import uses `parse_gguf_layers()` for `.gguf`; fallback is logged | `service.py`, `storage/cache.py` |
| FIX-08 | P0 | ✅ | Tests: URL import (local HTTP), llama-server, no mojibake | `tests/test_all.py` or a new module |
| FIX-09 | P0 | ✅ | `python -m compileall torr_ai` and static checks find no undefined names | CI/`tools/` |

### M1. Model lifecycle (P0/P1)

| ID | P | Task and acceptance criterion | Files |
|---|---|---|---|
| MODEL-01 | P0 | ✅ `ImportWizardDialog` wizard (source → details → review; Next blocked until the source validates): URL opens the existing progress dialog (field preset), local `.gguf` imports in a background worker with progress, `.torrent`/magnet synchronously; one validation path and dispatcher `ApplicationService.import_model` + `validate_import_source` (+ hex/base32 `parse_magnet_infohash`); legacy dialogs kept | `ui/dialogs.py`, `ui/torrents_view.py`, `app/service.py`, `swarm/bep19.py`, `tests/` |
| MODEL-02 | P1 | ✅ Hugging Face import: `normalise_huggingface_url` (`blob`/`raw` → `resolve`, `hf.co` → `huggingface.co`) applied in source validation, URL import and agent fetch; bare repo pages rejected with a clear error; file name taken from the direct link | `pack/fetch.py`, `service.py`, `tests/` |
| MODEL-03 | P1 | ✅ Layer map from GGUF tensors (shared `_read_gguf_tensor_index` with dtypes); offsets within `[data_offset, total)` and positive layer sizes validated with a clear error (synthetic fallback is logged); `gguf_tensor_summary` counts tensor types and import logs a warning for unknown dtype codes | `storage/cache.py`, `inference/gguf.py`, `tests/` |
| MODEL-04 | P0 | ✅ Layout: release directory (`.../models--<id>/snapshots`) + `model/<name>` is the single source of truth (`torr_ai/core/paths.py`: `model_relative_path`, `torrent_root_name`, `torrent_save_path`; shared `build_torrent_bytes` in `swarm/bep19.py`) for manifest, torrent and `save_path`; magnet manifests also under `model/`; URL-import integration test | `core/models.py`, `core/paths.py`, `pack/bundle.py`, `swarm/backend.py`, `swarm/bep19.py`, `tests/` |
| MODEL-05 | P1 | ✅ Healing: after restart the background check syncs hash-verified pieces (`verify_piece_map`, PARTIAL with "pieces N/M", on-disk progress) and re-arms `_wait_for_peers` for auto-resume; `heal_incomplete` runs as HEALING and finishes PARTIAL/READY; details show ready-piece counts | `service.py`, `swarm/`, `trust/signing.py`, `ui/details_panel.py`, `tests/` |
| MODEL-06 | P1 | ✅ Verify/recheck: structured `ApplicationService.recheck_report` (signature/verdict, file SHA-256, per-piece `verify_piece_map`, per-layer `layer_integrity_map`) and a multiline report in the "Проверка" dialog instead of a truncated error list | `trust/signing.py`, `app/service.py`, `ui/torrents_view.py`, `tests/` |
| MODEL-07 | P1 | ✅ Seeding: publishing requires explicit consent (`publish_release(consent=...)`, otherwise PermissionError R3; UI consent dialog, auto-publish checkbox); NC/gated licenses blocked in `can_seed` (R12); hardlink view sets read-only on fallback copies (hardlinks share the inode with the cache); upload limit applied to the live libtorrent session without restart (`set_upload_limit` + settings hook) | `service.py`, `core/rules.py`, `storage/cache.py`, `swarm/backend.py`, `ui/`, `tests/` |
| MODEL-08 | P1 | ✅ Catalog: dedupe by infohash in `save`/`load`/`upsert` (last wins); `export_manifest`/`import_manifest_file` plus service `export_manifest`/`import_manifest` rejecting duplicates by infohash with an optional strict signature gate (`require_valid_signature`) | `app/catalog.py`, `app/service.py`, `tests/` |
| MODEL-09 | P2 | ✅ Model-aware recommendations: `import_recommendations(total_size)` (piece 1/4/16/32 MB and layers 8/16/32/64 by size); the import wizard auto-applies them for local .gguf/.torrent sources until the user edits parameters manually | `storage/cache.py`, `ui/dialogs.py`, `tests/` |
| MODEL-10 | P2 | ✅ Release removal: `remove_torrent(delete_files=...)` — list/DB only by default; with the flag also cache, seed view, .torrent, kernel and chat sessions; delete dialog with a full-delete checkbox and result toast | `service.py`, `app/state.py`, `storage/cache.py`, `inference/node.py`, `ui/torrents_view.py`, `tests/` |
| PUB-01 | P1 | ✅ Public catalog of published releases in DHT: `publish_release()` queues the signed manifest into BEP44 slots (8 slots × 4 entries, TTL 3600 s) and gzip-compressed manifest chunks (560 bytes, up to 64) under an HMAC derived from `mesh_secret`; `search_public_catalog()` queries all slots and checks HMAC/freshness, `import_catalog_release()` reassembles chunks with SHA-256 verification, verifies the Ed25519 manifest signature, pins the publisher key (R3) and rejects duplicates by release_id/infohash; UI "🌐 Network catalog" button in the torrents toolbar (background search, table, publisher-key confirmation, import + DHT download); startup warning for a local address without `layer_node_host`. Acceptance: `PublicCatalogTests` (chunking/tamper/wrong-secret, publish→search→import→pin→duplicate), two-service E2E through the catalog, dialog smoke. Caveat: cross-Internet visibility requires both machines to share `mesh_secret`, have public DHT enabled, an external address and forwarded TCP/UDP ports for layer downloads | `swarm/dht.py`, `app/service.py`, `ui/dialogs.py`, `ui/torrents_view.py`, `ui/i18n.py`, `tests/` |
| PUB-02 | P1 | ✅ PUB-01 verification over the real libtorrent DHT transport: `LibtorrentDhtSession.put` is fixed — a `dht_put_alert` with `num_success=0` now returns False (previously the "DHT put complete" text was taken as success); `_publish_catalog_entry` does not write the catalog slot unless every manifest chunk was published; `RealDhtCatalogTests` uses three loopback libtorrent sessions to verify publish→search→fetch of a multi-chunk signed manifest, while `PublicCatalogTests` covers put failure without peers and on a chunk failure. Caveat: physical two-machine Internet runs still require manual NAT/port-forwarding verification | `swarm/dht.py`, `tests/`, `docs/` |
| PUB-04 | P2 | ✅ Automatic public IP detection for public DHT: when `layer_node_host` is empty, TorrAi tries to detect the external IP on startup via HTTPS (ipify/checkip/ifconfig.me, timeout, `is_global` validation) and uses it for layer/DHT advertisements; on success it logs a clear port-forwarding reminder, on failure it warns and asks for a manual address. Settings get a "Detect" button next to the external address field. Criterion: with internet access and empty external address, DHT advertises the public IP without manual input; manual address/hostname wins; offline startup is not blocked and falls back to LAN IP | `core/net.py`, `app/service.py`, `ui/settings_view.py`, `ui/i18n.py`, `tests/` |
| PUB-05 | P2 | ✅ Best-effort automatic port forwarding for public DHT/layer node: on startup (when `layer_node_dht` is enabled) TorrAi tries to map TCP `layer_node_port` and UDP `layer_node_dht_port` via UPnP IGD (stdlib, no new deps), logs success/failure reason; never blocks startup. Portable/exe build also collects native `libtorrent` files (`collect_all`) for public DHT. Criterion: on routers with UPnP enabled ports are mapped automatically; without UPnP/CGNAT the app does not crash and logs a clear manual-forwarding hint | `core/net.py`, `app/service.py`, `tools/build_portable.spec`, `tests/` |

### M2. Local inference (P1)

| ID | P | Task and acceptance criterion | Files |
|---|---|---|---|
| INFER-01 | P1 | ✅ `llama-server`: start with settings args (`-m/--host/--port`, GPU override), `GET /health` polling until `llama_health_timeout_s` (503 = loading), port as `Settings.llama_port` field, stdout/stderr to `logs/llama-server.log` with last-line tail in early-exit errors, terminate/kill stop and unhealthy-active restart; process stopped on health timeout | `inference/adapters.py`, `core/models.py`, `tests/` |
| INFER-02 | P1 | ✅ `llama-server`: crash/timeout yields clear errors (early exit with log tail, timeout with port/log path, refused connection in stream with a log hint); `llama_auto_restart` flag enables one retry, `restarts` counter, public `restart()`; unhealthy active process restarted by `ensure()` | `inference/adapters.py`, `core/models.py`, `tests/` |
| INFER-03 | P1 | ✅ `openai`: self-loop guard and timeouts (existing), retry before first byte (refused/reset/timeout/502/503/504, no stream duplication), `list_models()` via `GET /models`, image/audio/transcribe modalities (existing) | `inference/adapters.py`, `tests/` |
| INFER-04 | P1 | ✅ Was: `demo` answers were honestly marked (`GenerationStats.demo`, UI/API). Closed by DEMO-01: demo mode is fully removed, `GenerationStats.demo` and the API `demo` field no longer exist; legacy stats rows with the `demo` key are filtered on load | `inference/adapters.py`, `ui/chat_view.py`, `inference/api.py`, `app/state.py`, `tests/` |
| INFER-05 | P1 | ✅ Streaming: Stop/cancel in every adapter ends with a final chunk carrying metrics (distributed/OpenAI no longer bare-return without final stats); TTFT and tok/s in final stats | `gateway.py`, `api.py`, `chat_view.py`, `inference/adapters.py`, `tests/` |
| INFER-06 | P1 | ✅ Errors: `GenerationChunk.error/error_code` (`runtime_timeout`, `runtime_unavailable`, `runtime_http_<code>`, `layer_rpc_error`, `model_not_ready`, `route_lost`, `inference_error`…), hints in text, chat "↻ Повторить" retry button, `error{code,message}` in SSE API | `inference/`, `ui/chat_view.py`, `tests/` |
| INFER-07 | P1 | ✅ GGUF kernel: `SUPPORTED_DTYPES`/`is_supported_dtype` (F32/F16/BF16/Q4_0/Q4_1/Q5_0/Q5_1/Q8_0/Q4_K/Q5_K/Q6_K), per-call mmap tensor reads with seek/read fallback, `supports()` requires supported dtypes for all layer tensors, `ensure_layer_kernel` logs a warning instead of silently swallowing failures into the stub | `inference/gguf.py`, `node.py`, `tests/` |
| INFER-08 | P2 | ✅ GPU layer offload by VRAM: `llama_server_args` forwards `-ngl/--main-gpu/--tensor-split` from GPU/VRAM settings; applied by RuntimeManager on llama-server start | `core/autoconfig.py`, `inference/adapters.py`, `tests/` |
| INFER-09 | P2 | ✅ OpenAI multimodality: image_url/input_audio content parts, image/audio generation and transcription in the adapter, attachment size limit `max_attachment_mb` in `load_attachment` | `core/multimodal.py`, `inference/adapters.py`, `tests/` |
| DEMO-01 | P1 | ✅ Full demo removal: no `DemoAdapter`, `demo` mode, demo release/button/bootstrap, `Catalog.sample_manifest`, `ApplicationService.add_demo`, `GenerationStats.demo`, `Settings.demo_tokens_per_sec`, demo media or demo fallbacks; `inference_mode` defaults to `distributed`, legacy `"demo"` in `settings.json` migrates to `"distributed"`; `ChatGateway.set_mode` rejects unknown modes; `StateStore.load_messages` ignores the legacy `demo` stats key; distributed without a real GGUF/layers returns explicit `real_forward_unavailable`/`tokenizer_error` instead of an imitation. Acceptance: `grep -ri demo torr_ai/` is empty (except migration/comments), 316 unit/integration tests, UI smoke and all simulate-* green, RU/EN docs updated | `inference/`, `app/`, `ui/`, `tools/`, `tests/`, `docs/` |

### M3. Distributed inference (P1)

Target path: pipeline parallelism over layer ranges. The coordinator owns the tokenizer,
embeddings, LM head and sampler; nodes apply their layer ranges and return activations and
the updated KV. If layers or weights are unavailable, an explicit error is returned, not an imitation.

| ID | P | Task and acceptance criterion | Files |
|---|---|---|---|
| DIST-01 | P1 | ✅ Load the tokenizer from GGUF (`GgufTokenizer.from_gguf`: vocab, merges, scores, special/bos/eos/unk), byte-level BPE encode/decode with llama pre-tokenisation, SentencePiece fallback without merges, `tokenizer_for_model` | `inference/tokenizer.py` (new), `inference/gguf.py`, `tests/` |
| DIST-02 | P1 | ✅ Embeddings and LM head: `GgufFile.embedding_info` (2D/dtype/hidden/vocab checks, tied embeddings, expected vocab), `GGUFLayerKernel.embedding_vector/logits`, `ensure_layer_kernel` rejects mismatched embedding/output with a warning | `inference/gguf.py`, `node.py`, `tests/` |
| DIST-03 | P1 | ✅ Sampler `inference/sampler.py`: `SamplingParams.from_chat_params` (ChatParams gains top_k/repetition_penalty/stop), temperature→top-k→top-p, repetition penalty, seeded determinism, `truncate_at_stop`/`partial_stop_suffix_len` for streaming | `inference/sampler.py` (new), `core/models.py`, `tests/` |
| DIST-04 | P1 | ✅ Real forward: with a GGUF tokenizer+kernel the coordinator runs encode → embedding lookup → planned layers (local kernel / remote RPC) → LM-head → sampler → streamed decoded tokens with stop handling; embed/output layers are not applied twice; without a real GGUF/layers an explicit `real_forward_unavailable` error is returned instead of a stub | `inference/adapters.py`, `inference/node.py`, `inference/gateway.py`, `tests/` |
| DIST-05 | P1 | ✅ KV cache on the range owner: server-side LRU session store (`session` in RPC, KV no longer carried in the body), sliding window on load/store, client `kv_sha256` verification; stateless mode retained without a session | `inference/node.py`, `inference/adapters.py`, `tests/` |
| DIST-06 | P1 | ✅ RPC hardening: TLS+HMAC (existing), timeouts (existing), transient-failure retries with per-attempt re-signing, HTTP errors with response body, cancel parameter (checked before each attempt), R10/R16 hop limits in planner/gateway (existing) | `inference/node.py`, `inference/adapters.py`, `tests/` |
| DIST-07 | P1 | ✅ Correctness test: fixed-seed determinism (two identical runs), an independent block reference at position 0, and comparison against a real llama.cpp b12977 binary (`tools/compare_llama.py`): greedy token ids matched for 6 steps, first-step probabilities within 4e-4. Fixed along the way: ggml tensor layout, SwiGLU, interleaved RoPE and the final norm; no binary in CI, comparison stays a manual step | `tests/`, `inference/gguf.py`, `tools/compare_llama.py` |
| DIST-08 | P1 | ✅ UI shows the mode before sending: `ChatGateway.real_forward_probe` (cached by path/mtime) → chat label ("real forward" / "real forward unavailable: reason") and a line in the release details "Инференс" tab | `inference/gateway.py`, `ui/chat_view.py`, `ui/details_panel.py`, `tests/` |
| DIST-09 | P2 | ✅ Clear refusal for unsupported quants: the shared import tail checks GGUF tensor types and rejects Q2_K/Q3_K/IQ etc. with a clear message (supported: F32/F16/BF16/Q4_0/Q4_1/Q5_0/Q5_1/Q8_0/Q4_K/Q5_K/Q6_K); unknown dtype codes stay a warning | `app/service.py`, `storage/cache.py`, `tests/` |
| DIST-10 | P2 | ✅ Distributed-path benchmark: `tools/benchmark.py` measures forward tokens/s and RPC RTT; a dedicated two-process run `tests/simulate_two_nodes.py` — generation via RPC to the primary node, process kill, stream error, clone-down telemetry → reroute to the backup clone → identical text; unit test `DistributedRerouteTests`. Caveat: two processes on one machine, two physical machines were not tested | `tools/benchmark.py`, `tests/`, `ui/statistics_view.py` |
| DIST-11 | P2 | ✅ RPC activations at real hidden sizes: `MAX_ACTIVATION_DIM` 256 → 16384 (matching `GGUFLayerKernel.MAX_DIM`), `MAX_FORWARD_BODY` 2 → 16 MB. Before the fix distributed SmolLM2 generation died with "activation must contain 1..256 numbers"; after — the same text " Paris." as local in 4.0 s; validation and wide-RPC tests green. Stateless KV at huge hidden sizes is still bounded by the request body — session KV (DIST-05) is the intended path | `inference/node.py`, `tests/` |
| DIST-12 | P2 | ✅ Multi-layer RPC range on a real model: SmolLM2-135M with 15 consecutive remote blocks (blk.10–blk.24, owner-side session KV over 135 RPC calls) — text "Paris. Paris is" matched local generation in 8.2 s; manual verification on the downloaded model (no weights in CI, mechanics covered by `DistributedRerouteTests`/DIST-05) | `inference/node.py`, `inference/adapters.py`, `tests/` |
| DIST-13 | P2 | ✅ Full block offload to the node: SmolLM2-135M with all 30 blocks over RPC (`benchmark.py --distributed --remote-start 0 --remote-count 30`, session KV, 270 calls) — text matched local in 12.9 s, zero errors; the coordinator keeps only embedding/LM-head | `tools/benchmark.py`, `inference/node.py`, `tests/` |
| DIST-14 | P2 | ✅ Don't ship KV in the RPC body in session mode: the client sends `kv=[]` since the server ignores the body and loads KV from its own store (DIST-05); backward compatible (old nodes ignore it too). Measured on SmolLM2 (15 blocks, 32 tokens): 44.9 → 36.9 s (~18%), identical text; payload-capture test green | `inference/node.py`, `tests/` |

### M4. Interface and UX (P1)

| ID | P | Task and acceptance criterion | Files |
|---|---|---|---|
| UI-01 | P1 | ✅ RU/EN localisation without restart: `ui/i18n.py` dictionary (key parity tested), `Settings.ui_language`, settings switch; main window, all views, all dialogs, tables, status bar, size/time units and model statuses migrated; remaining Russian strings are docstrings/comments and service logs only | `ui/i18n.py` (new), `ui/`, `tests/` |
| UI-02 | P1 | ✅ Import wizard: validated steps (MODEL-01), progress and speed in the download dialog, ETA and a Pause button added (`pause_cb` in service, worker pause flag), cancel and restart-after-error | `ui/dialogs.py`, `app/service.py`, `tests/` |
| UI-03 | P1 | ✅ Release table: search by name/ID/license/infohash, status filter, sorting on any column (numeric keys), column visibility choice, context menu (chat/pause/resume/verify/seed/publish/open folder/copy magnet and ID/delete) | `ui/torrents_view.py`, `tests/` |
| UI-04 | P1 | ✅ Details: real data (existing), "Open folder", "Re-verify" and "Heal" actions in the General tab, honest empty state without a selected release; also added the missing `DetailsPanel.set_entry` (called from import flow) | `ui/details_panel.py`, `tests/` |
| UI-05 | P1 | ✅ Chat: readiness and reason banners (existing), retry after errors (INFER-06), drag&drop attachments with extension-based typing and size limit, "Edit" button on user messages (prefills the input) | `ui/chat_view.py`, `tests/smoke_ui.py` |
| UI-06 | P1 | ✅ Settings: groups (existing), search over labelled rows (hides non-matching form rows), save-time validation (llama-server path, HDD/SSD folders not files, web-seed URLs http(s) only), auto-reset (existing), JSON export/import without secrets (`mesh_secret` excluded and never overwritten by import, view tab rebuilt) | `ui/settings_view.py`, `tests/` |
| UI-07 | P1 | ✅ Orchestrator: text filter over clone/peer tables and route/seed/event lists, selected-route explanation under the list (reason + hops), "Replicate selected layer" via public `ApplicationService.replicate_layer` | `ui/orchestrator_view.py`, `app/service.py`, `tests/` |
| UI-08 | P1 | ✅ Onboarding: resources/load, network (hybrid, no manual choice), what will be downloaded, mandatory consent, disk quota chosen before start; storage folder via disk settings (`storage_tier`, applies after restart) | `ui/app.py`, `ui/dialogs.py`, `tests/smoke_ui.py` |
| UI-09 | P1 | ✅ Accessibility: interface scale `Settings.ui_font_scale` (applied without restart), visible focus in stylesheet, accessibleName/Description for the torrent table, search, chat input and details/orchestrator/statistics tables (follow language), keyboard: Ctrl+1–6 tabs, Ctrl+F search, Delete remove, Esc stop; dark/light palette contrast ≥ WCAG AA (tested) | `ui/theme.py`, `ui/main_window.py`, `ui/torrents_view.py`, `ui/chat_view.py`, `core/models.py`, `tests/` |
| UI-10 | P1 | ✅ Light/dark/system theme: parameterised stylesheet (dark/light palettes), `resolve_theme/apply_theme`, `Settings.ui_theme`, settings switch applied app-wide without restart | `ui/theme.py`, `ui/main_window.py`, `ui/settings_view.py`, `tests/` |
| UI-11 | P1 | ✅ Toasts (`ui/toasts.py`: ToastHost overlay with auto-dismiss) and error centre (100-entry ErrorLog, list/copy/clear dialog, "⚠ Errors (N)" status-bar badge); wired into import/background import, bundle, seeding, publishing, reverify and log errors | `ui/toasts.py` (new), `ui/main_window.py`, `ui/torrents_view.py`, `tests/` |
| UI-12 | P2 | ✅ Statistics: per-release CSV export (UTF-8 BOM for Excel); speed bars live in the details Speed tab, no separate trend charts | `ui/statistics_view.py`, `tests/` |
| UI-13 | P2 | ✅ Log: level filter (all/errors/warnings) plus text search, copy to clipboard, save to file; lines are buffered for re-filtering | `ui/main_window.py`, `tests/` |
| UI-14 | P2 | ✅ Narrow window and high DPI: main window minimum lowered to 520×340 (minimum size/fit/details panel), verified by launching at 520×340 without clipping | `ui/main_window.py`, `ui/theme.py`, `ui/torrents_view.py`, `tests/` |
| CHAT-01 | P1 | ✅ Deleting the last chat no longer recreates one: `ChatView` starts with a draft `ChatSession(id="")` and does not persist a session on open/delete; a session is created only by the first message (`_ensure_session`) or an explicit **New chat**; after deleting the last chat the list stays empty and the input shows the draft. Changing the model updates the draft without a DB write. Acceptance: regression in `tests/smoke_ui.py` (delete the last chat → `sessions() == []`), a draft unit test, smoke green | `ui/chat_view.py`, `tests/smoke_ui.py`, `tests/test_all.py` |

### M5. Trust and credits (P2)

| ID | P | Task and acceptance criterion | Files |
|---|---|---|---|
| TRUST-01 | P2 | ✅ Document the limits of R12–R33: "Trust boundaries" section in RULES RU/EN (bounded-weight gossip, not Byzantine consensus or a global PKI; CAS and identity uniqueness remain open) | `docs/RULES.*.md` |
| TRUST-02 | P2 | ✅ Credit/reputation export/import: Ed25519-signed snapshot (`trust/export_import.py`, R26 node_id), import only improves per-node balances (monotonic maxima), tampering rejected; service `export_trust`/`import_trust` | `trust/export_import.py` (new), `app/service.py`, `tests/` |
| TRUST-03 | P2 | ✅ Licenses and takedown: `license_decisions` (NC/gated license + `Settings.blocked_releases` takedown by release_id/infohash), blocked in `can_seed`, decision log in release details, service `block_release`, settings field | `core/rules.py`, `app/service.py`, `ui/details_panel.py`, `ui/settings_view.py`, `tests/` |
| TRUST-04 | P3 | ✅ CAS/catalog-consensus research: options (append-only journal, CRDT, CAS in newer BEP44, external HTTP catalog), append-only journal recommended; implementation is a separate follow-up task | `docs/ARCHITECTURE.*.md` |

### M6. Release, CI and documentation (P2)

| ID | P | Task and acceptance criterion | Files |
|---|---|---|---|
| OPS-01 | P1 | ✅ GitHub Actions (`.github/workflows/ci.yml`, replaces docs-only): docs job + test job on Windows and Ubuntu — install, compileall, mojibake, F821, unit, UI smoke, simulation | `.github/workflows/` |
| OPS-02 | P1 | ✅ Mandatory `compileall` and `python tools/check_mojibake.py` (+ flake8 F821 for undefined names) in CI and locally | CI/`tools/check_mojibake.py` |
| OPS-03 | P2 | ✅ Portable build: `tools/build_portable.spec` + `tools/build_portable.ps1` (PyInstaller onedir, windowed, `tools/torrai.ico` icon), verified by launching `dist/TorrAi/TorrAi.exe`; an Inno installer is a separate task if needed | `tools/`, `docs/` |
| OPS-04 | P2 | ✅ Versioning and release notes: the single version source in `torr_ai/__init__.py` plus the installer's `MyAppVersion` are kept in sync by `tools/release.py` (patch/minor/major/cut, `--dry-run`); history is cut as `[0.1.0] - 2026-12-10` in `CHANGELOG.md` (the existing `v0.1.0` tag on the initial commit was not moved); `ReleaseScriptTests` | `CHANGELOG.md`, `docs/`, `tools/release.py` |
| OPS-05 | P2 | ✅ Benchmarks: `tools/benchmark.py` — synthetic mode (local .gguf import, kernel forward, RPC RTT) and a real mode `--model PATH.gguf` (greedy generation on a real model); verified on SmolLM2-135M-Instruct Q4_K_M: tokens matched llama.cpp b12977, ~0.35 tok/s generation on the dev machine (the Python kernel caches dequantized tensors — PERF-01); indicative machine-dependent numbers. Promoted from 🧪 to ✅: real-data verification is complete (SmolLM2 vs llama.cpp b12977, two-process E2E green in CI on Windows and Linux) — machine dependence is a property of benchmarks, not unverified state | `tools/benchmark.py`, `docs/` |
| OPS-06 | P2 | ✅ OpenAPI schema for the local API: `openapi_schema()` (OpenAPI 3.0.3, all /v1/* routes) + `GET /openapi.json` endpoint | `inference/api.py`, `tests/` |
| OPS-07 | P2 | ✅ Windows installer: `tools/installer.iss` + `tools/build_installer.ps1` (Inno Setup 6, EN/RU, shortcuts), verified by a real compile to `dist/TorrAi-Setup.exe` (~46 MB) | `tools/` |
| DHT-01 | P2 | ✅ Append-only DHT catalog journal (implements the TRUST-04 recommendation): `journal:<node>:<seq>` records under monotonic version, union read by freshest seq, no shared-index write races | `swarm/dht.py`, `tests/` |
| OPS-08 | P2 | ✅ Two-process E2E in CI: a `Two-node E2E simulation` step in the Windows CI job (`.github/workflows/ci.yml`) runs `tests/simulate_two_nodes.py` (like the existing smoke/simulation steps) and fails on a non-zero exit; verified locally (scenario exit 0, F821 clean, YAML valid); cloud run `9f99d91` — success | `.github/workflows/ci.yml`, `tests/` |
| OPS-09 | P2 | ✅ The `Two-node E2E simulation` step also on the Linux job (drop the `if: Windows` guard): the scenario is platform-neutral (subprocesses, ephemeral ports, sets `PYTHONPATH` itself); criterion met — run `ceba2b9`: the step completed successfully on both `ubuntu-latest` and `windows-latest` (jobs API) | `.github/workflows/ci.yml`, `tests/` |
| OPS-10 | P2 | ✅ UI smoke also on the Linux job: dropped the `if: Windows` guard from the `UI smoke test` step (the script is offscreen-only and CI already installs Qt libraries with `QT_QPA_PLATFORM=offscreen`); criterion met — run `dc8c539`: the step is `completed/success` on both `ubuntu-latest` and `windows-latest` (jobs API) | `.github/workflows/ci.yml`, `tests/smoke_ui.py` |
| OPS-11 | P2 | ✅ Process simulation also on the Linux job: dropped the `if: Windows` guard from the `Process simulation` step (the script has no platform-specific APIs: threads, localhost HTTP, simulated backend); criterion met — run `d1881f1`: the step is `completed/success` on both `ubuntu-latest` and `windows-latest` (jobs API) | `.github/workflows/ci.yml`, `tests/simulate_process.py` |
| OPS-12 | P2 | ✅ Linux portable build in CI: a dedicated `portable-linux` job builds the PyInstaller onedir on `ubuntu-latest`, smoke-launches the binary (offscreen, still alive after 25 s) and publishes `TorrAi-linux-x64.tar.gz` as an artifact; spec: Windows-only icon, UPX only when the binary exists. Criterion met — run `eef6aa3`: the `portable-linux` job is `success` on `ubuntu-latest` (jobs API); the Windows build still works locally | `.github/workflows/ci.yml`, `tools/build_portable.spec` |
| OPS-13 | P2 | ✅ macOS portable build in CI: a `portable-macos` job on `macos-latest` builds the PyInstaller onedir, smoke-launches the binary (offscreen, alive after 20 s) and publishes `TorrAi-macos-arm64.tar.gz` as an artifact (`.app` bundle or onedir folder — whichever lands in `dist/`). Criterion met — run `d7bd87c`: the `portable-macos` job is `success` (jobs API) | `.github/workflows/ci.yml`, `tools/build_portable.spec` |
| OPS-14 | P2 | ✅ Windows portable build in CI: a `portable-windows` job on `windows-latest` builds the PyInstaller onedir from the same spec, smoke-launches `TorrAi.exe` (offscreen, alive after 25 s — catches frozen-startup crashes of the ERR-12 class) and publishes `TorrAi-windows-x64.zip` as an artifact. Criterion met — run `ac87840`: the `portable-windows` job is `success` (jobs API) | `.github/workflows/ci.yml`, `tools/build_portable.spec` |
| OPS-15 | P0 | ✅ Green CI after PUB-02/ERR-14: on Ubuntu the `test (ubuntu-latest)` job failed in `RealDhtCatalogTests.test_public_catalog_roundtrip_over_real_libtorrent_dht` (`num_success=0`). Root cause found via `dht_log`/`dht_pkt_alert`: retrying `dht_put_mutable_item` every 0.25 s sent a get+put cycle to every node and exceeded libtorrent's built-in 5-packets/s-per-IP limit — the DOS blocker banned the shared loopback IP for 300 s, so replies disappeared. `put()` now retries until the deadline every 2 s and still claims success only for `num_success > 0`; the real-DHT test uses 20 s timeouts and the no-peers-returns-False check remains. Criterion met — run `27b399d`: `test (ubuntu-latest)` and `test (windows-latest)` are `success` (jobs API), temporary diagnostics removed | `torr_ai/swarm/dht.py`, `tests/test_all.py`, `docs/ARCHITECTURE.*.md` |
| PERF-01 | P2 | ✅ Dequantized-tensor cache in `GgufFile.tensor()`: LRU capped at 256M float32 elements (≈1 GB worst case; a smaller cap is useless — cyclic per-layer access yields a zero LRU hit rate). Result on SmolLM2-135M: 24.9 s → 4.3 s for prefill+4 tokens (×5.8), identical tokens ("Paris. Paris is"); kernel tests green | `inference/gguf.py`, `tests/` |
| PERF-02 | P2 | ✅ Distributed benchmark mode: `tools/benchmark.py --model --distributed --remote-start/--remote-count` measures generation with an RPC block range on a real model (productizing the DIST-12 manual check via `benchmark_distributed_forward`). SmolLM2, 15 remote blocks: 7.9 s, text "Paris. Paris is", zero errors; fixture unit test (`remote_layers=[1]`, identical text) green | `tools/benchmark.py`, `tests/` |
| PERF-03 | P2 | ✅ Parse the GGUF header once: metadata/tensor-index cache keyed by (path, mtime_ns, size) in `GgufFile` (tokenizer+kernel+benchmark no longer re-parse ~100k elements 2–3 times) and bulk numeric-array reads in `cache._read_value`. Measured: a repeat in-process call 4.80 → 4.09 s; the CLI run is within ±0.5 s noise (4.19 vs 4.27 before, identical tokens) — the win is deterministic in parse count (3 → 1 per process), not wall-clock; header/tokenizer/cache tests green | `inference/gguf.py`, `storage/cache.py`, `tests/` |
| PERF-04 | P2 | ✅ Vectorized kernel hot path: numpy RoPE (batched interleaved pairs), batched per-head attention (einsum + GQA index), numpy rounding instead of per-element Python `round`. Measured on SmolLM2 (16 tokens): 6.98 → 5.77 s (~17%), identical text; `compare_llama.py` PASS with the same 0.00036 diff; kernel and RoPE-equivalence tests green | `inference/gguf.py`, `tests/` |
| PERF-05 | P2 | ✅ Vectorized KV/activation cleaning and greedy sampling: `_clean_activation`/`_kv_rows` via one numpy `asarray`+`isfinite` instead of per-element Python loops (profile: ~2.5 s cumulative over 16 tokens), greedy `argmax` via numpy; the dead prefix-only `download_model_from_url` with no callers removed. Measured on SmolLM2 (32 tokens): 8.70 → 7.55 s (~13%), identical text; tests green | `inference/node.py`, `inference/sampler.py`, `app/service.py`, `tests/` |
| PERF-06 | P2 | ✅ KV omitted from session-mode responses too: the client sends `kv_accept`, the server replies `kv=[]` + `kv_len` (the KV hash stays in the response and the body remains HMAC-signed); old clients/nodes unaffected (flag optional, full KV as before without it). Measured on SmolLM2 (15 blocks, 32 tokens): 35.8 → 19.1 s (~46%), identical text; payload/session tests green | `inference/node.py`, `tests/` |
| PERF-07 | P2 | ✅ Don't hash KV in omit mode: with `kv_accept` the server sets `kv_sha256=""` and skips `canonical_json(updated_kv)` (the omit-mode client doesn't verify it; the body is HMAC-signed). Measured on SmolLM2 (15 blocks, 32 tokens): 18.6 → 13.5 s (~27%), identical text; payload/session tests green | `inference/node.py`, `tests/` |
| TEST-01 | P2 | ✅ Two-service E2E on one machine: `tests/simulate_two_services.py` — service A imports a GGUF, publishes the release (layer hashes) and layers to DHT (FakeDhtSession), service B (separate data dir, pins A's key) downloads all layers, the assembled file matches byte-for-byte, pieces verify, chat answers; scenario exits 0. Fixed along the way: `SwarmService.add` clobbering VERIFIED import pieces, `LayerInfo.offset` (layers sharing a piece overwrote each other), piece VERIFIED marking only on full byte completeness, and the stale DIST-09 quant list. Caveat: one machine/process, physical machines were not tested | `tests/`, `swarm/service.py`, `app/service.py`, `inference/node.py`, `storage/cache.py`, `core/models.py` |
| TEST-02 | P2 | ✅ Verification refresh after download: `download_from_dht`/`download_from_webseeds` recompute `entry.verification` via `_refresh_verification_after_download` once all pieces are fetched (otherwise integrity stays False from add time and R13 blocks runs despite READY status); criterion met — `Verified/integrity=True` after download in the two-service scenario plus `test_verification_refreshed_after_full_dht_download` | `app/service.py`, `tests/` |
| TEST-03 | P2 | ✅ Web-seed byte range by layer offset: `WebSeedClient.candidates()` requests `[layer.offset, +size)` instead of the whole piece span (layers sharing a piece no longer receive each other's bytes); two-service E2E `tests/simulate_webseed_services.py` (A serves the file over HTTP Range, B downloads all layers via web-seed, file matches byte-for-byte, verification refreshed) plus a range unit test; scenario wired into CI together with `simulate_two_services.py` | `swarm/webseed.py`, `tests/`, `.github/workflows/ci.yml` |
| TEST-04 | P2 | ✅ Mode-transition audit: flow #11 in `tests/simulate_process.py` drives openai/llama-server/distributed back and forth on one service (ready/not-ready release → `model_not_ready`, dead server → a clean error chunk, missing binary → `runtime_unavailable`, fake llama process, stream cancel finishing exactly once, pause/resume/seed/publish/recheck/remove); along the way, a tokenizer failure in distributed real forward becomes a clean `tokenizer_error` chunk instead of a generic stream crash (regression in `RealForwardTests`). All 11 flows green in CI on both OSes | `tests/`, `inference/adapters.py` |
| TEST-05 | P2 | ✅ Cross-process wide RPC: `tests/simulate_two_nodes.py --wide` — the same two-process scheme (primary kill → clone-down → reroute) on a hidden=64/ff=128/2-block fixture, where RPC activations exceed the old 256 limit; criterion met — exit 0 locally and in CI on both OSes (run `ed1fabe`, E2E step `completed/success` ×2) | `tests/`, `.github/workflows/ci.yml` |
| TEST-06 | P2 | ✅ SmolLM2-360M catalog verification: local first step against llama.cpp b12977 — tokenization matched, top-1 "Paris" and the top-5 set matched (prefill ~18 s); catalog status raised from "link live" to "verified locally" | `docs/MODELS.*.md` |
| TEST-07 | P2 | ✅ Qwen2.5-1.5B catalog verification: file downloaded (1.04 GiB), tokenization matched, top-1 "Paris" and top-4 matched llama.cpp b12977 (prefill ~116 s on the CPU kernel); catalog status raised to "verified locally" | `docs/MODELS.*.md` |
| TEST-08 | P2 | ✅ "Piece" mode for Qwen2.5-0.5B — negative result: a file prefix cannot work because the converter puts `output.weight` (5.9 MB) and `token_embd` (150.6 MB) at the start but `output_norm` at the very end of the file (491.396 MB); with a 256 MB prefix blocks 0–1 are local yet generation dies on the truncated `output_norm`. The limitation is documented honestly in the catalog (a sparse by-tensor mode is a possible follow-up task) | `docs/MODELS.*.md` |
| TEST-09 | P2 | ✅ Sparse piece by tensor ranges: partial URL import keeps header + embedding/output/output_norm + blocks within the limit as a sparse file (`partial_keep_ranges`, streaming with probe header parsing); on Qwen2.5-0.5B: 0.26 GB limit → 264 MiB of ranges, embedding matched byte-for-byte, distributed generation against a separate node process gave the same "Paris."; catalog updated | `storage/cache.py`, `app/service.py`, `tests/` |
| TEST-10 | P2 | ✅ Sparse piece for the remaining catalog models: SmolLM2-360M (0.09 GB limit → 89 MiB of ranges, text matched local "Paris,") and Qwen2.5-1.5B (0.45 GB limit → 449 MiB of ranges, "Paris." matched) — partial URL import + distributed generation against a separate node process; catalog updated | `docs/MODELS.*.md` |
| TEST-11 | P2 | ✅ Space limit for local files too: `import_local_model_file` accepts `max_size_gb`/`allow_partial` and makes the same sparse piece as the URL path; wizard and URL-dialog workers pass the limit and `allow_partial=True` (the foreground URL worker previously rejected over-limit files instead of going partial); regression test for local sparse import | `app/service.py`, `ui/dialogs.py`, `tests/` |
| TEST-12 | P2 | ✅ Live UI mode switching in smoke: `tests/smoke_ui.py` cycles openai → llama-server → distributed on a live window (gateway adapter type, mode hint text, input availability without a llama-server binary, real/unavailable hint for distributed) in CI on both OSes | `tests/smoke_ui.py` |
| TEST-13 | P2 | ✅ LAN-IP path of the node RPC: probe + fetch_layer over this machine's non-loopback IPv4 (closest single-host approximation of two physical machines) — the pinned-cert TLS with `check_hostname=False` works over a LAN address, bind 0.0.0.0; the test skips only when no non-loopback interface exists; locally over 192.168.x.x — probe/fetch OK; caveat: a second physical machine is still not covered | `tests/test_all.py` (LayerNodeTests) |
| TEST-14 | P2 | ✅ Model-switching stress in UI smoke: a second synthetic release, 12 `selectRow` cycles between models plus the Peers tab with the main-window timer running (ERR-11 regression: before the fix this hung in processEvents offscreen and crashed natively on the windowed backend) - smoke green twice locally | `tests/smoke_ui.py` |
| TEST-15 | P2 | ✅ Click stress in UI smoke: real mouse clicks (QTest) on table rows and details tabs — the user's windowed-backend path (soak on real data: 15 click cycles with the timer on, survives). Criterion met — smoke green twice locally and run `41716fd` (UI smoke success on both OSes, jobs API) | `tests/smoke_ui.py` |
| ERR-01 | P2 | ✅ Operational errors from a real `~/.torrai`: (1) a cancelled/failed URL import leaves a multi-GB `.part` in downloads — cleanup in `finally` (the 4.52 GB `.part` found in user data was not auto-deleted — owner's call); (2) a sparse partial entry came back UNVERIFIED instead of PARTIAL after restart (file size looks complete, so the size-based partial check missed it) — the background verification now recounts pieces by hash and restores PARTIAL on partial completeness; regression tests (cancel cleanup, restart partial) | `app/service.py`, `tests/` |
| ERR-02 | P2 | ✅ Operational errors from a real `~/.torrai`: (1) a background URL import persisted a placeholder manifest (total_size=0, no files) to the DB before downloading — after a worker failure the row stayed forever (a ghost `local/url/qwen4…` release in the DB with an empty cache): placeholders are no longer persisted, and startup purges such rows; (2) the startup load of already-downloaded releases failed on the R5 quota (17+17 repeated "Не удалось загрузить торрент… квота исчерпана" events): `reserve()` double-counted its own files (no release_id exclusion) and `add_torrent` quota-checked the full size instead of missing bytes when restoring from DB — restoring existing entries is no longer quota-gated, and `reserve` counts only missing bytes excluding its own release; regression tests (failed background import not persisted, ghost purge at startup, repeated reserve without double-count, startup under a tiny quota) — all green, full suite 293 tests | `app/service.py`, `storage/cache.py`, `tests/` |
| ERR-03 | P2 | ✅ Operational errors from a real `~/.torrai`: 184 repeats of "репликация: … не отдал слой … HTTP 404" in events — a peer advertises a layer it does not actually serve; `mark_failure` did not stop re-selection because `observe()` resurrected the peer from each fresh DHT advertisement (`alive=True`, failures reset) every replication cycle: a per-(release, layer, peer) cooldown with exponential backoff (base `replication_retry_s`, cap 3600 s) in `select_seed(purpose=replication)`/`auto_replicate`, plus deduplication of identical failure log lines in the service (600 s window); regression tests (peer cooldown after 404 with fallback to a healthy peer, bad-peer-only skips without fetching, repeated failure does not spam the log) — all green, full suite 296 tests | `inference/orchestrator.py`, `app/service.py`, `tests/` |
| ERR-04 | P2 | ✅ Operational errors from a real `~/.torrai`: 76 repeats of "R1: у слоя нет SHA-256…" in events (Dec 3–6; manifests carry hashes now, but the mechanism is alive) — the periodic `heal_incomplete` cycle logged every SHA-less layer skip on every pass in `download_from_webseeds`/`download_from_dht`/`fetch_layer`/`_replicate_layer`: a single `ApplicationService._log_once` helper (keyed deduplication with a 600 s window, the ERR-03 mechanism) for all R1 sites; regression tests (repeated heal passes over an SHA-less layer produce one log line; `_replicate_layer` likewise) — all green, full suite 298 tests | `app/service.py`, `tests/` |
| ERR-05 | P2 | ✅ Root cause of the ERR-03 replication 404s: `Orchestrator.observe()` unioned a peer's layers forever — a layer its owner dropped stayed "available" in session telemetry and kept being selected for replication (404). A probe snapshot is the node's authoritative full layer list: for `source="probe"` a non-empty list now replaces telemetry instead of unioning; per-release DHT/LAN advertisements keep the union; regression test (a probe without the layer removes it, a DHT advertisement does not wipe other layers) — green, full suite 299 tests | `inference/orchestrator.py`, `tests/` |
| ERR-06 | P2 | ✅ Dead import-wizard control: the wizard's `allow_partial` checkbox never reached the workers — `_ImportUrlWorker`, `_LocalImportWorker` and the URL dialog's background path hardcoded `allow_partial=True`, and the wizard preset was not carried into `ImportModelUrlDialog`; unchecking it was silently ignored (violates the DoD "no dead controls"). Workers now read `options["allow_partial"]` (default True for the standalone URL dialog, TEST-11), and the URL dialog's `_options()` propagates the preset value; regression tests (both workers with False/default, preset in `_options`) — all green, full suite 302 tests | `ui/dialogs.py`, `tests/` |
| ERR-07 | P2 | ✅ Dead settings (audit of all 128 `Settings` fields): `refresh_hz`, `trusted_peers`, `banned_peers` are read nowhere (no logic, UI, or tests) — removed from `Settings`; along the way `SettingsStore.load` is hardened — unknown keys from older JSON are filtered out instead of failing into a silent all-defaults rollback (`Settings(**json)` TypeError): removing/renaming fields no longer discards user settings; regression tests (load with extra keys preserves values, dead fields gone) — all green, full suite 305 tests | `core/models.py`, `app/settings_store.py`, `tests/` |
| ERR-08 | P2 | ✅ Dead localization keys (audit of all 729 RU/EN keys): `dlg.refresh` and `set.min_suffix` appear nowhere in code or tests (the other literal-"unused" keys turned out to be dynamic constructions — `modelstatus.*` f-strings and column/settings key lists); the keys are removed from both dictionaries, and `I18nTests` gains a `test_no_dead_dictionary_keys` guard (key literal or f-string prefix in `torr_ai/` sources outside i18n.py) — green, full suite 306 tests | `ui/i18n.py`, `tests/` |
| ERR-09 | P2 | ✅ Dead `ChatParams.context_policy` field (field audit: zero reads in code/tests/docs) removed; along the way `StateStore._normalize_params` is hardened — unknown keys from older session JSON are filtered before `ChatParams(**raw)` instead of a TypeError breaking session listing (same fragility as ERR-07); regression tests (old JSON with context_policy loads, field gone) — all green, full suite 308 tests; the user's live DB (a copy) loads its session under the new code | `core/models.py`, `app/state.py`, `tests/` |
| ERR-10 | P2 | Application crash (confirmed in the Windows event log): access violation 0xc0000005 in Qt6Core when selecting a model / clicking tabs, reproduced locally on real data (python.exe, same module and exception code; windowed, not offscreen). A race around the 200 ms main-window timer: `details.update()` fully rebuilt every table on each tick, a modal `QMessageBox.question` was opened from the timer on READY transitions, and exceptions from Python `lessThan`/`data` could escape into the C++ sort. Hardenings: the heavy details update is throttled (selection change or every 5th tick), model readiness is announced with a toast instead of a timer modal, `lessThan`/`data` never raise into Qt, table fills run with updates disabled, and the toast timer is bound to the host's lifetime context; regression tests (update throttling, no modal on readiness, lessThan does not raise) — all green, full suite 311 tests, UI smoke OK; empirically: before the fix the crash reproduced on the windowed backend with real data (3 AV events in the Windows log), after it 3/3 full tab-cycle runs survived (dumps only from forced process termination) | `ui/torrents_view.py`, `ui/details_panel.py`, `ui/toasts.py`, `ui/i18n.py`, `tests/` |
| ERR-11 | P2 | ✅ Crash persists after ERR-10 (confirmed in the Windows log 16:13–16:19, same offset 0x33d6ce in Qt6Core, bat launcher = current code): bisection on a real window with real data fingered the culprit — `TorrentTableModel.refresh()` emitted a bare `layoutChanged` every 200 ms from the timer; combined with selection switching in the table this crashed natively in Qt6Core (modes without the emit and without table refresh survive all 30 switches). Fix: row-set changes use `beginResetModel/endResetModel` keyed by an entry-id signature, unchanged sets use ranged `dataChanged`; regression tests (dataChanged for same set, reset on change, no layoutChanged) — all green, full suite 312 tests, UI smoke OK; empirically: crashed on switch 0 before the fix, 3/3 runs of 30 switches survived after | `ui/torrents_view.py`, `tests/` |
| ERR-12 | P2 | ✅ Frozen build fails to start ("Unhandled exception in script" in the PyInstaller dialog during 0.4.3 install verification): deferred verdicts were built as `VerificationVerdict(False, ["reason"], [])` — a list landed in `integrity`, so `ok` returned a list; `ChatView._update_availability` assigned it to `enabled` and crashed on the strict `QWidget.setEnabled(list)`. Fix: `VerificationVerdict.ok` is always bool, all deferred constructions are keyword-built (`label/signer/integrity/origin/reasons`), and chat `enabled` is coerced to bool in every mode; regression tests (ok strictly bool on the legacy construction shape, deferred verdict from add_torrent is bool) — all green, full suite 314 tests, smoke OK; the frozen build with the fix launches (title "TorrAi 0.4.3", clean install/uninstall) | `core/models.py`, `app/service.py`, `ui/chat_view.py`, `tests/` |
| ERR-13 | P2 | ✅ Program fails to start after deleting all releases (both models deleted 12.12; three launches on 13.12 die before the window, traceback reproduced via run.py): (1) the demo bootstrap in `start()` called `add_torrent(demo)` without try/except — an R5 quota error killed the whole startup; (2) the cache accumulated 4 orphaned demo files of 2.1 GB each (`models--hf_demo_*`): every "demo" click created a new random-id release with its own file, removing the entry without files left the directory behind, and `used_bytes` counts logical size — 10.5 GB against the user's 7 GB quota. Fix: the bootstrap is wrapped (startup continues without demo, error logged), `add_demo` reuses an existing demo release, and startup logs a warning about unreferenced cache directories with their total size; added `orphan_cache_dirs`/`cleanup_orphan_cache` plus a "Clean unreferenced cache" button in settings (orphans are matched by the `snapshots` parent — `models--<release>` — so live releases are never touched); regression tests (startup under a tiny quota with an empty DB does not crash, repeated add_demo returns the same release, orphan warning, cleanup removes the orphan and keeps the live release) — all green, full suite 318 tests + UI smoke; a launch on the user's live data now reaches "TorrAi готов" with no traceback | `app/service.py`, `ui/settings_view.py`, `ui/i18n.py`, `tests/` |
| ERR-14 | P1 | ✅ Crash when closing the public catalog / dialogs with background QThreads: `PublicCatalogDialog` started `_CatalogSearchWorker(QThread)`; closing the window during search left the thread running while the QThread object was destroyed with the dialog, so Qt aborted the process (`QThread: Destroyed while thread is still running`, `0xC0000409`). `ImportModelUrlDialog`/`_ImportUrlWorker` had the same risk. In addition, the UI search and the background publisher shared one `LibtorrentDhtSession` without a lock and stole each other's `dht_put_alert` via `pop_alerts()`, so publishing manifest chunk 2/3 failed while the search dialog was open. Fix: `_ThreadKeeper`/`keep_qthread_alive()` holds a QThread until `finished` and deletes it with `deleteLater`; `shutdown_qthread_workers()` cancels and waits for workers on exit; dialogs cancel the worker and disconnect signals in `done`/`closeEvent`; workers use Event cancellation, `search_public_catalog`/`search_catalog` check `cancel` between catalog slots; `LibtorrentDhtSession` serializes `put/get/add_node/stop/_drain` with an `RLock`. Regressions: subprocess test closing both dialogs while a slow worker runs (previously `-1073740791`), concurrent put/get serialization test, cancellation-between-slots test; full suite + UI smoke | `ui/dialogs.py`, `ui/torrents_view.py`, `ui/app.py`, `swarm/dht.py`, `app/service.py`, `tests/` |
| ERR-15 | P1 | ✅ Crash on repeated catalog search after worker finished: `PublicCatalogDialog.start_search()` called `isRunning()` on a stale Python wrapper after the C++ QThread had already been deleted by `finished/deleteLater` (`RuntimeError: Internal C++ object (_CatalogSearchWorker) already deleted`, reproduced on a machine without libtorrent). Fix: `_is_worker_running()` catches `RuntimeError` and clears the reference; `_on_results/_on_failed` also clear it; same guard for the URL-import dialog. Criterion: after a worker finishes/is deleted, a repeated search does not crash and starts a new worker | `torr_ai/ui/dialogs.py`, `tests/test_all.py` |
| BETA-01 | P2 | ✅ Beta 0.3.0: model catalog with direct links (`docs/MODELS.ru.md`/`MODELS.en.md`, links HEAD-verified), a plain-language "download a piece, not the whole model" pitch in README/index and proof on SmolLM2 (48 MB prefix locally + 23 blocks on a separate node process = identical text), qwen2 support (arch-prefixed metadata, NeoX RoPE, q/k/v bias; `_read_value` 100k-cap fix for >100k vocabularies), the 0.3.0 minor release cut (tag `v0.3.0`) + installer rebuild with install-launch verification (window title "TorrAi 0.3.0"; the very first launch right after install once hit an AV-scan DLL race — a relaunch of the same copy is clean) | `docs/`, `inference/gguf.py`, `storage/cache.py`, `README.md`, `tools/release.py` |

---

## 5. Interface specification (UI/UX)

### 5.1. Principles

1. **Honesty.** The user always sees what is real and what is not; there are no imitations.
2. **Reversibility.** Every long action can be stopped; deletion requires confirmation.
3. **Predictability.** The same state looks and is named the same way.
4. **Progress.** A long operation shows the stage, percentage, speed and ETA.
5. **Accessibility.** Keyboard control, readable contrast, scalable fonts.
6. **Bilingual.** RU/EN switch live; text is never clipped.

### 5.2. Information architecture

```text
Main window
├── Menu: File · Edit · View · Network · Tools · Help
├── Toolbar: Add · Import by URL · Pause · Stop · Recheck · Nodes · Settings
├── Release list (table + search + filters)
├── Details panel (tabs)
│   ├── General
│   ├── Layers
│   ├── Files
│   ├── Peers
│   ├── Trackers
│   ├── Speed
│   ├── RAM + HDD
│   ├── Inference
│   └── Orchestrator
├── Bottom panel: Chat · Statistics · Log
└── Status bar: network · speed · tokens · balance · version
```

### 5.3. Screens and states

#### Onboarding

- What TorrAi does, what data is stored and where.
- Resources: CPU, GPU/VRAM, RAM, disk, network.
- Storage folder and quota; an "Edit" button.
- Network: LAN + DHT + web-seeds (default), no manual mode selection.
- Mandatory consent; "Continue" is disabled without it.
- "More details" expands the explanation without blocking the main path.

#### Main window

- Empty state: "No releases" + "Add model".
- Loading: skeleton/progress, never a blank screen.
- Error: banner with text, code and a "Retry" button.

#### Release list

- Columns: name, status, progress, size, downloaded, uploaded, ↓/↑ speed, peers, seeds,
  rating, license, mode, updated.
- Search by name/ID, filters by status/license/mode.
- Sort by any column; layout is saved.
- Context menu: open, pause, recheck, heal, publish, delete.
- Bulk actions for selected rows.
- Badges: "partial", "quarantine", "verified", "seeding".

#### Release details

- "General": signature, hashes, infohash, license, source, action buttons.
- "Layers": virtual grid, per-layer status, copy SHA-256.
- "Files": paths, sizes, hashes, "open folder".
- "Peers": address, client, progress, speed, reputation, country (if available).
- "Trackers": URL, status, error, manual refresh.
- "Speed": ↓/↑ chart over time.
- "RAM + HDD": two progress bars, RAM volatility warning, tokens.
- "Inference": mode, model, readiness, first token, tok/s, queue.
- "Orchestrator": clones, ping, queue, load, model share, selection reason.

#### Import wizard

1. Source: file, `.torrent`, magnet, URL, Hugging Face.
2. Validation: size, quantisation, license, free space.
3. Plan: folder, pieces, layers, partial download.
4. Download: progress, speed, ETA, pause/resume, cancel, retry.
5. Verify: SHA-256, signature, report.
6. Done: "Open in chat", "Publish", "Show in list".

#### Chat

- Left column: sessions and models; search, rename, delete with confirmation. Deleting the last chat leaves an empty draft and does not create a new session.
- Centre: dialogue, streaming output, Stop, retry, edit the last message.
- Right column: parameters (Auto/manual), metrics, layer route.
- Attachments: drag&drop, preview, size limit, clear error.
- Banners: "model not ready", "real forward unavailable", "node connection lost", "stopped".
- Export `.md` and copy the answer.

#### Settings

- Groups: General, Storage, Network, Inference, Trust, API, Appearance, Advanced.
- Search across settings.
- Inline validation: path, port, URL, number, range.
- "Apply" and "Reset group"; a restart warning when needed.
- Import/export settings without secrets.

#### Orchestrator

- Live table: node, clones, disk/RAM/VRAM, ping, queue, load, model share.
- Filters by layer/node/state.
- Route explanation: why this node was chosen, why a reroute happened.
- Actions: enable/disable a node, pin, replicate a layer.

#### Statistics and log

- Statistics: downloaded/uploaded, tokens, credits, successful/failed nodes, CSV export.
- Log: levels, filter, search, copy, save, auto-scroll with pause.

### 5.4. Feedback and states

| State | Requirement |
|---|---|
| Empty | Explanation + primary action |
| Loading | Progress/skeleton, UI never freezes |
| Success | Short toast + data refresh |
| Error | What happened, why, what to do, "Retry"/"Details" |
| Offline | Clear status, local features still available |
| Quarantine | Red badge, Run disabled, reason visible |

### 5.5. Accessibility

- Full keyboard navigation, visible focus, logical Tab order.
- `accessibleName`/`accessibleDescription` for icons and tables.
- Contrast at least WCAG AA; never rely on colour alone.
- Font scaling and high DPI without clipping; a sensible minimum window size.
- Respect the system reduced-motion setting.

### 5.6. Localisation

- All strings go through `ui/i18n.py`; no literals in widgets.
- RU/EN switch without restart; the selected language is persisted.
- Plurals and number/date/size formatting via locale.
- Documentation and UI share one terminology (layer, piece, release, seeding).

### 5.7. Visual system

- Dark theme by default; light and system themes optional.
- Consistent spacing, radii, typography and icons.
- Colour tokens for success, warning, error and information.
- Charts and progress bars readable in both themes.

---

## 6. Testing and CI

### 6.1. Levels

| Level | What it checks | Command |
|---|---|---|
| Unit | models, rules, signatures, pieces, planner | `python -m unittest discover -s tests -v` |
| Integration | URL import, torrent layout, libtorrent, healing | `tests/` + a local HTTP server |
| UI smoke | window start, tabs, chat do not crash | `python tests/smoke_ui.py` |
| Simulation | end-to-end process scenarios | `$env:PYTHONPATH='.'; python tests/simulate_process.py` |
| Docs | links, fences, required files, RU/EN | `python tools/check_docs.py` |
| Static | `compileall`, undefined names, mojibake | CI |
| E2E (P2) | two nodes: import → seed → download → chat | `python tests/simulate_two_nodes.py` (distributed RPC + node loss + reroute) and `python tests/simulate_two_services.py` (two services: import → publish → DHT download → chat; physical machines not covered) |

### 6.2. Mandatory regressions

- URL import: `FileInfo`, bencode, signing order, layout, progress.
- `llama-server`: `ensure()` with a fake binary and without a path.
- No `?????` in sources or UI strings.
- Tokenizer/sampler: fixed seed, reference tokens.
- API: SSE, cancellation, error codes.

### 6.3. CI

- GitHub Actions: Windows (primary) and Linux (docs/unit where possible).
- Steps: install → compileall → docs → unit → smoke → simulation.
- pip cache; failure logs as artifacts.
- No merge on red CI.

---

## 7. Risks and mitigations

| Risk | Likelihood | Impact | Mitigation |
|---|---|---|---|
| Real weights cannot live in the repository | High | Medium | Download/import, licensed models, tiny GGUF test fixtures |
| libtorrent is unavailable on a machine | Medium | High | Simulation + explicit status, optional integration tests |
| Distributed forward is harder than it looks | High | High | Tokenizer/sampler first, llama.cpp reference, a small model |
| NAT/firewall blocks DHT/LAN | Medium | Medium | LAN fallback, web-seeds, clear errors |
| Different GPUs/quants | High | Medium | Support a subset, clear refusal, fallback |
| RPC security | Medium | High | TLS+HMAC, SHA-256, limits, no public RPC |
| UI scope creep | High | Medium | Priorities, Definition of Done, staged delivery |
| Mojibake returns | Medium | Low | Static check in CI |

---

## 8. First sprint (2 weeks)

Goal: close M0 and prepare M1.

| Day | Work | Result |
|---|---|---|
| 1–2 | FIX-01…FIX-03, FIX-05 | URL import and `llama-server` no longer crash |
| 3–4 | FIX-04 + integration test | libtorrent sees the correct layout |
| 5 | FIX-06, FIX-09 | No mojibake or undefined names |
| 6–7 | FIX-07, FIX-08 | Real layer map + regressions |
| 8–9 | MODEL-01, MODEL-04 | Import wizard and one layout |
| 10 | UI-02 (draft) | Progress/pause/cancel in the wizard |
| 11 | OPS-01, OPS-02 | CI with docs/unit/compileall |
| 12 | Update the plan and docs | Statuses, CHANGELOG, RU/EN |

Sprint exit criterion: all P0 closed, tests and CI green, the import wizard works for a
file and a URL on a real model.

---

## 9. Agent responsibilities (rule W7)

1. Read `docs/PLAN.en.md` and `docs/PLAN.md` before starting work.
2. Pick the highest-priority task; do not start P1 while P0 is open.
3. Confirm the task exists in the plan; if not, add it with an ID and criteria first.
4. Implement the task, meet the acceptance criteria, add/update tests.
5. Update the task status and, if needed, the plan in the same commit.
6. Update the RU/EN documentation (W1), including `docs/PLAN.*.md`.
7. Run `python tools/check_docs.py` and the relevant tests (W6).
8. Make an atomic `feat|fix|docs|test|refactor|chore: ... (ID)` commit and push to `origin/main` (W2/W3).
9. Never hide a failure: if blocked, set ⛔ and state the reason.
10. Do not weaken R1-R33 and never present an imitation as a real result.

---

## 10. Plan change log

| Version | Date | Change |
|---|---|---|
| 1.0 | 2026-12-09 | First version: audit, M0–M6, UI specification, W7 |
| 1.1 | 2026-12-10 | MODEL-04 ✅: unified release/torrent/`save_path` layout in `core/paths.py` + shared `build_torrent_bytes`; `ModelLayoutTests` |
| 1.2 | 2026-12-10 | MODEL-01 ✅: import wizard (URL/`.gguf`/`.torrent`/magnet), unified `import_model` validation, local-file import; `ImportSourceTests` |
| 1.3 | 2026-12-10 | MODEL-02 ✅: Hugging Face URL normalisation (`blob`/`raw` → `resolve`) in `pack/fetch.py` + validation; `ImportSourceTests` |
| 1.4 | 2026-12-10 | MODEL-03 ✅: offset/size validation in `parse_gguf_layers`, `gguf_tensor_summary` with unknown-dtype warnings; `GgufLayerMapTests` |
| 1.5 | 2026-12-10 | MODEL-05 ✅: resume after restart with per-piece checks, HEALING status, wait-for-peers restored; `PartialHealTests` |
| 1.6 | 2026-12-10 | MODEL-06 ✅: `recheck_report` (files/pieces/layers) + `layer_integrity_map`, UI report; `RecheckReportTests` |
| 1.7 | 2026-12-10 | MODEL-07 ✅: publish consent gate, license in `can_seed`, read-only fallback copies, runtime upload limit; `SeedingGateTests` |
| 1.8 | 2026-12-10 | MODEL-08 ✅: catalog dedupe by infohash, manifest.json import/export with signature gate; `CatalogDedupeTests` |
| 1.9 | 2026-12-10 | INFER-01 ✅: llama-server health check/logs/port/args, early exit with log tail; `LlamaServerRuntimeTests` |
| 1.10 | 2026-12-10 | INFER-02 ✅: clear crash/timeout errors, optional `llama_auto_restart`, `restart()`; `LlamaServerRuntimeTests` |
| 1.11 | 2026-12-10 | INFER-03 ✅: retry before first byte and `list_models()` in the OpenAI adapter; `OpenAiRetryTests` |
| 1.12 | 2026-12-10 | INFER-04 ✅: `GenerationStats.demo` + UI/API markers, demo never disguised as real; `DemoHonestyTests` |
| 1.13 | 2026-12-10 | INFER-05 ✅: streaming cancel always ends with a final chunk and metrics; `StreamingCancelTests` |
| 1.14 | 2026-12-10 | INFER-06 ✅: unified error format with codes, chat retry button, SSE errors; `UnifiedErrorTests` |
| 1.15 | 2026-12-10 | INFER-07 ✅: mmap tensor reads, strict dtype gate in `supports()`, warning on stub fallback; `GgufKernelFallbackTests` |
| 1.16 | 2026-12-10 | DIST-01 ✅: GGUF tokenizer (BPE + SentencePiece fallback, encode/decode, specials); `GgufTokenizerTests` |
| 1.17 | 2026-12-10 | DIST-02 ✅: embedding_info/embedding_vector/logits with shape checks; `GgufEmbeddingTests` |
| 1.18 | 2026-12-10 | DIST-03 ✅: sampler (temperature/top-k/top-p/repetition penalty/seed/stop); `SamplerTests` |
| 1.19 | 2026-12-10 | DIST-04 ✅: real autoregressive forward over layers (local and RPC) with token streaming, stub fallback; `RealForwardTests` |
| 1.20 | 2026-12-10 | DIST-05 ✅: owner-side session KV (LRU, window, SHA-256); `KvSessionTests` |
| 1.21 | 2026-12-10 | DIST-06 ✅: transient RPC retries with re-signing, HTTP details, cancel; `DistRpcRetryTests` |
| 1.22 | 2026-12-10 | DIST-07 🧪: independent block reference + fixed-seed determinism (no llama.cpp binary); `RealForwardTests` |
| 1.23 | 2026-12-10 | DIST-08 ✅: `real_forward_probe` + real/demo indicators in chat and details; `RealForwardProbeTests` |
| 1.24 | 2026-12-10 | OPS-01/02 ✅: full CI (Windows+Linux: docs/compileall/mojibake/F821/unit/smoke/simulation), `tools/check_mojibake.py` |
| 1.25 | 2026-12-10 | UI-01 🟨: i18n infrastructure and main window/toolbars/chat migrated to the dictionary, language switches without restart; `I18nTests` + smoke |
| 1.26 | 2026-12-10 | UI-01 🟨 (continued): statistics/orchestrator/details/theme migrated to the dictionary, size/time units follow the language; dialogs, chat and settings remain |
| 1.27 | 2026-12-10 | UI-01 🟨 (continued): all dialogs, torrent table and API/About windows migrated to the dictionary; chat body and settings remain |
| 1.28 | 2026-12-10 | UI-01 ✅: chat body and settings migrated, localisation complete (switch without restart) |
| 1.29 | 2026-12-10 | UI-10 ✅: dark/light/system theme applied without restart; `ThemeTests` + smoke |
| 1.30 | 2026-12-10 | UI-11 ✅: toasts and error centre with status-bar badge; `ToastLogTests` + smoke |
| 1.31 | 2026-12-10 | UI-03 ✅: torrent table search/filter/sort/columns/context menu; `TorrentFilterTests` + smoke |
| 1.32 | 2026-12-10 | UI-09 ✅: font scale, focus, accessible names, hotkeys, AA contrast; `ThemeTests` + smoke |
| 1.33 | 2026-12-10 | UI-06 ✅: settings search, path/URL validation, secret-free import/export; `SettingsExchangeTests` + smoke |
| 1.34 | 2026-12-10 | UI-02 ✅: download pause/resume and ETA in the import wizard; pause_cb test in `ImportSourceTests` |
| 1.35 | 2026-12-10 | UI-04 ✅: release-details actions, empty state, missing `set_entry` fix; smoke |
| 1.36 | 2026-12-10 | UI-05 ✅: chat drag&drop attachments and message edit; smoke |
| 1.37 | 2026-12-10 | UI-07 ✅: orchestrator filter, route explanation, selected-layer replication; `OrchestratorActionTests` + smoke |
| 1.38 | 2026-12-10 | UI-08 ✅: disk quota chosen in onboarding before consent; smoke |
| 1.39 | 2026-12-10 | MODEL-10 ✅: full release removal with cache/seed-view/history cleanup; `ReleaseDeleteTests` |
| 1.40 | 2026-12-10 | MODEL-09 ✅: piece/layer recommendations by model size in the import wizard; `ImportRecommendationTests` |
| 1.41 | 2026-12-10 | DIST-09 ✅: clear import refusal for unsupported quants (Q2_K/Q3_K/IQ…); test in `GgufTokenizerTests` |
| 1.42 | 2026-12-10 | UI-12/13 ✅: statistics CSV export, log filter/copy/save; `LogFilterAndCsvTests` |
| 1.43 | 2026-12-10 | UI-14 ✅: 520×340 minimum window for narrow/high-DPI screens; CI fully green (run #20) |
| 1.44 | 2026-12-10 | TRUST-02 ✅: signed credit/reputation export/import with monotonic apply; `TrustExportImportTests` |
| 1.45 | 2026-12-10 | TRUST-03 ✅: takedown list, license decision log in details; `TakedownTests` |
| 1.46 | 2026-12-10 | OPS-06 ✅: OpenAPI schema and `/openapi.json` endpoint; `OpenApiSchemaTests` |
| 1.47 | 2026-12-10 | TRUST-01 ✅: trust-boundaries section in RULES RU/EN |
| 1.48 | 2026-12-10 | OPS-03 ✅: PyInstaller portable build (onedir), verified by launching the binary |
| 1.49 | 2026-12-10 | OPS-05/DIST-10 🧪: `tools/benchmark.py` — import/forward/RPC RTT on a synthetic fixture |
| 1.50 | 2026-12-10 | INFER-08/09 ✅: GPU-offload args and attachment limits formalised by tests |
| 1.51 | 2026-12-10 | TRUST-04 ✅: CAS/catalog-consensus research in ARCHITECTURE RU/EN (append-only journal recommended) |
| 1.52 | 2026-12-10 | OPS-07 ✅: Windows installer (Inno Setup), verified by compilation |
| 1.53 | 2026-12-10 | DHT-01 ✅: append-only DHT catalog journal with union reads by seq |
| 1.54 | 2026-12-10 | DIST-07 ✅: llama.cpp b12977 comparison (token-for-token), ggml layout/SwiGLU/RoPE/final norm in the kernel, `tools/compare_llama.py` |
| 1.55 | 2026-12-10 | OPS-05 🧪: real-mode benchmark on SmolLM2-135M (matched llama.cpp); Q4_1/Q5_0/Q5_1 dequant plus fixed Q4_0, local-kernel 256 cap lifted, `parse_gguf_layers` by file offset |
| 1.56 | 2026-12-10 | DIST-10 ✅: two-process E2E (`tests/simulate_two_nodes.py`) — node loss, clone-down, reroute to the backup clone; `DistributedRerouteTests` |
| 1.57 | 2026-12-10 | OPS-08 ✅: `simulate_two_nodes.py` wired into CI (Windows step), scenario green locally |
| 1.58 | 2026-12-10 | OPS-09 ✅: two-process E2E also on Linux CI (run `ceba2b9` success on both OSes); OPS-05 🧪→✅ (real data verified) |
| 1.59 | 2026-12-10 | PERF-01 ✅: LRU dequantized-tensor cache (256M elements); SmolLM2-135M 24.9 s → 4.3 s for prefill+4 tokens |
| 1.60 | 2026-12-10 | OPS-04 ✅: `tools/release.py` (bump/cut, version sync), changelog cut as `[0.1.0] - 2026-12-10`; `ReleaseScriptTests` |
| 1.61 | 2026-12-10 | TEST-01 ✅: two-service E2E (`simulate_two_services.py`); fixes for `SwarmService.add`, `LayerInfo.offset`, piece completeness on layer download, DIST-09 quant list |
| 1.62 | 2026-12-10 | TEST-02 ✅: verification refresh after DHT/web-seed download (stale integrity no longer blocks R13) |
| 1.63 | 2026-12-10 | DIST-11 ✅: RPC activations up to 16384 and forward body up to 16 MB; distributed SmolLM2-135M works (hidden=576) |
| 1.64 | 2026-12-10 | Release 0.2.0: `tools/release.py minor` cut, versions synced (`__version__` + installer), changelog `[0.2.0] - 2026-12-10`, tag `v0.2.0` |
| 1.65 | 2026-12-10 | DIST-12 ✅: distributed SmolLM2 generation with 15 consecutive RPC layers (blk.10–24, session KV) — text matched local |
| 1.66 | 2026-12-10 | PERF-02 ✅: `benchmark.py --distributed` — RPC block range in one command; SmolLM2 15 blocks in 7.9 s, text matched |
| 1.67 | 2026-12-10 | TEST-03 ✅: web-seed Range by `layer.offset`; two-service web-seed E2E in CI (together with two-services) |
| 1.68 | 2026-12-10 | Release 0.2.1: `tools/release.py patch` (DIST-12/PERF-02/TEST-03), tag `v0.2.1`, installer rebuilt and install-verified |
| 1.69 | 2026-12-10 | DIST-13 ✅: full RPC offload of SmolLM2 (all 30 blocks, session KV) — text matched local |
| 1.70 | 2026-12-10 | OPS-10 ✅: UI smoke also on Linux CI (run `dc8c539` success on both OSes) |
| 1.71 | 2026-12-10 | OPS-11 ✅: process simulation also on Linux CI (run `d1881f1` success on both OSes); no Windows-only steps remain in CI |
| 1.72 | 2026-12-10 | PERF-03 ✅: GGUF header cache (mtime/size) and bulk numeric-array reads; header parsed once per process instead of three times |
| 1.73 | 2026-12-10 | PERF-04 ✅: vectorized RoPE/attention/rounding in the kernel; SmolLM2 16 tokens 6.98 → 5.77 s, llama.cpp comparison PASS |
| 1.74 | 2026-12-10 | TEST-04 ✅: all-mode transition audit (flow #11 in simulate_process) + clean `tokenizer_error` in distributed real forward |
| 1.75 | 2026-12-10 | DIST-14 ✅: KV no longer duplicated in RPC request bodies in session mode; SmolLM2 distributed 44.9 → 36.9 s |
| 1.76 | 2026-12-10 | TEST-05 ✅: cross-process wide RPC (hidden=64) in CI on both OSes |
| 1.77 | 2026-12-10 | BETA-01 ✅: beta 0.3.0 — direct-link model catalog, "piece" mode proven cross-process, qwen2 support, tag `v0.3.0`, installer install-verified |
| 1.78 | 2026-12-10 | TEST-06 ✅: SmolLM2-360M from the catalog compared against llama.cpp (top-1 "Paris"), catalog status updated |
| 1.79 | 2026-12-10 | TEST-07 ✅: Qwen2.5-1.5B from the catalog compared against llama.cpp (top-1 "Paris") |
| 1.80 | 2026-12-10 | TEST-08 ✅: Qwen2.5 "piece" mode via prefix does not work (output_norm at end of file) — limitation documented in the catalog |
| 1.81 | 2026-12-10 | TEST-09 ✅: sparse piece by tensor ranges (partial URL import); Qwen2.5-0.5B 264 MiB local + blocks on a node = identical text |
| 1.84 | 2026-12-10 | PERF-05 ✅: numpy KV/activation cleaning and greedy argmax; SmolLM2 32 tokens 8.70 → 7.55 s; dead `download_model_from_url` removed |
| 1.85 | 2026-12-10 | PERF-06 ✅: KV no longer returned in session-mode RPC responses (`kv_accept`/`kv_len`, backward compatible); SmolLM2 distributed 35.8 → 19.1 s |
| 1.86 | 2026-12-10 | Release 0.4.0: `tools/release.py minor` (sparse import TEST-09, local-file limits TEST-11, PERF-05/06), tag `v0.4.0`, installer rebuilt and install-verified |
| 1.87 | 2026-12-10 | PERF-07 ✅: no KV hashing in omit-mode RPC responses; SmolLM2 distributed 18.6 → 13.5 s |
| 1.88 | 2026-12-10 | TEST-12 ✅: UI smoke cycles all four modes live (adapter/hint/availability) on both OSes |
| 1.89 | 2026-12-10 | OPS-12 ✅: Linux portable build as a dedicated CI job (artifact + smoke launch), platform-conditional spec |
| 1.90 | 2026-12-10 | OPS-13 ✅: macOS portable build as a dedicated CI job (artifact + smoke launch) |
| 1.91 | 2026-12-10 | ERR-01 ✅: `.part` cleanup after cancelled URL imports; sparse partials are PARTIAL again after restart, not UNVERIFIED |
| 1.92 | 2026-12-10 | ERR-02 ✅: background URL-import placeholders are no longer persisted (ghost rows purged at startup); downloaded releases load without the quota gate, reserve counts only missing bytes |
| 1.93 | 2026-12-10 | ERR-03 ✅: per-(peer, layer) replication cooldown with exponential backoff plus failure-log deduplication — end of the "не отдал слой … 404" spam |
| 1.94 | 2026-12-10 | ERR-04 ✅: a single `_log_once` helper for R1 SHA-less layer skips — heal cycles no longer spam identical log lines |
| 1.95 | 2026-12-11 | ERR-05 ✅: probe snapshots replace layer telemetry instead of unioning — layers dropped by their owner no longer stay available for the whole session |
| 1.96 | 2026-12-11 | Release 0.4.1: `tools/release.py patch` (ERR-01…ERR-05), tag `v0.4.1`, installer rebuilt and install-launch-uninstall verified (title "TorrAi 0.4.1") |
| 1.97 | 2026-12-11 | ERR-06 ✅: the import wizard's allow_partial checkbox now works on every path (file/URL/background) instead of a hardcoded True |
| 1.98 | 2026-12-11 | TEST-13 ✅: node RPC verified over a non-loopback LAN IP (probe+fetch bypassing 127.0.0.1) |
| 1.99 | 2026-12-11 | ERR-07 ✅: dead refresh_hz/trusted_peers/banned_peers settings removed; SettingsStore filters unknown keys instead of rolling back to all-defaults |
| 2.00 | 2026-12-11 | ERR-08 ✅: dead dlg.refresh/set.min_suffix localization keys removed; tests guard the dictionary against dead keys |
| 2.01 | 2026-12-11 | ERR-09 ✅: dead ChatParams.context_policy field removed; _normalize_params filters unknown keys from older session JSON |
| 2.02 | 2026-12-11 | ERR-10 ✅: Qt6Core crash on model/tab clicks — throttled details updates, toast instead of a timer modal, lessThan/data hardening, updates-off table fills, toast timer context |
| 2.03 | 2026-12-11 | Release 0.4.2: `tools/release.py patch` (ERR-06…ERR-10, TEST-13), tag `v0.4.2`, installer rebuilt and install-launch-uninstall verified (title "TorrAi 0.4.2") |
| 2.04 | 2026-12-11 | ERR-11 ✅: the real crash culprit — a bare layoutChanged every 200 ms; model refresh moved to signature-based reset/dataChanged |
| 2.05 | 2026-12-11 | TEST-14 ✅: UI smoke stress-switches models and the Peers tab with the timer running (ERR-11 regression) |
| 2.06 | 2026-12-11 | ERR-12 ✅: VerificationVerdict.ok is always bool; deferred verdicts are keyword-built; chat no longer crashes on setEnabled in the frozen build |
| 2.07 | 2026-12-11 | Release 0.4.3: `tools/release.py patch` (ERR-11, ERR-12, TEST-14), tag `v0.4.3`, installer rebuilt and install-launch-uninstall verified (title "TorrAi 0.4.3") |
| 2.08 | 2026-12-12 | OPS-14 ✅: Windows portable build as a dedicated CI job (artifact + smoke launch of the frozen exe) |
| 2.09 | 2026-12-12 | TEST-15 ✅: mouse-click model-switching stress in smoke (QTest, user path) |
| 2.10 | 2026-12-13 | ERR-13 ✅: startup no longer dies on the demo bootstrap when the quota is exhausted; add_demo reuses the demo release; startup warns about cache orphans |
| 2.11 | 2026-12-13 | ERR-13 ✅ (UI): "Clean unreferenced cache" button in settings; orphans matched by `models--<release>` so live releases are never touched |
| 2.12 | 2026-12-14 | DEMO-01 ✅: demo mode fully removed (adapter, settings, release, media, fallbacks, API field); `inference_mode` defaults to `distributed`, legacy `"demo"` migrates; old stats rows are filtered. CHAT-01 ✅: deleting the last chat no longer recreates one — the draft is saved only on the first message or explicit "New chat" |
| 2.13 | 2026-12-17 | PUB-01 ✅: public release catalog in DHT (BEP44 slots + compressed signed-manifest chunks), service search/import with signature verification and key pinning, "🌐 Network catalog" UI, external-address startup warning; unit/E2E/smoke green |
| 2.14 | 2026-12-17 | PUB-02 ✅: PUB-01 verified over real libtorrent DHT (3 loopback sessions, publish→search→fetch); put returns False for `num_success=0`; catalog slot is not published unless all manifest chunks succeed |
| 2.15 | 2026-12-17 | ERR-14 ✅: closing dialogs with a background QThread no longer aborts the process (keeper until `finished` + worker cancellation + wait on exit); `LibtorrentDhtSession` serializes put/get with an `RLock` so catalog search cannot steal publication alerts |
| 2.16 | 2026-12-18 | OPS-15 🟨: real-DHT publish on Ubuntu no longer returns False on the first `num_success=0` — `put()` retries until the deadline and the test uses loopback timeouts; waiting for green CI |
| 2.17 | 2026-12-18 | OPS-15 ✅: Ubuntu failure root cause found — libtorrent's DOS blocker banned the shared loopback IP above 5 packets/s; `put()` retries every 2 s, the real-DHT test is green on Ubuntu and Windows (run `27b399d`), diagnostics removed |
| 2.18 | 2026-12-18 | Release 0.5.0: `tools/release.py minor` (public catalog PUB-01/02, demo removal DEMO-01, ERR-14, CHAT-01, OPS-15), versions in `__version__`/installer synced, changelog cut as `[0.5.0]` |
| 2.19 | 2026-12-19 | ERR-15 ✅: public catalog dialog no longer crashes on repeated search after the C++ QThread worker was deleted (`RuntimeError: Internal C++ object already deleted`); stale reference is cleared and a subprocess regression is added |
| 2.20 | 2026-12-19 | PUB-04 ✅: public DHT IP is auto-detected (HTTPS with fallback); Settings adds a Detect button; manual address takes priority |
| 2.21 | 2026-12-20 | PUB-05 ✅: best-effort UPnP auto port mapping for public DHT TCP/UDP ports; portable/exe build collects native libtorrent files |
| 1.82 | 2026-12-10 | TEST-10 ✅: sparse piece proven for SmolLM2-360M and Qwen2.5-1.5B (cross-process, text matched local) |
| 1.83 | 2026-12-10 | TEST-11 ✅: space limit works for local files too (sparse); wizard/URL workers pass `allow_partial` |

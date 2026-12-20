# TorrAi — detailed documentation (EN)

> 🌐 **Language / Язык:** **English** · [Русский](README.ru.md) · [Short overview](../README.md) · [Architecture](ARCHITECTURE.en.md) · [Rules R1–R33](RULES.en.md) · [Development plan](PLAN.en.md)

TorrAi is torrent-style distributed storage and execution of local AI models. The interface
follows uTorrent: a release list, peer table, a map of "pieces" (here: model layers), speeds,
quota, seeding, trust and a separate streaming chat tab.

## Contents

- [Quick start](#quick-start)
- [First launch and hybrid network](#first-launch-and-hybrid-network)
- [Simple start](#simple-start)
- [RAM + HDD, healing and tokens](#ram--hdd-healing-and-tokens)
- [Integrity checks (R1/R5/R6)](#integrity-checks-r1r5r6)
- [Security and storage](#security-and-storage)
- [Model + agent bundle](#model--agent-bundle)
- [Resources, GPU and queues](#resources-gpu-and-queues)
- [What works today](#what-works-today)
- [Connecting a real model](#connecting-a-real-model)
- [Chat adaptation to model modalities](#chat-adaptation-to-model-modalities)
- [Layer nodes, DHT, reputation and credits](#layer-nodes-dht-reputation-and-credits)
- [Architecture](#architecture)
- [What affects performance](#what-affects-performance)
- [Limitations of the current version](#limitations-of-the-current-version)
- [Development plan](PLAN.en.md)

## Quick start

```powershell
python -m pip install -r requirements.txt
python run.py
```

Alternative on Windows: `run.bat`.

Tests:

```powershell
python -m unittest discover -s tests -v          # unit + integration tests
python tests/smoke_ui.py                         # headless UI smoke test
$env:PYTHONPATH='.'; python tests/simulate_process.py  # end-to-end simulation
```

The end-to-end simulation covers a real chat on a tiny GGUF, an OpenAI-compatible chat, adding/seeding/publishing
a release, bundles, an agent fetched by URL, downloading layers over DHT, the download and
generation queues, and incomplete-download healing.

The first launch creates `~/.torrai`:

- `models/` — sparse model files (HF-like layout `models--<id>/snapshots/`);
- `torrents/`, `seeds/` (hardlink view used for seeding), `quarantine/`;
- `trust/dev_key.key` — local Ed25519 catalog key;
- `catalog.json`, `state/torrai.sqlite3`, `settings.json`.

An empty release list is the normal state: add a model via **+ Add** (URL, file, `.torrent` or
magnet). There are no automatic releases or imitations at startup. Chat also starts empty:
deleting the last chat does not recreate one, and a session is saved only after the first message
or an explicit **New chat**. Answers come only from a real model: local forward, distributed
layers, or an external OpenAI-compatible server; if the model or a layer is unavailable, chat
shows an explicit error.

## First launch and hybrid network

Before the engine starts, TorrAi shows a compact **Welcome** window. It briefly explains that the
app uses CPU/GPU/VRAM/RAM, disk space for verified layers and the network for download and seeding;
**More details** opens the full text about load, data storage, RAM volatility and security. The
**Continue** button stays disabled until the mandatory consent checkbox is ticked; **Exit** quits
without starting the engine.

Network modes are not chosen on first launch. The default is one hybrid mode, **"LAN + Internet
(DHT/peers/web-seeds)"** (`hybrid_network`): the app searches the local network, the public DHT and
web-seeds at the same time, switches between available sources and rebuilds the route when a node
fails or degrades (R16). Consent is saved in `~/.torrai/settings.json` (`onboarding_accepted`), so
the window does not appear on every start.

## Simple start

The **Settings** tab works in automatic mode by default: the model directory, speed, memory and
context size, and the mode are chosen from free disk space and RAM. Usually pressing **Save
settings** is enough. **Restore auto settings** resets everything to the recommended values, and
**Advanced settings** opens expert parameters (ports, keys, R12/R20–R33 flags) only when needed.
A choice made in the simple form is preserved while advanced settings are open —
the old value in an advanced field does not overwrite it. Separate HDD/SSD folders/quotas,
GPU/VRAM and queue limits are also hidden under advanced settings, keeping the simple mode short.

Chat becomes active only after the model is 100% downloaded in distributed mode. The chat
model picker lists every release, including downloading and partial models, with progress in
percent: such a model can be selected, but the input field and send button stay disabled until the
download is complete and verified, and chat shows the reason. In llama-server mode you need a path
to the server binary; in local API mode you need an address and model name. These modes do not
depend on torrent release progress. While the required model is not available, the input field and
send button are disabled and chat explains the reason and the next step. A real text answer comes from a connected OpenAI-compatible server (for example Ollama/LM Studio), from llama-server mode with a configured `llama-server` path and a local GGUF, or from distributed mode with real forward. If layers or weights are unavailable, an explicit error (`real_forward_unavailable` and similar codes) is returned instead of an answer — there are no imitations or stubs.

Chat generation parameters use a compact table ("name · Auto · control · value"): temperature, diversity (Top-P), answer length, context memory, and seed each have an **Auto** checkbox. Auto is enabled by default — the slider is hidden and the value is calculated and applied automatically (temperature 0.7, Top-P 0.9, answer length up to 512 tokens depending on context, context chosen from RAM and the resource profile, random seed). Each parameter's description lives in its tooltip; clear **Auto** to reveal the slider and set it manually.

If a saved manifest was once corrupted by a local priority mutation (causing
`R13: model without a verified signature` after restart), the app restores the signed copy from
the local catalog at startup. Piece priorities no longer modify the signed manifest, so the error
does not recur.

## RAM + HDD, healing and tokens

The **RAM + HDD** tab in the release card shows the verified-layer cycle in two steps:

1. **Download within the RAM budget** — verified layers on disk (`local/total`, bytes and percent).
   A layer reaches the cache only after a SHA-256 check against the signed manifest (R1); unverified
   bytes are neither stored nor served.
2. **Load into RAM/VRAM** — how many verified layers are already warm in memory (`warm/local`).
   Until the model is started with Run, the second bar stays at zero: layers rest on HDD and are
   ready to load.

The **"Ready OK"** status appears when all layers are verified, the HDD copy is confirmed and the
model is loaded into RAM/VRAM; chat and launch are then available without downloading again. A
nearby warning explains that RAM is volatile and clears on shutdown/reboot, while the verified HDD
copy persists, so layers are reloaded from disk instead of being downloaded again. The **?** button
explains both steps and the status. The same help is available for the layer route, clones/load,
healing and the security block in settings.

**Healing** (**🩹 Heal** on the Torrents tab) lists incomplete models plus layers already visible on
the network. The table shows readiness, missing pieces, local and network layers, sources, priority
and token counters; **Heal selected** / **Heal all** tries web-seed/BEP19, DHT and LAN clones. The
**"Requested from network (tokens)"** and **"Served to network (tokens)"** counters appear in the
status bar, orchestrator summary, chat metrics, statistics and the heal window. The first counts
calls to remote layers, the second counts requests your node served for other participants; both
grow during distributed inference and layer seeding.

## Integrity checks (R1/R5/R6)

When a `.torrent` is imported, its piece hashes (SHA-1) go into the signed manifest. The
**Recheck** button compares available pieces against those hashes; not-yet-downloaded pieces are
not treated as corrupted. The manifest now has `FileInfo.sha256` and `piece_hashes`. The
**Publish** action does **not** download the model: it only publishes an already verified
release, filling missing file and layer hashes from the verified local cache, and re-signs the
manifest. For incomplete models use **🩹 Heal** — it opens a separate window with all models that
have unverified pieces and resumes downloading from available sources. Network layer download
without a SHA-256 in the signed manifest is disabled by default (`require_layer_sha256`): for
models without such hashes use `.torrent` + libtorrent, which verifies pieces itself. Hardlink
seeding is created only after a full check and license check; manifest file paths cannot escape
the release directory. See [RULES.md](RULES.md) for details.

**Public release catalog (PUB-01).** The **Publish** action also registers the signed manifest
in the public DHT catalog: 8 BEP44 slots (up to 4 entries per slot, TTL 1 hour) plus the
gzip-compressed manifest stored as HMAC-signed chunks. On another machine open
**🌐 Network catalog** on the Torrents tab: TorrAi queries the slots, lists releases, and after
you confirm the publisher key imports the manifest, verifies its Ed25519 signature, pins the
key (R3) and tries to download layers over DHT. Forged or stale catalog entries are rejected.
The catalog entry appears only after every manifest chunk has been published; when no DHT nodes
are available, publication is reported as failed.
For the machines to see each other over the Internet you need: the same `mesh_secret` (network
secret), public DHT enabled (`layer_node_dht`), an external address/domain in **External host** (`layer_node_host`) — or leave it empty so TorrAi can auto-detect the public IP — and forwarded TCP node port (`layer_node_port`, default 6883) and UDP DHT
port (`layer_node_dht_port`, default 6884). On startup TorrAi also tries to open these ports automatically via UPnP (when the router supports it); if UPnP is unavailable/CGNAT, manual forwarding is still required. If a local IP is advertised with no external host,
startup logs a warning. Without port forwarding the catalog entry may be found, but layer
downloads from the home node over the Internet will not work; use web-seeds or
`.torrent`/magnet as well. The search dialog can be closed at any time: its background worker is
cancelled and kept alive until it finishes safely, and accesses to the libtorrent DHT session are
serialized so a search cannot interfere with background catalog publication.

## Security and storage

The full security description is available from the **?** button in simple settings and in the
**"Security and storage (R1–R33)"** group in advanced settings:

- **Integrity (R1/R2/R4).** Pieces are checked by SHA-1 from `.torrent` and SHA-256 from the signed
  manifest; bundle files, layers and components use SHA-256. Unverified bytes go to quarantine,
  never enter the working cache and are never served, and the Run button stays disabled. A network
  layer without a SHA-256 in the manifest is rejected by default (`require_layer_sha256`).
- **Signatures (R3/R12/R25–R30).** Manifests and node announcements are signed with Ed25519; the
  catalog key lives in `~/.torrai/trust/dev_key.key`, and publishing requires explicit consent.
  `node_id` can be a self-certified derivative of the public key, and reputation observers are
  pinned by HEX keys. `Verified` means verified integrity/provenance, not "safe to run": the launch
  decision remains with the user.
- **Quotas and disk (R5–R7).** A global quota, separate HDD/SSD quotas, a per-release limit and a
  download queue apply. Writes stay inside the sandbox directory; seeding uses a hardlink/read-only
  view and is allowed only after a full check.
- **Node channel (R9).** Remote-layer RPC is protected by HMAC-SHA256 (timestamp + nonce against
  replay) and TLS with a certificate derived from the network secret; the node port is not exposed
  without explicitly enabling the public DHT.
- **Privacy (R10/R11/R14/R18).** Remote nodes receive activations only; prompts do not go into the
  catalog or telemetry. The KV cache stays on the range owner within one generation, the layer plan
  is fixed per request, and a network-RTT budget plus a remote-hop limit apply.
- **Reputation, credits and vouchers (R12/R20–R33).** Observer votes are accepted by signature with
  pinned keys, a ban list, quorum, challenge TTL, PoW and confirmed service. R31–R33 add signed
  vouchers, DHT checkpoints and provider receipts; balances and receipts are verified by signature,
  not by trust. The full normative rule list is in [RULES.en.md](RULES.en.md).

## Model + agent bundle

The **📦 Build bundle** button on the releases tab assembles a signed local release from a GGUF
model and an agent source directory. The packer:

- copies the model into `model/` and the code into `agent/`;
- skips `.git`, `__pycache__`, `.env`, private keys (`*.key`, `*.pem`) and temporary files;
- computes SHA-256 for every file, piece and component, plus piece SHA-1 for `.torrent`;
- stores `kind="bundle"`, the torrent infohash and a `components` list with versions and hashes;
- generates a `.torrent` with all bundle files so libtorrent can really seed it, not only simulate;
- signs the manifest and adds the bundle to the local catalog.

After assembly a bundle can be rechecked, seeded and published with the same buttons as a model.
Signature checks and `verify_release()` also compare component SHA-256, so replacing `agent/` or
`model/` does not pass as a valid bundle. Agent code is distributed as data only: TorrAi does not
run it automatically and does not add it to autostart.

An agent may be provided not only as a local directory but also as a `zip`/`tar`/`tar.gz` URL. A
URL is accepted only over `http(s)` and only with a mandatory archive SHA-256; the archive is
downloaded to the cache, hash-checked and unpacked without absolute paths, `..`, symlinks or zip
bombs. Provenance (`source_url`, `archive_sha256`) goes into the signed manifest.

### Startup and torrent verification

Saved torrents are no longer verified synchronously in the UI thread on startup: the window opens immediately while SHA-256 verification runs in the background. Partial releases stay in the `partial` state and do not block startup; once peers appear, completion resumes automatically. Progress and piece state are not stored separately in the database, so at startup they are rebuilt from the signed manifest and the verified files: a fully downloaded local release becomes `ready` after background verification with 100% and all pieces `verified`, and chat works again without re-downloading.

### Simplified model import by URL

The **🔗 By link** button in the Torrents section opens a simple flow: provide an HTTP(S) link to a
`.gguf`, a name and a disk-space limit (GB). You can download with a progress bar or click
**Download in background** — the dialog closes and the release appears in the torrent list with a
downloading status. TorrAi checks the limit/quota, automatically builds a signed manifest/torrent,
verifies pieces and, if enabled, publishes the release. If the allocated limit is smaller than the
model size, TorrAi reads the full stream to compute hashes for a complete manifest but keeps only
the allocated part on disk; the release gets a `partial` status and waits for other seeds to
complete it (after publish/magnet). For background partial imports, the release is automatically
put on hold and resumes completion when a peer/seed appears. When the local copy becomes fully verified, TorrAi offers to
open chat.

## Resources, GPU and queues

- **Disk (R5):** advanced settings let you choose a shared cache directory or separate HDD/SSD
  folders with their own quotas and a per-release limit. Quota checks account for already used
  space; a folder change applies after restart. The "Clean unreferenced cache" button in the
  "Disk and download queue" block removes model directories that are not in the list (they consume
  quota but are not visible in the UI), reclaiming space without manual folder deletion.
- **GPU:** with NVIDIA present, the app detects GPUs and VRAM via `nvidia-smi` and picks the
  number of GPU layers automatically. You can set the device, `-ngl`, VRAM budget and tensor
  split explicitly; managed llama-server flags are replaced and other arguments are preserved.
- **Download queue:** no more than the configured number of torrents download at once; the rest
  are shown as queued. Priority 0–9 changes by double-clicking the Priority column; equal
  priorities use FIFO, manual pause is not lifted automatically, and priorities persist across
  restarts.
- **Generation queue:** shared by chat and API, priority 0–9 with FIFO inside equal priority,
  limits for all requests and per session, cancellation of a waiting request via Stop, and a cap
  on concurrent RPCs per layer node. Queue state is exposed in `/v1/status`
  (`generation_queue`); request priority is a chat parameter.
- The logical orchestrator snapshot (layer clones, disk/RAM readiness, per-peer model
  completeness, ping/RTT/bandwidth, load, queues, routes, quotas, tokens, events) is exposed in
  `/v1/status` and `GET /v1/orchestrator/state`, and in the UI "Orchestrator" tab. Tables sort
  numerically, and bandwidth is shown in bytes/s after conversion from Mbit/s.
- **Heal incomplete downloads:** the **🩹 Heal** button on the Torrents tab opens a window with
  all models that have unverified pieces and layers already visible on the network. The table
  shows readiness, missing pieces, layers, status, priority, available sources and tokens;
  **Heal selected** / **Heal all** resumes downloading and tries Web-seed/BEP19, DHT and LAN
  clones in order. Network layers are accepted only with a SHA-256 from the signed manifest (R1).

## What works today

| Subsystem | State |
|---|---|
| uTorrent-like UI | onboarding with mandatory consent, toolbar, 13-column table, bottom tabs Overview / Layers / Files / Peers / Trackers / Speed / RAM + HDD / Inference, status bar with network and tokens, log |
| Add torrent | magnet/name/size/layers/piece dialog + manifest signing |
| Model + agent bundle | `kind=bundle` packer: model + code in one signed release, SHA-256 of files/pieces/components, seeding and publishing |
| Storage | quota (global, HDD/SSD and per model including used space), sparse allocation, hardlink seeding, GGUF v3 parser (tensor offsets → layers) |
| Trust | Ed25519 (PyNaCl) + SHA-256, quarantine verdict, `Verified` ≠ `safe to run`, publish only with consent |
| Swarm | `libtorrent 2.1` when a `.torrent` exists, otherwise built-in simulation; DHT/peers/speeds/seeding; web-seeds for cold start, including BEP19 `url-list` from `.torrent` (HTTP Range per file or layer URL templates, accepted only by manifest SHA-256) |
| Layer nodes | LAN multicast **and** public DHT (BEP44 mutable items): node catalog under a separate salt, record versions and per-node shards, lookup by layer; announcements under network-secret and `node_id` keys plus a compatible per-release record. A separate public release catalog for publishing (PUB-01): signed BEP44 slots (8×4, TTL 3600 s) and compressed chunks of the signed manifest, search/import with Ed25519 signature verification and publisher-key pinning. Layers are really downloaded from DHT nodes over signed RPC with SHA-256 verification, catalog cache 30 s, R7 order (critical layers first). Announcements are signed with HMAC-SHA256, DHT records with an Ed25519 key from the same secret. TLS over the HMAC channel with a certificate derived from the network secret; replay protection and SHA-256 checks against the manifest (R1/R9/R12) |
| Distributed RPC | `distributed` mode: activations are computed by local layers and remote nodes over signed `POST /v1/forward` via TLS; the node response is checked by signature and hash, the route comes from the planner |
| GGUF kernel | GGUF v3 tensor loader (F32/F16/BF16/Q4_0/Q4_1/Q5_0/Q5_1/Q8_0, K-quants Q4_K/Q5_K/Q6_K including Q4_K_M/Q5_K_M/Q6_K) and a real RMSNorm → attention (RoPE + GQA) → SwiGLU block; enabled automatically when a node has a real `.gguf`, otherwise a deterministic stub runs |
| KV cache | the layer owner receives KV in the request and returns the updated sliding window; format `{"k": [...], "v": [...]}` with legacy list KV for compatibility, separate K/V are SHA-256 checked and live only inside one generation (R14) |
| Planner | critical path + rarest-first, route grouping by node, piece priority R7, Run gate R8, automatic GPU layer selection by VRAM; clone choice by RTT, bandwidth, queue, load, reputation and per-peer model completeness |
| Orchestrator | clones on disk/in RAM/VRAM, demand-driven hot layers, load spreading across clones, replication of overloaded layers, token counters and automatic R16 rerouting |
| Queues | downloads: active limit, manual priority 0–9, auto-pause separate from user pause; generation: priority/FIFO, limits for all requests and per session, cancel waiting requests, RPC semaphore per node |
| Chat | three columns (sessions/models · dialog · parameters and metrics), streaming, Stop, SQLite history, `.md` export, delete via **🗑 Delete** or the session context menu (with confirmation, generation stop and history cleanup); the last session opens at startup instead of creating a new one; automatic model capability detection and adaptive attachment/generation buttons |
| Reliability | a watcher interrupts generation if a layer node disappears (R16); auto-unload after idle (R19); startup failures (R13/R4) and Stop always finish generation even if an adapter sends no final chunk — chat never stays in "Generating…" |
| Reputation and seeding | SQLite accounting of node successes/failures, latency and served bytes; reputation influences node selection; signed Ed25519 attestations carry observations between machines (freshness, no self-attestation, bounded weight); R12 trust policy is fail-closed by default: third-party scores count only from pinned observers, with a ban list, HEX pins of independent local keys, a source limit, optional majority quorum, and R20 Sybil protection via challenge-response with a minimum confirmed service. R21 binds a vote to release/layer by SHA-256 from the signed manifest; R22 checks source uniqueness against the DHT/LAN catalog; R23 confirms real byte exchange for that release/layer; R24 adds proof of work for observer identity; R25 signs node announcements with an independent Ed25519 key checked against pins; R26 derives self-certified `node_id` from the pubkey; R27 checks `node_id`/key consistency in the DHT catalog; R28 uses slot pointers to reduce node loss during publish races; R29 replaces local service accounting with a portable signed receipt; R30 accepts self-certified `node_id` instead of a manual HEX pin; R31 adds signed credit vouchers with a monotonic sequence and replay protection; R32 publishes the last voucher number in DHT for provider checks; R33 adds a signed provider receipt for an accepted voucher and records number conflicts. Legacy `mesh_secret` signatures remain only in `secret` mode; seeding earns credits, remote reads/RPC spend them, and requests are rejected at zero balance |
| Local API | `http://127.0.0.1:8080/v1` — `/v1/models`, `/v1/status` (including `generation_queue`), `/v1/chat/completions` with SSE and a `priority` parameter, `/v1/images/generations`, `/v1/audio/speech`; model modalities are returned in `/v1/models` and `/v1/status` |

## Connecting a real model

**Option A — llama.cpp / Ollama / another OpenAI-compatible server.**
Settings → mode `openai`, `Base URL` (for example `http://127.0.0.1:8080/v1` for llama-server or
`http://127.0.0.1:11434/v1` for Ollama), model name. Do not point `Base URL` at TorrAi's own API
on port 8080 — that creates a loop, now blocked with a clear message. If the model is "asleep"
and the first token arrives after 30 seconds, increase **Runtime timeout** in advanced settings
(default 300 s); the old timeout was tied to the remote-layer timeout and produced
`runtime error: timed out`.

**Option B — the app launches llama-server.**
Mode `llama-server`, provide the binary path and arguments.

**Option C — distributed prototype.** Mode `distributed` (default): the planner assigns local and
remote layers; local layers run on the real GGUF kernel, remote layers go through signed RPC to
discovered nodes. The real kernel runs for F32/F16/BF16/Q4_0/Q4_1/Q5_0/Q5_1/Q8_0 and K-quants
Q4_K/Q5_K/Q6_K with separate K/V; unsupported types (Q2_K/Q3_K/IQ/TQ) and unavailable layers return
an explicit error instead of an imitation answer.

## Chat adaptation to model modalities

Chat detects model capabilities itself: it requests `input_modalities` / `output_modalities`
from an OpenAI-compatible server via `GET /v1/models`, parses explicit manifest/description
fields and name heuristics (`llava`, `whisper`, `dall-e`, `tts`, `flux`, `gpt-4o`, etc.). Depending
on the result, only applicable buttons appear: **🖼 Image**, **🎵 Audio**, **📎 File**, and tasks
such as **Draw**, **Speak**, **Transcribe**. Attachments and generated images/audio are shown in
the dialog, saved to `~/.torrai/chat_media`, and included in SQLite history and `.md` export.

If a model does not declare modalities, capabilities can be fixed manually: **Settings →
Inference → Model capabilities** (`auto`, `text`, `vision`, `audio`, `multimodal`, `imagegen`,
`audiogen`, `all`). The same place sets a separate **Generation model** (for
`/v1/images/generations` and `/v1/audio/speech`) and the attachment size limit.

For OpenAI-compatible chat, attachments are sent as standard content parts: `image_url` with a
data URL and `input_audio` with base64; dialog history is sent with the current request. Images
and audio are produced only by a model or server that declares such modalities; without them the
corresponding buttons are hidden and the request returns an explicit error.

Real weights are not included in the repository. Models are added by import (URL, file,
`.torrent` or magnet); synthetic manifests and demo releases no longer exist. Tests use their own
tiny GGUF fixtures.

The **🌐 Layer nodes** button on the main toolbar shows discovered nodes (including ones found via
DHT), their reputation and source, lets you verify a signature, run a test layer computation and
enable/disable your own node. Network secret, external address, ports and bootstrap nodes are set
in Settings. Public publishing is enabled by the **public DHT (BEP44)** flag; if DHT is unavailable
the app keeps working over LAN. Credit accounting and the initial balance are configured there
too; the balance is visible in the nodes dialog and in `/v1/status`. The **⇄ Reputation** button
starts an exchange of signed observations (background gossip is enabled by the **signed reputation
gossip** flag); **🛡 Verify observer**, **★ Pin observer** and **⛔ Block observer** manage the
R12/R20 lists directly from the node list. The trust mode (`pinned`/`secret`/`off`), lists, HEX
keys, source limit, quorum and R20 Sybil settings are in Settings. There you can enable the R21
release/layer vote binding requirement, the R22 known-catalog-node requirement, the minimum
release/layer service volume (R23, in MB), the **signed service receipt (R29)** flag, observer PoW
difficulty (R24, 0–16 bits), the **signed node announcements (R25)** flag, the **node ID from
pubkey (R26)** flag and an allowed-releases list. For R25 the announcement key must be pinned in
the HEX key list as `node_id=HEX`; without pins, announcements are not accepted. R26 checks that
`node_id` equals `n-` + the first 16 hex chars of SHA-256(pubkey) instead of a separate pin, and
does not require a pin list if R25 is off; the same flag enables R27: DHT catalog records are
rejected when their `pubkey` does not match `node_id`. The **DHT catalog slots (R28)** flag enables
pointer records in 16 slots and reads all slots during lookup. The **signed credit vouchers (R31)**
flag makes the client sign an Ed25519 permission to spend with a limit, sequence number and
self-certified `node_id`; the provider rejects a request without a voucher, with a wrong address,
expired or already accepted. The **voucher checkpoint in DHT (R32)** flag additionally publishes
the last voucher number under the payer's key; the provider requires the voucher number and
signature hash to match the checkpoint, so an expired voucher does not pass on another machine
either. The **provider spend receipts (R33)** flag makes the provider sign a receipt for every
accepted voucher; the client verifies and stores it in SQLite, and when two different receipts for
one payer number appear, subsequent vouchers are rejected. Enabled R26/R30 also allow signed
votes, challenges and R29 receipts without a manual HEX pin if `node_id` is derived from the
observer's pubkey. The **⇩ DHT** button downloads critical layers from DHT nodes over signed RPC;
**⬇ Web-seed/BEP19** downloads missing layers from HTTP(S) sources in settings, the manifest or
the `url-list` of an imported `.torrent`. A `.torrent` path can be specified directly in the **Add
model torrent** dialog: TorrAi reads the infohash, sizes, files and BEP19 seeds, stores the torrent
in `~/.torrai/torrents`, and connects web-seeds both in libtorrent and in the layer downloader.

## Architecture

See the detailed Mermaid diagrams in [ARCHITECTURE.en.md](ARCHITECTURE.en.md).

```
torr_ai/
  core/       data models, EventBus, rules R1–R19
  trust/      signatures, hashes, verdicts, reputation, R12 trust policy, signed gossip
  storage/    quota, sparse files, hardlinks, GGUF parser
  swarm/      libtorrent backend + simulation + LAN discovery + BEP44 DHT node catalog
  inference/  layer planner, HMAC layer node, adapters, chat gateway, OpenAI API
  app/        SQLite state, settings, catalog, orchestrator
  ui/         main window, table, details, chat, settings, statistics
```

Threads: swarm and generation run in background threads; in Qt, signals reach the UI through
bridges (`EventBus` → `Signal`); tables update at 5 Hz and the layer grid is virtualized by row.

## What affects performance

- **Disk:** NVMe, 10–15% free space, 8–16 MB pieces for multi-GB GGUF, sparse writes, hardlinks
  for seeding (no copying).
- **Download:** web-seeds for cold start and layer healing from DHT nodes (critical first),
  40–100 peers, pipeline 16–32 requests, endgame, upload limit ≈ 85% of the channel.
- **Inference:** 1 GbE minimum (10 GbE preferred), RTT < 2–5 ms, Q4_K_M/Q5, local VRAM layers,
  asynchronous pipeline, KV on the range owner. `first token` and `tok/s` metrics are visible in
  chat.
- **UI:** batched updates at 5–10 Hz, no synchronous I/O on the UI thread.

## Limitations of the current version

This is a working end-to-end prototype, not a production P2P network. In particular:

- the GGUF kernel decodes F32/F16/BF16/Q4_0/Q4_1/Q5_0/Q5_1/Q8_0 and K-quants Q4_K/Q5_K/Q6_K (including
  Q4_K_M/Q5_K_M/Q6_K files); Q2_K/Q3_K, IQ and TQ types are not supported yet — they keep using
  `layer_transform_with_kv`;
- attention supports RoPE (interleaved, as llama.cpp computes it on GGUF data), GQA and separate
  K/V (if `attn_v.weight` exists in GGUF); FFN is true SwiGLU and the final RMSNorm precedes the
  LM head. The llama-architecture math is verified token-for-token against a llama.cpp b12977
  binary (`tools/compare_llama.py`), but the block is still simplified: flat activations without
  llama.cpp graph batching;
- discovery works simultaneously over LAN (multicast) and public DHT (BEP44 mutable items): the
  node catalog lives under the salt `torr-ai-dir-v1:<release>`, per-node records under keys
  derived from the network secret and `node_id`, and one shared per-release record remains for old
  clients. TTL is 300 s, republication every 180 s. The catalog is updated read-modify-write;
  libtorrent 2.1 has no CAS, so under truly simultaneous publication the index may temporarily
  lose a node until the next republish. Record versions and per-node shards let a reader restore a
  node if it is known from LAN; with R26/R27 the catalog additionally rejects records where
  `node_id` is not derived from `pubkey`, but this does not replace CAS or provide full consensus.
  With R28 the publisher also writes a pointer into one of 16 slots and the reader queries all
  slots and shards, so a publish race loses a node only on a collision in one slot, not in the
  whole index;
- web-seeds download layers via HTTP Range or URL templates and always verify the manifest
  SHA-256; BEP19 `url-list` is read from `.torrent` and used by both libtorrent and the layer
  loader; WebTorrent/WebRTC signaling is unavailable in libtorrent 2.1, so browser WebRTC peers are
  not supported; releases without ready verified files are not served by web-seeds;
- credits are local accounting for one user, without consensus or cross-machine double-spend
  protection. R31 adds a payer-signed permission with a limit and monotonic number, so the same
  voucher cannot be presented twice to the same node, but different nodes still do not see each
  other's spending. R32 publishes the last voucher number in DHT and checks it at the provider,
  reducing the risk of reuse on another machine, but without CAS in BEP44 it is not atomic and
  does not replace global consensus. R33 adds a signed provider receipt and records a conflict
  between two receipts for one number, but the conflict is discovered only after both receipts
  become visible to one node. Reputation is carried by signed observations, but it is gossip with
  bounded weight, not Byzantine consensus: by default third-party scores do not count until an
  observer is pinned. A node signs observations with an independent local Ed25519 key from
  `~/.torrai/trust/observer_key.key` (not derivable from `mesh_secret`); the pubkey is published in
  `/v1/node/info` and must be explicitly pinned as `node_id=HEX`. Legacy attestations from
  `mesh_secret` are accepted only in `secret` mode and their impact is capped at ±3. This is still
  gossip, not a standalone PKI with a global root of trust. The R20 challenge proves control of a
  key and confirmed service, but not identity uniqueness; R21 compares a layer hash with the signed
  manifest but does not prove that this observer served that release; with R22 an observer must be
  announced in the DHT/LAN catalog of that release and must not use one key from different
  addresses, but it does not prevent creating many independent keys; R23 checks only locally
  accounted byte exchange with that observer for that release/layer (`-1` means the whole
  release), so it does not prove service to other nodes and does not protect against accounting
  tampering on the machine itself; R29 adds a portable receipt signed by the byte receiver, but it
  requires a pinned key or a self-certified R26 ID and does not prove identity uniqueness; R24
  raises the cost of a new identity via PoW in challenge-response, but does not provide global
  uniqueness: one physical node can compute many keys, paying for each; R25 protects node
  announcements with an independent Ed25519 signature over the network HMAC, but when enabled it
  requires secure distribution of `node_id=HEX` pins — a local policy, not a global PKI; R26 makes
  `node_id` self-certifying (`n-` + 16 hex of SHA-256(pubkey)), so an identifier cannot be swapped
  inside a signed announcement, but one physical node can still create many different keys;
- TLS over HMAC is enabled by default; it can be disabled by clearing the **TLS over the node
  HMAC channel** flag in settings (for example, for plain HTTP debugging);
- license moderation and the takedown catalog are only checks for explicit NC/gated labels in
  `core/rules.py`;
- the public release catalog (PUB-01) lives in BEP44 slots with a 1-hour TTL and is republished
  in the background; concurrent writes to one slot may temporarily overwrite an entry (no CAS in
  libtorrent 2.1); for cross-Internet visibility both machines need the same `mesh_secret`, public
  DHT, an external host (`layer_node_host`) and forwarded TCP/UDP node ports — otherwise the
  catalog entry may be found, but layers cannot be downloaded from the home node.

Vote binding to a release and layer hash from the signed manifest (R21), source checking against
the DHT/LAN catalog with key-reuse control (R22), and confirmation of a vote by real byte exchange
for that release/layer (R23) are implemented. R24 adds a computational fee for observer identity
via PoW; R25 binds a node announcement to a signed independent key verified against pins; R26 makes
the node identifier a self-certifying derivative of the pubkey; R27 checks that correspondence in
the DHT catalog; R28 spreads catalog pointers across slots and reduces publish-race loss without
CAS; R29 replaces local service accounting with a portable signed recipient receipt; R30 lets such
a vote and receipt be confirmed by a self-certified `node_id` without a manual pin; R31 requires a
signed credit spend permission with replay protection; R32 publishes the last voucher number in DHT
for provider verification; R33 issues a signed receipt for an accepted voucher and records number
conflicts. Full cryptographic node uniqueness without a global PKI/consensus remains an open
problem. Full catalog consensus requires CAS/a new BEP44 version and is not implemented in
libtorrent 2.1 yet.

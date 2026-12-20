# TorrAi architecture (EN)

> 🌐 **Language / Язык:** **English** · [Русский](ARCHITECTURE.ru.md) · [Short overview](../README.md) · [Detailed guide](README.en.md) · [Rules R1–R33](RULES.en.md)

This document describes the major components, data flows and trust boundaries. The diagrams use
Mermaid and render on GitHub without extra plugins.

## 1. System components

```mermaid
flowchart TB
    subgraph Clients["Clients"]
        USER["User"]
        EXT["External OpenAI client"]
    end

    subgraph UI["UI and API"]
        QT["PySide6 UI<br/>Torrents · Chat · Statistics · Settings"]
        API["Local API<br/>/v1/models · /v1/chat/completions · /v1/status"]
    end

    subgraph APP["ApplicationService — orchestrator"]
        ORCH["Catalog · settings · SQLite"]
        GW["ChatGateway<br/>sessions · streaming · queue"]
        PLAN["Layer planner<br/>R7 · R8"]
        RT["RuntimeManager<br/>openai · llama-server · distributed"]
    end

    subgraph TRUST["Trust"]
        SIGN["Ed25519 signatures<br/>SHA-256 · quarantine"]
        REP["Reputation · credits<br/>R12 · R20–R33"]
    end

    subgraph STORAGE["Storage"]
        ST["StorageManager<br/>sparse · quotas · hardlink"]
        GGUF["GGUF v3<br/>parser and kernel"]
    end

    subgraph SWARM["Swarm"]
        LT["libtorrent / simulation"]
        WS["Web-seeds · BEP19"]
        DHT["DHT BEP44 · LAN multicast"]
    end

    subgraph NODES["Layer nodes"]
        LNS["LayerNodeServer<br/>TLS + HMAC + SHA-256"]
        RLC["RemoteLayerClient"]
    end

    subgraph EXTNET["External systems"]
        PEERS["Peers and trackers"]
        DHTNET["Public DHT"]
        HTTP["HTTP(S) web-seeds"]
        LLM["llama-server / Ollama / OpenAI"]
    end

    USER --> QT
    EXT --> API
    QT --> ORCH
    API --> GW
    ORCH --> GW
    ORCH --> ST
    ORCH --> SIGN
    ORCH --> LT
    ORCH --> DHT
    GW --> PLAN
    GW --> RT
    GW --> REP
    PLAN --> RLC
    RT --> LLM
    RLC --> LNS
    LT --> PEERS
    WS --> HTTP
    DHT --> DHTNET
    LT --> ST
    WS --> ST
    ST --> GGUF
    LNS --> GGUF
    SIGN --> ST
```

### Key responsibilities

| Component | Responsibility | Main files |
|---|---|---|
| `UI` | onboarding, window, release table, details (including RAM + HDD), chat, settings, statistics, rules | `torr_ai/ui/*` |
| `ApplicationService` | wires subsystems, catalog, settings, SQLite, background jobs | `torr_ai/app/service.py` |
| `SwarmService` | download/seeding, download queue, priorities, seeding | `torr_ai/swarm/service.py` |
| `ChatGateway` | sessions, streaming, cancellation, generation queue, metrics | `torr_ai/inference/gateway.py` |
| `Planner` | critical layers, rarest-first, local/remote route, ping/queue/load/memory cost | `torr_ai/inference/planner.py` |
| `Orchestrator` | Clone telemetry, replication target, seed selection, R16 reroute, observation snapshot | `torr_ai/inference/orchestrator.py` |
| `Trust` | signatures, hashes, verdicts, reputation, credits, R12/R20–R33 | `torr_ai/trust/*` |
| `Storage` | quotas, sparse files, hardlink seeding, GGUF | `torr_ai/storage/*` |
| `Swarm` | libtorrent/simulation, DHT, web-seeds, LAN discovery | `torr_ai/swarm/*` |
| `Layer nodes` | node publish/lookup, layer RPC, KV, TLS+HMAC | `torr_ai/inference/node.py`, `torr_ai/swarm/dht.py` |
| `Local API` | OpenAI-compatible endpoints | `torr_ai/inference/api.py` |

## 2. Release lifecycle

```mermaid
sequenceDiagram
    autonumber
    actor U as User
    participant APP as ApplicationService
    participant TR as Trust
    participant SW as Swarm
    participant ST as Storage

    U->>APP: Add .torrent / magnet / bundle
    APP->>TR: Verify manifest signature
    TR-->>APP: Verdict R1/R2
    APP->>ST: Allocate sparse file, check quota R5
    APP->>SW: Enqueue download R6/R7
    SW->>ST: Write pieces and verify SHA-256/SHA-1
    U->>APP: "Recheck"
    APP->>TR: Compare available pieces with signed hashes
    TR-->>APP: Ready R1/R6
    APP->>ST: Create hardlink seeding view
    APP-->>U: Ready to run R13 and publish
```

Order matters: the network is never the source of truth. Pieces are accepted only after checking
against the signed manifest, and seeding/publishing happens only after a full check.

## 2.1. Logical torrent-layer orchestrator

`LayerOrchestrator` observes clone catalog for every layer: which nodes keep a layer on disk, which have it warm in RAM/VRAM, clone ping/queue/load, and how many live copies exist in the swarm. It:

- computes replication target `layer_replication_target..max_target` and prioritizes rare/critical layers, demand-driven hot layers (`hot_layer_demand_threshold`) and overloaded clones (`hot_layer_load_threshold`) without confusing demand decay with system-clock precision;
- selects seeds by minimum cost `ping + queue + load + cold disk + incomplete-model penalty` minus a bandwidth bonus, spreading load across equal clones (`seed_usage_penalty_ms`) and preferring RAM/VRAM;
- tracks per-peer model completeness (`release_totals`, `release_shares`, `release_memory_shares`) from `/v1/node/info`, so a peer holding half the layers is not equal to a full copy;
- builds inference routes with minimum total cost, preferring long local segments of already downloaded models;
- checks `route_ping_budget_ms` against pure network RTT while queue/load/cold-disk penalties stay in `total_cost_ms`;
- reroutes on clone failure or ping degradation above threshold while preserving working segments;
- resets the failure counter and refreshes latency after a successful RPC (`mark_success`), while `observe` applies an EMA to `latency_ms`;
- matches telemetry by exact `host:port` instead of merging nodes on the same host, and throttles replication per release;
- exposes telemetry snapshot (clones, disk/RAM, model completeness, ping/RTT/bandwidth, load, queues, routes, quotas, tokens, events) in `/v1/status`, `GET /v1/orchestrator/state`, and the UI "Orchestrator" tab.

Key settings: `max_hop_latency_ms`, `route_ping_budget_ms`, `route_transition_ms`, `queue_wait_ms`, `load_penalty_ms`, `cold_layer_penalty_ms`, `incomplete_model_penalty_ms`, `bandwidth_bonus_ms`, `reference_bandwidth_mbps`, `seed_usage_penalty_ms`, `hot_layer_demand_threshold`, `hot_layer_load_threshold`, `prefer_local_ping_ms`, `layer_replication_target`, `layer_replication_max_target`, `auto_replicate_layers`, `replication_interval_s`, `orchestrator_interval_s`, `ping_probe_timeout_ms`, `hybrid_network`.

### 2.2. Onboarding, RAM + HDD and token counters

Before `service.start()` the UI shows `WelcomeDialog` when `onboarding_accepted` is absent. The dialog blocks continuation without consent; accepting it stores `onboarding_accepted`, `hybrid_network`, `remote_nodes_allowed`, `discovery_enabled`, `layer_node_dht` and `webseeds_enabled`, then the engine starts. There is no manual LAN/Internet choice: `network_mode` in `ApplicationService` always reports the hybrid mode, while sources and the R16 route are selected automatically.

The "RAM + HDD" tab uses `model_completeness()` and `local_ready_layers()`: the first bar covers verified layers on HDD, the second covers layers loaded into RAM/VRAM, and "Ready OK" requires a full check, `runtime_loaded` and matching warm/local counts. `token_counters()` combines `RemoteLayerClient.requested_tokens` (forward RPC to remote layers) and `LayerNodeServer.telemetry().served_tokens` (forward RPC served by your node); the values appear in the status bar, orchestrator summary, chat, statistics and heal window. Node telemetry reports `bandwidth_mbps` in Mbit/s and the UI converts it to bytes/s.

### 2.3. Public release catalog (PUB-01)

After consent and signing, `ApplicationService.publish_release()` hands the manifest to `DhtLayerDiscovery.publish_catalog()`. The catalog lives in the public DHT (BEP44) separately from the layer-node catalog:

- 8 BEP44 slots (`torr-ai-release-catalog-v1:<slot>`, up to 4 entries each, TTL 3600 s) hold HMAC-signed `mesh_secret` release metadata (name, size, layer count, license, infohash, publisher key, chunk count and SHA-256 of the compressed manifest);
- the signed manifest itself is gzip-compressed and split into HMAC-signed chunks (560 bytes, up to 64) under the salt `torr-ai-release-manifest-v1:<release>:<index>` to fit the BEP44 value limit;
- `search_catalog()` queries all slots and verifies the HMAC, the Ed25519 DHT record signature and freshness; `fetch_catalog_manifest()` reassembles chunks, verifies SHA-256 and gzip, and `import_catalog_release()` verifies the manifest's own Ed25519 signature, pins the publisher key in `pinned_public_keys` (R3) and rejects duplicates by release_id/infohash. Slot or chunk tampering without the network secret is discarded;
- the **🌐 Network catalog** UI button (`PublicCatalogDialog` in `ui/dialogs.py`) starts a background search, shows a release table and, after confirmation of the publisher key, imports the release and attempts `download_from_dht()`;
- `start()` tries to auto-detect a public IP via HTTPS when public DHT is on and `layer_node_host` is empty; if detection fails it warns that a local/private advertised address is unreachable from the Internet, so an external IP/hostname and forwarded TCP node/UDP DHT ports are required; additionally TorrAi best-effort tries to map TCP/UDP ports via UPnP IGD and logs the result (manual forwarding is still needed without UPnP/with CGNAT);
- a publication is considered successful only when the DHT transport reports at least one remote node accepted each record (`dht_put_alert.num_success > 0`); a zero count is not success, and `LibtorrentDhtSession.put()` retries until the deadline (OPS-15). Retries are limited to one get+put cycle per 2 seconds: each BEP44 publish sends get+put to every node, and libtorrent's built-in DOS blocker bans an IP above 5 packets/s for 300 seconds (on Ubuntu three loopback sessions share one IP and stopped replying). The catalog slot is not written until every manifest chunk has been accepted. Verified over the real libtorrent DHT (`RealDhtCatalogTests`: three loopback sessions, publish→search→fetch of a multi-chunk signed manifest), while physical port forwarding between two machines still requires manual verification.
- the UI catalog search (`_CatalogSearchWorker`) is cancelled when the dialog closes and is held by `_ThreadKeeper` until `finished`, while `LibtorrentDhtSession` serializes `put/get/add_node/stop/_drain` with an `RLock`: the background publisher and search cannot steal each other's alerts via `pop_alerts()`. The same QThread lifetime rules apply to URL and local imports (ERR-14).

Limitation: slot and chunk records have no CAS (BEP44 read-modify-write), so concurrent publications to the same slot may overwrite an entry until it is republished; the 1-hour TTL relies on periodic republication (the background loop does this). Cross-Internet visibility depends on NAT/firewall and the same `mesh_secret` on both machines.

## 3. Inference path

```mermaid
sequenceDiagram
    autonumber
    participant C as Chat / API
    participant G as ChatGateway
    participant P as Planner
    participant L as Local layers
    participant R as Remote node
    participant K as Owner KV cache

    C->>G: prompt + priority
    G->>P: build_plan()
    P-->>G: local/remote + route
    G->>L: forward local layers
    L->>K: read and update KV
    G->>R: POST /v1/forward (TLS + HMAC + voucher)
    R->>K: KV for the layer range
    R-->>G: activations + KV + signature
    G->>G: verify SHA-256 R1/R9
    G-->>C: SSE chunks · Stop · metrics
```

- The planner chooses local and remote layers; the route is grouped by node.
- The KV cache lives on the owner of the layer range and is not transferred wholesale.
- A remote response is checked by signature and hash; if a node disappears, generation is
  interrupted (R16).
- `Stop` cancels generation in the runtime even if the adapter sends no final chunk (R15).

## 4. Module map

```mermaid
flowchart LR
    subgraph core["core"]
        MODELS["models.py<br/>Manifest · LayerInfo · Settings"]
        RULES["rules.py<br/>R1–R19"]
        EVENTS["events.py<br/>EventBus"]
        AUTO["autoconfig.py"]
        MULTI["multimodal.py"]
        PATHS["paths.py · pieces.py"]
    end

    subgraph app["app"]
        SERVICE["service.py"]
        STATE["state.py"]
        CATALOG["catalog.py"]
        SETTINGS["settings_store.py"]
    end

    subgraph swarm["swarm"]
        BACKEND["backend.py"]
        SERVICE2["service.py"]
        BEP19["bep19.py"]
        WEBSEED["webseed.py"]
        DISCOVERY["discovery.py"]
        DHT["dht.py"]
    end

    subgraph inference["inference"]
        ADAPTERS["adapters.py"]
        GATEWAY["gateway.py"]
        PLANNER["planner.py"]
        NODE["node.py"]
        GGUF["gguf.py"]
        API["api.py"]
        SCHED["scheduler.py"]
        TLS["tls.py"]
    end

    subgraph trust["trust"]
        SIGNING["signing.py"]
        REPUTATION["reputation.py"]
        CREDITS["credits.py"]
        OBSERVER["observer_key.py"]
    end

    subgraph storage["storage"]
        CACHE["cache.py"]
    end

    subgraph pack["pack"]
        BUNDLE["bundle.py"]
        FETCH["fetch.py"]
    end

    SERVICE --> STATE
    SERVICE --> CATALOG
    SERVICE --> SETTINGS
    SERVICE --> SERVICE2
    SERVICE --> DISCOVERY
    SERVICE --> DHT
    SERVICE --> GATEWAY
    SERVICE --> NODE
    SERVICE --> CACHE
    SERVICE --> SIGNING
    SERVICE --> BUNDLE
    GATEWAY --> ADAPTERS
    GATEWAY --> PLANNER
    GATEWAY --> SCHED
    GATEWAY --> STATE
    PLANNER --> RULES
    NODE --> SIGNING
    NODE --> REPUTATION
    NODE --> CREDITS
    NODE --> GGUF
    SERVICE2 --> BACKEND
    SERVICE2 --> BEP19
    BACKEND --> WEBSEED
    DHT --> DISCOVERY
    BUNDLE --> FETCH
    SIGNING --> MODELS
    RULES --> MODELS
```

## 5. Threads and storage

- **Threads:** swarm and generation run in background threads; Qt receives signals through
  bridges (`EventBus` → `Signal`). Tables update at 5 Hz and the layer grid is virtualized.
- **Data:** `~/.torrai/models`, `torrents`, `seeds`, `quarantine`, `trust`, `catalog.json`,
  `state/torrai.sqlite3`, `settings.json`, `chat_media`.
- **Secrets:** `trust/dev_key.key` is the catalog key; `trust/observer_key.key` is the independent
  observer key; `mesh_secret` is set in settings and is not stored in the repository.
- **Network:** libtorrent when a `.torrent` exists, otherwise simulation; DHT and LAN discovery run
  in parallel; web-seeds are used for cold start and healing.

## 6. Trust boundaries

```mermaid
flowchart LR
    MANIFEST["Signed manifest<br/>Ed25519 + SHA-256"] --> VERIFY["Verify R1/R2/R4"]
    VERIFY --> QUARANTINE["Quarantine<br/>before verification"]
    VERIFY --> CACHE["Working cache"]
    CACHE --> SEED["Seeding R6"]
    CACHE --> RUN["Run R8/R13"]
    RUN --> RPC["Remote RPC<br/>TLS + HMAC R9"]
    RPC --> HASH["Layer SHA-256 check R1"]
    HASH --> GEN["Generation R14–R16"]
    REP["Reputation and credits<br/>R12/R20–R33"] --> RPC
    REP --> SEED
```

No network response reaches the working cache without a hash and signature check. Reputation and
credits influence node selection but never replace cryptographic verification.

## 6.1. CAS/catalog-consensus research (TRUST-04)

The current DHT catalog updates read-modify-write: read the index, merge
your own record, write it back. libtorrent 2.1 has no CAS for BEP44 mutable
items, so simultaneous publishes by two nodes can drop one record until the
next republication (partially mitigated by R28 slots and personal shards).

Options for a future prototype:

| Option | Idea | Pros | Cons/risks |
|---|---|---|---|
| Append-only DHT journal | Each publish is a separate record under `H(release, seq)`; readers union them and pick max seq | No write races; works on existing BEP44 | Key growth; needs compaction/signature binding |
| CRDT over DHT | Catalog state as a grow-only set with monotonic counters, commutative merge | Natural convergence without a coordinator | Node removal needs tombstones |
| CAS in a newer BEP44 / DHT replacement | Atomic compare-and-swap on the catalog record | Strong index consistency | Absent in libtorrent 2.1; transport-dependent |
| External HTTP catalog | Signed index on a trusted host with ETag/versions | Simple atomicity | Centralisation, conflicts with the P2P goal |

Recommended next prototype step: an **append-only journal** (lowest transport
risk): records publish under monotonic seq values, readers deterministically
pick the freshest signed record and ignore stale/unsigned ones; R28 slots stay
as sharding on top of the journal. Full Byzantine catalog consensus is out of
prototype scope (see "Trust boundaries" in RULES): bounded-weight gossip
already covers the observed threats without assuming a global PKI.

## 7. Related documents

- [Detailed guide](README.en.md)
- [Rules R1–R33](RULES.en.md)
- [Русская версия](ARCHITECTURE.ru.md)

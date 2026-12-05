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

### Added

- Logical torrent-layer orchestrator (`LayerOrchestrator`): per-layer clone catalog,
  disk vs RAM/VRAM readiness, live ping/queue/load telemetry, replication targets and
  rare-layer prioritization.
- Cost-aware `build_plan()`: minimum total ping/cost routing, completeness and hop
  limits, R16-compatible rerouting, and KV-cache preservation.
- Signed node telemetry and `POST /v1/ping`; only verified local layers are advertised.
- `GET /v1/orchestrator/state` and an orchestrator summary in `/v1/status`.
- UI "Orchestrator" tab with clones, storage state, live pings, seed/route reasons,
  queues, speeds, quotas and reroute events.
- `tests/simulate_process.py` coverage for add/download, clone equalization,
  nearest-route selection, rerouting and completeness-driven routing.

### Changed

- `route_ping_budget_ms` is checked against pure network RTT (`route_ping_ms`);
  queue/load/cold-disk penalties remain in `total_cost_ms`.
- Gateway reroutes in place through `InferencePlan.apply_routing()`, and
  `DistributedAdapter` resolves `plan.remote_node(index)` dynamically during generation.

### Fixed

- Telemetry and liveness match the exact `host:port` instead of merging nodes that
  share a host.
- Replication only counts and selects alive clones and is throttled per release, so one
  greedy release cannot block replication of other incomplete models.
- Missing-layer readiness and dead-clone filtering in seed/route selection.

### Documentation

- RU/EN architecture and README updates for orchestrator routing, telemetry, the
  network-ping budget split and exact-address matching.

<!-- Replace [Unreleased] with a version heading (e.g. [0.2.0] - 2026-12-05) when tagging. -->

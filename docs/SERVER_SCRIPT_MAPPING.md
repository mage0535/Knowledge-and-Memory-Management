# KMM Server Script Mapping

Last reviewed: 2026-12-22

## Covered by repository-managed KMM (`configs/managed_scripts.txt`)

- `book_cache_manager.py`
- `book_to_skill.py`
- `install_rclone_drives.sh`
- `kmm_cli.py` (consolidates `analyze`, `book-index`, `distill`, `fetch`, `gbrain-compact`, `gbrain-orphans`, `gray-validate`, `parse`, `recall`, `shadow-compare`)
- `kmm_e2e_smoke.py`
- `kmm_health_check.py`
- `kmm_mcp_proxy.py`
- `knowledge_discovery.py`
- `nightly_maintenance.py`
- `onedrive_bidirectional_sync.sh`
- `sensenova_dispatcher.py`
- `sensitive_scan.py`
- `verify_plugin.sh`

## Belongs to sidecar or broader server operations, not KMM

- `session_to_gbrain.py`
- `memory_governance_rebuild.py`
- `memory_guardian.py`
- `memory_maintenance_cycle.py`
- `tiered_context_injector.py`
- `archive_sessions.py`
- `alert_queue.py`
- `alert_webhook_receiver.py`
- `metrics_dashboard.py`
- `openmetrics_exporter.py`

## Private business or channel operations that should stay outside KMM

- channel publishing scripts
- registration scripts
- market/trading scripts
- social distribution scripts
- unrelated automation helpers under the server agent script directory

## Notes

This document is intentionally coarse-grained.
Detailed cutover evidence should be appended to `docs/CONTINUOUS_DEVELOPMENT.md`.

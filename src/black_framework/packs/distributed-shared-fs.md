# Domain Rule Pack: Distributed & Shared-Filesystem Coordination (`distributed-shared-fs`)

> **Activated by `scoring.json` tags:** `concurrency`, `shared-network-fs`, `file-system-untrusted`

## 1. Core Invariants
1. **Never Trust Cross-Host Client Wall Clocks for Sub-Minute Lock Expiry:** Client laptops on SMB/NAS shares frequently exhibit `> 10s` NTP clock skew. Evaluating lock staleness via `time.time() - lock.acquiredAtEpochMs > 10_000` will break active locks held by peers. Use either:
   - **Local Monotonic Progression Observation:** Observe whether the lock file's heartbeat counter / fencing token fails to advance across $K$ consecutive local `time.monotonic()` intervals (`>= ttl + guardband`), OR
   - **Active Server-Time Write Probe:** Write a temporary probe file in the shared directory and read its `st_mtime_ns` to measure storage-server-relative time (bypassing passive SMB client `DirectoryCacheLifetime` attribute caching).
2. **Bounded Windows/SMB Atomic Rename Retry:** On Windows and SMB shares, `os.replace(tmp, target)` and `os.Read` can transiently fail with `PermissionError` (`WinError 5` Access Denied / `WinError 32` Sharing Violation) when Windows Defender, Search Indexer, or a peer reader holds a brief handle. Wrap all atomic file swaps (`atomic_write_json`, `atomic_read_json`, mutex release) in a bounded retry-with-jitter helper (e.g., 8 attempts, `5ms..80ms` exponential backoff + random jitter) before raising.
3. **Single-Writer Embedded Database Serialization (`SQLite WAL`, `LanceDB`, `DuckDB`):** Partitioning input `item_ids` across collaborative peers does **not** make concurrent multi-host network writes to embedded single-writer storage engines safe over SMB/CIFS. Collaborative workers must either:
   - Write per-batch staged artifacts (`.claims/artifacts/{batch_id}.json`) and serialize index commits inside the distributed mutex / elected single writer, OR
   - Open shared SQLite databases in read-only mode (`?mode=ro`) for `Consumer` nodes and guard all mutating transactions with the cross-node mutex + `PRAGMA busy_timeout = 5000`.
4. **Tombstone & Claim Compaction (Anti-IOPS Storm):** Never accumulate thousands of individual JSON claim/lock files in a flat shared directory. Compact committed/expired batch claims into a single per-service ledger file periodically.


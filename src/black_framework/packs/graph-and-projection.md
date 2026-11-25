# Domain Rule Pack: Graph Iteration & Projection Hydration (`graph-and-projection`)

> **Activated by `scoring.json` tags:** `graph-temporal`, `projection-hydration`

## 1. Core Invariants
1. **Temporal & Filter Predicate Completeness:** Graph traversals and query engines accepting time-windows (`as_of_date`, `valid_from`/`valid_to`) or scope filters must apply those predicates across **all** traversed edges and entities possessing temporal/filter attributes. Unfiltered iteration over bounded temporal data is an Architectural Violation.
2. **Dual-Representation Hierarchy Unification:** Whenever a domain expresses parent-child hierarchy via both explicit graph edges (`PARENT_OF` / `CONTAINS`) and entity foreign-key attributes (`parent_id`), projection and traversal engines must union both sources deterministically.
3. **Post-Hydration Projection Rebuild & Cache Eviction:** Hydrating or merging a secondary store (sidecar, federated import, or staged batch) that mutates primary repository state **MUST** atomically trigger a projection rebuild and invalidate derived caches (keyed on source `st_mtime_ns` + `schema_version`).


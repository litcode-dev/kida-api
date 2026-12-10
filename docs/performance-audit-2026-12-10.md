# API performance fixes — 10 December 2026

The follow-up fixes address the seven findings previously deferred by the first audit. Existing response payloads remain compatible; lightweight stem-pack listings and loop cursor pagination are optional query modes. All changes remain uncommitted on `perf-audit/2026-12-10`.

## Fixed in the follow-up

| Finding | Priority | Change | Source | Verification |
|---|---|---|---|---|
| R1: synchronous broker I/O in async requests | P1 | All 42 request/service `.delay()` call sites now await an enqueue helper that publishes in a worker thread. Ordering, arguments and publication errors still reach the original caller. Broker connect/socket timeouts and publish retries are bounded. | [app/tasks/dispatch.py:6](/Users/litecode/Documents/Projects/Python/kida-api/app/tasks/dispatch.py:6), [app/tasks/celery_app.py:26](/Users/litecode/Documents/Projects/Python/kida-api/app/tasks/celery_app.py:26) | Broker-stall regression proves the event loop can continue while publication waits; exception propagation is covered. Existing auth, upload, request and payment tests exercise the changed callers. |
| R2: catalogue-wide Python analytics loading | P2 | Producer analytics now performs SQL summary aggregates and page-restricted activity joins, using two statements per catalogue. Only page rows reach Python; full summary totals and independent pagination remain intact. Pages are limited to 100 items. | [app/services/producer_analytics_service.py:40](/Users/litecode/Documents/Projects/Python/kida-api/app/services/producer_analytics_service.py:40), [app/schemas/producer_analytics.py:16](/Users/litecode/Documents/Projects/Python/kida-api/app/schemas/producer_analytics.py:16) | Existing date-window, producer-isolation, earnings and download tests pass. Regressions verify bounded response construction, six total statements, omitted waveform/AES columns and no full ORM catalogue loaded into the identity map. |
| R3: cache stampedes and stale lease owners | P2 | Cache waiters reacquire an expired/released lease instead of bypassing it. Unique ownership tokens protect publication and release through atomic Lua scripts. Redis I/O, fetch time and wait time are bounded. | [app/services/cache_service.py:78](/Users/litecode/Documents/Projects/Python/kida-api/app/services/cache_service.py:78), [app/services/redis_service.py:18](/Users/litecode/Documents/Projects/Python/kida-api/app/services/redis_service.py:18) | Unit and real Redis checks cover slow fills, expired/crashed owners, successor locks, cancellation, fetch failure and timeouts. Thirty concurrent requests with a fill slower than the old fallback window performed one fetch. |
| R4: catalogue scans, ranking and deep pages | P2 | Most-liked ordering uses a grouped count join instead of a per-candidate correlated count. A migration adds ready-catalogue ordering, substring-search, tag and producer-order indexes. Optional `after` pagination uses sort-aware seek predicates. | [app/services/loop_service.py:176](/Users/litecode/Documents/Projects/Python/kida-api/app/services/loop_service.py:176), [app/routers/loops.py:84](/Users/litecode/Documents/Projects/Python/kida-api/app/routers/loops.py:84), [alembic/versions/w8f3a4b5c6d7_catalogue_query_indexes.py](/Users/litecode/Documents/Projects/Python/kida-api/alembic/versions/w8f3a4b5c6d7_catalogue_query_indexes.py) | PostgreSQL EXPLAIN checks on synthetic data confirm ordering/trigram index use. Cursor tests cover all sorts, ties, arranged/unarranged boundaries, time-signature relevance, unchanged response shape and invalid requests. A deep cursor returns the expected next IDs using the ready index. |
| R5: preview connection churn and resource retention | P2 | Previews borrow a bounded HTTP pool for the API lifespan. Each response closes on completion, cancellation, upstream errors and header-send failure. Cookies are excluded from shared storage requests. Preview handlers finish their read transaction before opening the storage stream. | [app/utils/object_stream.py:21](/Users/litecode/Documents/Projects/Python/kida-api/app/utils/object_stream.py:21), [app/routers/loops.py:125](/Users/litecode/Documents/Projects/Python/kida-api/app/routers/loops.py:125), [app/routers/drones.py:122](/Users/litecode/Documents/Projects/Python/kida-api/app/routers/drones.py:122) | Streaming tests verify pool reuse, response cleanup, missing-object behavior, cookie isolation, failed response headers and release of the database transaction before storage access. |
| R6: database locks held during push HTTP calls | P2 | Saved pushes acquire a short persisted claim, commit, deliver without a DB checkout, and conditionally finalize. Active claims prevent competing sends and edits/deletes. Failed sends release the claim; abandoned claims expire. Direct push endpoints also finish read transactions before HTTP delivery. | [app/services/push_broadcast_service.py:221](/Users/litecode/Documents/Projects/Python/kida-api/app/services/push_broadcast_service.py:221), [app/routers/push_notifications.py:113](/Users/litecode/Documents/Projects/Python/kida-api/app/routers/push_notifications.py:113), [app/services/onesignal_service.py:24](/Users/litecode/Documents/Projects/Python/kida-api/app/services/onesignal_service.py:24) | Tests assert that no transaction is held during provider calls, competing sends/edits are rejected, failed delivery can be retried, and stable delivery keys are scoped to a saved broadcast and its request payload. |
| R7: full nested stem graphs and unbounded signing tasks | P2 | `include_details=false` returns catalogue metadata without child loading or signing. Full responses use an ordered fixed-worker mapper; at most eight preview jobs are scheduled at once per request. | [app/routers/stem_packs.py:95](/Users/litecode/Documents/Projects/Python/kida-api/app/routers/stem_packs.py:95), [app/utils/async_map.py:5](/Users/litecode/Documents/Projects/Python/kida-api/app/utils/async_map.py:5), [docs/stem-packs.md:7](/Users/litecode/Documents/Projects/Python/kida-api/docs/stem-packs.md:7) | Metadata endpoint regression performs only user/count/page queries and no signing. Mapper tests cover concurrency limits, output order and cancellation/joining of sibling workers after failure. Existing full-payload tests pass. |

All findings were verified and fixed by Codex. Claude and Gemini were not rerun: the initial audit attempts had already failed on account quota limits and supplied no findings.

## Deployment

Apply both new migrations before starting the updated application:

```sh
alembic upgrade head
```

The existing container entrypoint already runs this command. The migrations are:

- [alembic/versions/v7e2f3a4b5c6_performance_indexes_and_push_claims.py](/Users/litecode/Documents/Projects/Python/kida-api/alembic/versions/v7e2f3a4b5c6_performance_indexes_and_push_claims.py): two nullable claim columns on `push_broadcasts`.
- [alembic/versions/w8f3a4b5c6d7_catalogue_query_indexes.py](/Users/litecode/Documents/Projects/Python/kida-api/alembic/versions/w8f3a4b5c6d7_catalogue_query_indexes.py): `pg_trgm` plus seven indexes, built concurrently. Reruns handle completed builds and repair an invalid index left by a failed concurrent build. Downgrade retains the potentially shared extension.

Both migrations were exercised only against a disposable local schema. Claim upgrade/downgrade, index upgrade/downgrade, repeated upgrade and recovery from an intentionally failed concurrent build passed. The migration graph has one head. Production databases were not changed.

## Client options and operational limits

- Loops: make the first request normally, then pass its last item's ID as `after` on the next request. Keep filters and sort unchanged, and omit `page` or use `page=1`. For example: `GET /api/v1/loops?page_size=20&after=<last-loop-id>`. Response fields remain unchanged. Existing numbered pages remain supported; clients must adopt `after` to avoid deep offsets. Rankings can change between requests as counts change, and deleting the cursor loop requires restarting pagination.
- Stem-pack grids: use `GET /api/v1/stem-packs?include_details=false`, then fetch `/api/v1/stem-packs/{id}` when opening a pack. Omitting the flag preserves full details. Full nested payload size still depends on the pack's content; concurrency is bounded in both modes.
- Cache fills have a 25-second fetch budget under a 30-second lease; waiters have a 35-second budget. Excessive waits return 503 instead of launching duplicate database work. Redis socket/connect timeouts are three seconds.
- Saved push dispatch has a two-minute delivery budget and five-minute abandoned-claim window. It uses stable UUIDv4 request keys for [OneSignal's documented 30-day idempotency window](https://github.com/OneSignal/onesignal-node-api/blob/main/DefaultApi.md?plain=1). This is not a durable outbox or indefinite exactly-once guarantee. No real notifications were sent by verification.
- Exact catalogue totals and whole-period analytics still require database aggregation. No production p50/p95 latency was collected; local synthetic plans are not production benchmarks.

## Verification

| Run | Result |
|---|---|
| Existing initial focused checks | 107 passed |
| Existing push/preview/stem/like/migration checks | 65 passed |
| Async publication/cache coordination checks | 10 passed |
| New push/projection/stream/mapper regressions | 10 passed |
| Final broad focused checks | 53 passed |
| Isolated preview/direct-push lifetime checks | 35 passed |
| Final pure unit and migration graph checks | 15 passed |
| Full isolated suite | 1,505 passed, 5 failed, zero skips |
| Cursor and existing catalogue/like/listing regressions | 81 passed |
| Final typed-cursor/API checks | 7 passed, 2 warnings in 3.56s |

The five full-suite failures are unchanged from the baseline: two admin user-ordering tests, two Flutterwave transport/token tests and the environment-default settings test. The first audit reproduced them against the untouched baseline and updated code with identical results (52 passes and the same five failures). The full run above finished before the final cursor addition; the cursor feature and affected catalogue paths were subsequently checked by the separate runs listed above.

Earlier overlapping database test runs were discarded because their schema-rebuilding fixtures interfered. The authoritative full suite uses `litmusic_test`; targeted follow-up checks use a separate `litmusic_targeted` database. Profiling and migration exercises use `litmusic_perf`. All three are disposable databases on the audit's local PostgreSQL instance at port 55432. API and worker connections were redirected by process-local harnesses; no `.env` file was changed.

Compilation, OpenAPI parameter checks and `git diff --check` pass. The temporary Redis and PostgreSQL services were stopped after verification. Ruff is unavailable in this environment; no dependency installation was performed.

## Measurements and artifacts

- Real Redis checks confirmed one slow fill across 30 concurrent callers, crash/expiry recovery, owner-safe publication/release, and cancellation cleanup. [Output](/tmp/kida-perf-followup/real-cache.log), [script](/tmp/kida-perf-followup/real_cache_checks.py).
- A synthetic PostgreSQL catalogue contains 20,000 loops and 20,000 likes. Query checks use two warmups and three samples. Raw SQL timings and plans are retained for reproducibility; they exclude auth, serialization, transport and client rendering. [Output](/tmp/kida-perf-followup/query-profile.log), [plans](/tmp/kida-perf-followup/query-plans.json), [script](/tmp/kida-perf-followup/profile_queries.py).
- A deep cursor check compares IDs with the expected offset result and verifies ready-index use. [Output](/tmp/kida-perf-followup/cursor-query-plan.log), [plan](/tmp/kida-perf-followup/cursor-query-plan.json), [script](/tmp/kida-perf-followup/cursor_query_plan.py).
- Invalid concurrent-index recovery was exercised explicitly. [Output](/tmp/kida-perf-followup/index-recovery.log), [script](/tmp/kida-perf-followup/verify_invalid_index.py).
- [Full suite](/tmp/kida-perf-followup/full-isolated.log), [cursor regressions](/tmp/kida-perf-followup/cursor-regressions.log), [final cursor/API checks](/tmp/kida-perf-followup/final-cursor-tests.log), [resource-lifetime checks](/tmp/kida-perf-followup/stream-lifetime-isolated.log), [unit checks](/tmp/kida-perf-followup/final-unit-checks.log).
- [Original audit report](/tmp/kida-perf-followup/audit-before.md) and [initial raw audit evidence](/tmp/kida-perf-audit-2026-12-10/codex.md). The original audit also fixed Redis pool ownership, incremental cache invalidation, bounded WAV reads, narrow digest projections, analytics model construction, Suno client reuse and WebSocket count session retention. Those changes remain in place.

The first audit rejected five unsupported/already-handled candidates: catalogue N+1 loading, synchronous API password/S3 work, worker encoding blocking the API, missing API DB pooling, and unverified production use of development reload mode. No further decision is needed to review the implemented changes; deployment and client adoption remain outside this local code change.

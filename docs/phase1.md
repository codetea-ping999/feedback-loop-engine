# Phase 1: recommendation MVP and event logging

## Data semantics

1. A recommendation request creates a `batch` and ordered `batch_items`. **This is not exposure**.
2. A client reports only videos that actually appeared via `/impressions`. Duplicates do not inflate metrics.
3. A `click`, `like` or `skip` must reference a recorded impression from the same user and batch. `click`/`like` conflicts with `skip` for one impression.
4. Only explicit feedback adjusts interests. Impressions are retained for later position/exposure-bias analysis but do not imply preferences.

SQLite tables: `videos`, `batches`, `batch_items`, `events`. Foreign keys are on and uniqueness constraints support retry-safe writes. Database files are excluded from git.

Impression and feedback writes take SQLite's write lock (`BEGIN IMMEDIATE`) before validating, so concurrent `click` and `skip` for one impression cannot both be stored. The database runs in WAL mode so recommendation reads are not blocked by a write. Importing `feedback_loop_engine.api` has no side effects; the default `app` (and its database) is created on first access.

### ID contract

User and video IDs are 1 to 128 characters (`engine.MAX_ID_LENGTH`) and must not contain NUL (SQLite text functions stop at it). The Store and the HTTP API enforce the same limit, so every video that can be recommended can also be logged as an impression and feedback. IDs outside the limit are rejected with an explicit error; they are never truncated or silently dropped.

- `Store.put_videos` and `Store.create_batch` raise `ValueError` for a non-conforming ID.
- Opening a database that already holds a non-conforming video ID raises `IncompatibleCatalogError` with the count. The check uses reads only and runs before any persistent change (switching to WAL, creating tables), so a rejected database keeps its bytes, journal mode and data. Re-import those videos with conforming IDs into a new database.
- The check covers the catalog as it is when the Store opens. It cannot stop an older version of this package, or another tool, from writing a non-conforming ID afterwards; stop other writers before upgrading, and such a row is reported the next time the Store opens.

### Concurrency and backups

WAL lets readers run while one writer commits; it does not allow two writers at once. Writers still queue on SQLite's lock (10 s busy timeout), and the database must stay on a local disk, not a network share. Existing databases switch to WAL the first time they are opened, keeping their data; the switch retries while another worker holds the lock, so several workers can start at once. While the database is open, back it up with SQLite's online backup (`sqlite3 feedback_loop.sqlite3 ".backup backup.sqlite3"` or Python's `Connection.backup`), not by copying the `.sqlite3` file alone, which can miss commits still in the `-wal` file.

## Catalog and action weights (v0.2)

Catalog entries are generic `Item`s (`id`, `title`, `category`, `published_at`); `Video` remains as an alias. Register or refresh them with `Store.upsert_items` or `PUT /items` (up to 500 per call). The whole call is validated first, so one bad entry rejects it without a partial write; existing history is kept when an item is updated. `GET /items` and the older `GET /videos` return the same list.

Explicit actions stay `click`, `like` and `skip`. Integrations map their own actions onto them (for example a promote as `like`, a reuse or export as `click`, compared-but-not-chosen as `skip`) and can change how much each one counts with `action_weights` on `rank`, `evaluate_temporal` and `create_app`. Weights are fixed per deployment, not per request. An action whose weight is 0 is ignored entirely: it neither moves interests nor removes the item from later recommendations. `evaluate_temporal` applies the same weights to its split and labels: only positively weighted actions are positives, and only non-zero actions mark a training item as already seen.

## Baseline and evaluation

Ranking: positive/negative category affinities + weighted global interactions + publication freshness; a category cap encourages variety and underfilled rankings are backfilled. Scores are deliberately interpretable, not probabilities. Consumed content is excluded.

Evaluation: one global chronological 80/20 split on positive events. Only the training event log enters the ranker. Holdout already-seen items are removed; mean per-user Recall@K and NDCG@K plus catalog coverage are reported. There is no shuffle leakage, but logging-policy/exposure bias remains. Dataset is synthetic; numbers are not comparable to production recommender benchmarks.

## Acceptance criteria

- [x] `python -m feedback_loop_engine.demo seed` populates a repeatable local demo dataset.
- [x] API supports recommendation request, separately recorded impression and validated feedback.
- [x] Ranking responds to interests and excludes consumed videos.
- [x] Offline evaluation works on a strict historical split.
- [x] Tests exercise cold-start, ranking, idempotency, identity and input validation.
- [x] GitHub Actions runs lint, tests and evaluation across supported Python versions.

## Planned next steps

1. Make a MovieLens (or similarly licensed) import pipeline with schema validation, provenance and privacy-safe IDs.
2. Train a Two-Tower model and compare Recall@K and runtime against the baseline.
3. Add logged propensities, IPS/SNIPS offline evaluation and explicit exploration policies before interpreting feedback-loop effects causally.
4. Add dashboard and drift / category-concentration measures for iterative simulation.

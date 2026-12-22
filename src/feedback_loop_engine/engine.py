"""SQLite event store, baseline ranking, and offline temporal evaluation."""

from __future__ import annotations

import math
import os
import sqlite3
import time
import uuid
from collections import Counter, defaultdict
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path

MAX_ID_LENGTH = 128
"""Shared limit for user and video IDs, enforced by both the Store and the HTTP API."""


def default_db_path() -> str:
    return os.environ.get("FEEDBACK_LOOP_DB", "feedback_loop.sqlite3")


def validate_id(value: str, field: str) -> str:
    """Reject IDs the API could not accept back, instead of truncating them.

    NUL is rejected too: SQLite's text functions stop at it, so such an ID would
    be measured and compared differently inside and outside the database.
    """
    if not isinstance(value, str) or not 1 <= len(value) <= MAX_ID_LENGTH:
        raise ValueError(f"{field} must be a string of 1 to {MAX_ID_LENGTH} characters")
    if "\x00" in value:
        raise ValueError(f"{field} must not contain NUL characters")
    return value


def _enable_wal(con: sqlite3.Connection, attempts: int = 50) -> None:
    """Switch to WAL, retrying while another process or thread holds the lock.

    Changing the journal mode needs an exclusive lock and does not always wait
    on the busy timeout, so several workers opening a new database at once can
    otherwise fail with "database is locked".
    """
    for attempt in range(attempts):
        try:
            if con.execute("PRAGMA journal_mode").fetchone()[0] == "wal":
                return
            con.execute("PRAGMA journal_mode = WAL")
            return
        except sqlite3.OperationalError as exc:
            if "locked" not in str(exc) or attempt == attempts - 1:
                raise
            time.sleep(0.02 * (attempt + 1))


def _count_nonconforming_video_ids(con: sqlite3.Connection) -> int:
    """Count existing video IDs that break the ID contract, using reads only.

    Checked in Python with validate_id, so opening applies exactly the rule that
    put_videos and the API apply (SQLite's length() stops at NUL).
    """
    has_videos = con.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='videos'"
    ).fetchone()
    if has_videos is None:
        return 0
    invalid = 0
    for (video_id,) in con.execute("SELECT id FROM videos"):
        try:
            validate_id(video_id, "video id")
        except (TypeError, ValueError):
            invalid += 1
    return invalid


class IncompatibleCatalogError(RuntimeError):
    """An existing database holds video IDs outside the ID contract.

    Raised when the Store is opened, so the problem surfaces before any
    recommendation is served. Nothing is modified: re-import those videos with
    IDs of 1 to MAX_ID_LENGTH characters into a new database.
    """


MAX_TITLE_LENGTH = 512

ACTIONS = ("click", "like", "skip")
DEFAULT_ACTION_WEIGHTS: dict[str, float] = {"click": 2, "like": 3, "skip": -2}
"""How much each explicit action moves interests. Callers map their own domain
actions onto these three (e.g. a promote as ``like``, a reuse as ``click``)."""


@dataclass(frozen=True)
class Item:
    """A recommendable catalog entry (a video in the demo, any asset elsewhere)."""

    id: str
    title: str
    category: str
    published_at: float


Video = Item
"""Backwards-compatible name from Phase 1."""


def validate_item(item: Item) -> Item:
    """Check one catalog entry against the same contract the API enforces."""
    validate_id(item.id, "item id")
    validate_id(item.category, "category")
    if not isinstance(item.title, str) or len(item.title) > MAX_TITLE_LENGTH:
        raise ValueError(f"title must be a string of at most {MAX_TITLE_LENGTH} characters")
    if not math.isfinite(item.published_at):
        raise ValueError("published_at must be a finite timestamp")
    return item


def resolve_action_weights(weights: dict[str, float] | None) -> dict[str, float]:
    """Merge overrides onto the defaults; reject unknown actions and bad numbers."""
    if not weights:
        return dict(DEFAULT_ACTION_WEIGHTS)
    unknown = set(weights) - set(ACTIONS)
    if unknown:
        raise ValueError(f"Unknown action(s) {sorted(unknown)}; expected {list(ACTIONS)}")
    merged = {**DEFAULT_ACTION_WEIGHTS, **weights}
    if not all(math.isfinite(value) for value in merged.values()):
        raise ValueError("Action weights must be finite numbers")
    return merged


@dataclass(frozen=True)
class Event:
    user_id: str
    video_id: str
    action: str
    occurred_at: float


@dataclass(frozen=True)
class Recommendation:
    video_id: str
    title: str
    category: str
    score: float
    reason: str

    def to_dict(self) -> dict:
        return asdict(self)


class Store:
    """A fresh SQLite connection per operation keeps API requests thread-safe."""

    def __init__(self, db_path: str | Path):
        self.db_path = str(db_path)
        Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        con = sqlite3.connect(self.db_path, timeout=10)
        try:
            # Inspect an existing catalog before any persistent change (journal
            # mode, schema), so a rejected database is left exactly as it was.
            invalid = _count_nonconforming_video_ids(con)
            if invalid:
                raise IncompatibleCatalogError(
                    f"{self.db_path} has {invalid} video ID(s) outside the ID contract "
                    f"(1-{MAX_ID_LENGTH} characters, no NUL); they could be recommended "
                    "but never logged. The database was not changed. Re-import those "
                    "videos with conforming IDs into a new database."
                )
            # WAL lets API readers proceed while a feedback write holds the lock.
            # It must be set outside a transaction, so schema setup bypasses _connect.
            _enable_wal(con)
            con.executescript(
                """
                PRAGMA foreign_keys = ON;
                CREATE TABLE IF NOT EXISTS videos (
                    id TEXT PRIMARY KEY,
                    title TEXT NOT NULL,
                    category TEXT NOT NULL,
                    published_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS batches (
                    request_id TEXT PRIMARY KEY,
                    user_id TEXT NOT NULL,
                    created_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS batch_items (
                    request_id TEXT NOT NULL REFERENCES batches(request_id),
                    video_id TEXT NOT NULL REFERENCES videos(id),
                    position INTEGER NOT NULL CHECK(position >= 0),
                    PRIMARY KEY(request_id, video_id),
                    UNIQUE(request_id, position)
                );
                CREATE TABLE IF NOT EXISTS events (
                    id INTEGER PRIMARY KEY,
                    request_id TEXT NOT NULL,
                    user_id TEXT NOT NULL,
                    video_id TEXT NOT NULL,
                    action TEXT NOT NULL CHECK(action IN ('impression','click','like','skip')),
                    occurred_at REAL NOT NULL,
                    UNIQUE(request_id, video_id, action),
                    FOREIGN KEY(request_id, video_id)
                        REFERENCES batch_items(request_id, video_id)
                );
                CREATE INDEX IF NOT EXISTS ix_events_time ON events(occurred_at);
                CREATE INDEX IF NOT EXISTS ix_events_user ON events(user_id);
                """
            )
        finally:
            con.close()

    @contextmanager
    def _connect(self, *, immediate: bool = False):
        """Yield a connection inside one transaction.

        ``immediate=True`` takes SQLite's write lock before the first read, so a
        validate-then-insert sequence (e.g. conflicting feedback checks) cannot
        interleave with another writer between the check and the insert.
        """
        con = sqlite3.connect(self.db_path, timeout=10, isolation_level=None)
        try:
            con.execute("PRAGMA foreign_keys = ON")
            con.row_factory = sqlite3.Row
            con.execute("BEGIN IMMEDIATE" if immediate else "BEGIN")
            try:
                yield con
            except BaseException:
                con.execute("ROLLBACK")
                raise
            con.execute("COMMIT")
        finally:
            con.close()

    def put_videos(self, videos: list[Video]) -> None:
        for video in videos:
            validate_id(video.id, "video id")
        with self._connect() as con:
            con.executemany(
                "INSERT OR IGNORE INTO videos VALUES (?, ?, ?, ?)",
                [(v.id, v.title, v.category, v.published_at) for v in videos],
            )

    def upsert_items(self, items: list[Item]) -> dict[str, int]:
        """Insert new items and update changed ones; unchanged items are left alone.

        Every item is validated before anything is written, so a bad entry
        rejects the whole call instead of leaving a partial catalog.
        """
        ids = [validate_item(item).id for item in items]
        if len(ids) != len(set(ids)):
            raise ValueError("Item IDs must be unique within one call")
        inserted = updated = 0
        with self._connect(immediate=True) as con:
            for item in items:
                row = con.execute(
                    "SELECT title, category, published_at FROM videos WHERE id=?", (item.id,)
                ).fetchone()
                values = (item.title, item.category, item.published_at)
                if row is None:
                    con.execute("INSERT INTO videos VALUES (?, ?, ?, ?)", (item.id, *values))
                    inserted += 1
                elif tuple(row) != values:
                    con.execute(
                        "UPDATE videos SET title=?, category=?, published_at=? WHERE id=?",
                        (*values, item.id),
                    )
                    updated += 1
        return {"inserted": inserted, "updated": updated, "unchanged": len(items) - inserted - updated}

    def items(self) -> list[Item]:
        with self._connect() as con:
            rows = con.execute("SELECT * FROM videos ORDER BY id").fetchall()
        return [Item(**dict(row)) for row in rows]

    videos = items

    def events(self) -> list[Event]:
        with self._connect() as con:
            rows = con.execute(
                "SELECT user_id, video_id, action, occurred_at FROM events ORDER BY occurred_at, id"
            ).fetchall()
        return [Event(**dict(row)) for row in rows]

    def create_batch(self, user_id: str, items: list[Recommendation]) -> str:
        validate_id(user_id, "user_id")
        request_id = str(uuid.uuid4())
        now = time.time()
        with self._connect() as con:
            con.execute("INSERT INTO batches VALUES (?, ?, ?)", (request_id, user_id, now))
            con.executemany(
                "INSERT INTO batch_items VALUES (?, ?, ?)",
                [(request_id, item.video_id, position) for position, item in enumerate(items)],
            )
        return request_id

    def record_impressions(self, request_id: str, user_id: str, video_ids: list[str]) -> int:
        if not video_ids or len(video_ids) != len(set(video_ids)):
            raise ValueError("video_ids must be a non-empty list of unique video IDs")
        with self._connect(immediate=True) as con:
            batch = con.execute(
                "SELECT user_id FROM batches WHERE request_id=?", (request_id,)
            ).fetchone()
            if batch is None or batch["user_id"] != user_id:
                raise ValueError("Unknown recommendation batch for this user")
            allowed = {
                row[0]
                for row in con.execute(
                    "SELECT video_id FROM batch_items WHERE request_id=?", (request_id,)
                )
            }
            if not set(video_ids).issubset(allowed):
                raise ValueError("An impression must belong to the recommended batch")
            inserted = 0
            for video_id in video_ids:
                result = con.execute(
                    """INSERT OR IGNORE INTO events
                    (request_id, user_id, video_id, action, occurred_at)
                    VALUES (?, ?, ?, 'impression', ?)""",
                    (request_id, user_id, video_id, time.time()),
                )
                inserted += result.rowcount
            return inserted

    def record_feedback(self, request_id: str, user_id: str, video_id: str, action: str) -> bool:
        if action not in {"click", "like", "skip"}:
            raise ValueError("Action must be click, like, or skip")
        with self._connect(immediate=True) as con:
            impression = con.execute(
                """SELECT 1 FROM events WHERE request_id=? AND user_id=?
                AND video_id=? AND action='impression'""",
                (request_id, user_id, video_id),
            ).fetchone()
            if impression is None:
                raise ValueError("Feedback requires a matching recorded impression")
            conflicting = "skip" if action in {"click", "like"} else "click"
            conflicts = {conflicting}
            if action == "skip":
                conflicts.add("like")
            if any(
                con.execute(
                    """SELECT 1 FROM events WHERE request_id=? AND video_id=? AND action=?""",
                    (request_id, video_id, other),
                ).fetchone()
                for other in conflicts
            ):
                raise ValueError("Conflicting feedback for this impression")
            result = con.execute(
                """INSERT OR IGNORE INTO events
                (request_id, user_id, video_id, action, occurred_at) VALUES (?, ?, ?, ?, ?)""",
                (request_id, user_id, video_id, action, time.time()),
            )
            return result.rowcount == 1


def rank(
    videos: list[Video],
    events: list[Event],
    user_id: str,
    k: int = 10,
    now: float | None = None,
    max_per_category: int = 2,
    action_weights: dict[str, float] | None = None,
) -> list[Recommendation]:
    """Explainable baseline: preference + globally observed actions + freshness.

    Explicit actions affect interests; impressions alone do not imply interest.
    A deterministic category cap is used as a diversification first pass.
    ``action_weights`` overrides DEFAULT_ACTION_WEIGHTS per action.
    """
    if k < 1:
        raise ValueError("k must be positive")
    weights = resolve_action_weights(action_weights)
    if now is None:
        now = time.time()
    prefs: Counter[str] = Counter()
    popularity: Counter[str] = Counter()
    consumed: set[str] = set()
    category_of = {video.id: video.category for video in videos}
    for event in events:
        if event.video_id not in category_of:
            continue
        weight = weights.get(event.action, 0)
        if weight > 0:
            popularity[event.video_id] += weight
        if event.user_id == user_id and weight:
            consumed.add(event.video_id)
            prefs[category_of[event.video_id]] += weight
    candidates: list[Recommendation] = []
    for video in videos:
        if video.id in consumed:
            continue
        age_days = max(0, (now - video.published_at) / 86400)
        freshness = 1 / (1 + age_days / 30)
        score = prefs[video.category] + 0.35 * math.log1p(popularity[video.id]) + freshness
        reason = "interest" if prefs[video.category] > 0 else "discovery"
        candidates.append(Recommendation(video.id, video.title, video.category, round(score, 6), reason))
    candidates.sort(key=lambda item: (-item.score, item.video_id))
    results: list[Recommendation] = []
    counts: Counter[str] = Counter()
    for candidate in candidates:
        if counts[candidate.category] < max_per_category and len(results) < k:
            results.append(candidate)
            counts[candidate.category] += 1
    if len(results) < k:
        chosen = {item.video_id for item in results}
        results.extend(item for item in candidates if item.video_id not in chosen)  # backfill
    return results[:k]


def evaluate_temporal(
    videos: list[Item],
    events: list[Event],
    k: int = 5,
    action_weights: dict[str, float] | None = None,
) -> dict:
    """Single global chronological split; use training events only for scoring.

    Holdout positives are observed interactions, not unbiased relevance labels.
    ``action_weights`` applies to the split and the labels as well as the ranker:
    only actions with a positive weight count as positives, and only actions
    with a non-zero weight mark a training item as already seen, which matches
    what ``rank`` treats as consumed.
    """
    weights = resolve_action_weights(action_weights)
    positive_actions = {action for action, weight in weights.items() if weight > 0}
    consuming_actions = {action for action, weight in weights.items() if weight != 0}
    positives = sorted(
        (event for event in events if event.action in positive_actions),
        key=lambda event: event.occurred_at,
    )
    if len(positives) < 5:
        raise ValueError("At least five positive events are required for evaluation")
    cutoff = positives[max(0, int(len(positives) * 0.8) - 1)].occurred_at
    catalog = [video for video in videos if video.published_at <= cutoff]
    catalog_ids = {video.id for video in catalog}
    train = [event for event in events if event.occurred_at <= cutoff]
    test = [event for event in positives if event.occurred_at > cutoff]
    seen = defaultdict(set)
    for event in train:
        if event.action in consuming_actions:
            seen[event.user_id].add(event.video_id)
    relevant: dict[str, set[str]] = defaultdict(set)
    for event in test:
        if event.video_id in catalog_ids and event.video_id not in seen[event.user_id]:
            relevant[event.user_id].add(event.video_id)
    recalls: list[float] = []
    ndcgs: list[float] = []
    recommended: set[str] = set()
    for user_id, truth in sorted(relevant.items()):
        if not truth:
            continue
        predicted = rank(catalog, train, user_id, k=k, now=cutoff, action_weights=weights)
        ids = [item.video_id for item in predicted]
        recommended.update(ids)
        recalls.append(len(set(ids) & truth) / len(truth))
        dcg = sum(1 / math.log2(position + 2) for position, video_id in enumerate(ids) if video_id in truth)
        idcg = sum(1 / math.log2(position + 2) for position in range(min(k, len(truth))))
        ndcgs.append(dcg / idcg if idcg else 0)
    if not recalls:
        raise ValueError("No unseen positive items remain in the holdout")
    return {
        "cutoff_timestamp": cutoff,
        "train_events": len(train),
        "test_positive_events": len(test),
        "evaluated_users": len(recalls),
        "recall_at_k": round(sum(recalls) / len(recalls), 6),
        "ndcg_at_k": round(sum(ndcgs) / len(ndcgs), 6),
        "catalog_coverage_at_k": round(len(recommended) / len(catalog), 6),
        "k": k,
    }

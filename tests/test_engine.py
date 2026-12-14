import sqlite3
import threading

import pytest

from feedback_loop_engine.demo import seed
from feedback_loop_engine.engine import (
    MAX_ID_LENGTH,
    Event,
    IncompatibleCatalogError,
    Store,
    Video,
    evaluate_temporal,
    rank,
)


def test_cold_start_diversifies_and_is_deterministic():
    videos = [
        Video("a1", "AI one", "ai", 100),
        Video("a2", "AI two", "ai", 100),
        Video("a3", "AI three", "ai", 100),
        Video("b1", "Car one", "cars", 100),
    ]
    first = rank(videos, [], "unknown", k=3, now=100, max_per_category=2)
    assert [item.video_id for item in first] == ["a1", "a2", "b1"]
    assert first == rank(videos, [], "unknown", k=3, now=100, max_per_category=2)


def test_feedback_changes_ranking_and_prevents_recommending_consumed():
    videos = [
        Video("ai-1", "AI first", "ai", 100),
        Video("ai-2", "AI second", "ai", 100),
        Video("car-1", "Car first", "cars", 100),
    ]
    events = [Event("alice", "ai-1", "click", 101)]
    ranked = rank(videos, events, "alice", k=3, now=102)
    assert ranked[0].video_id == "ai-2"
    assert "ai-1" not in [item.video_id for item in ranked]
    assert rank(videos, [Event("alice", "ai-1", "impression", 101)], "alice", now=102)[
        0
    ].video_id == "ai-1"


def test_exposure_required_identity_validation_and_idempotency(tmp_path):
    store = Store(tmp_path / "events.sqlite3")
    store.put_videos([Video("v1", "Example", "ai", 100)])
    batch = store.create_batch("alice", rank(store.videos(), [], "alice"))
    with pytest.raises(ValueError, match="matching recorded impression"):
        store.record_feedback(batch, "alice", "v1", "click")
    with pytest.raises(ValueError, match="for this user"):
        store.record_impressions(batch, "mallory", ["v1"])
    assert store.record_impressions(batch, "alice", ["v1"]) == 1
    assert store.record_impressions(batch, "alice", ["v1"]) == 0
    assert store.record_feedback(batch, "alice", "v1", "click") is True
    assert store.record_feedback(batch, "alice", "v1", "click") is False
    with pytest.raises(ValueError, match="Conflicting"):
        store.record_feedback(batch, "alice", "v1", "skip")
    assert [event.action for event in store.events()] == ["impression", "click"]


def test_invalid_batch_items_rejected_atomically(tmp_path):
    store = Store(tmp_path / "events.sqlite3")
    store.put_videos([Video("v1", "Example", "ai", 100)])
    batch = store.create_batch("alice", rank(store.videos(), [], "alice"))
    with pytest.raises(ValueError, match="recommended batch"):
        store.record_impressions(batch, "alice", ["v1", "nonexistent"])
    assert not store.events()


def test_synthetic_seed_and_temporal_evaluation(tmp_path):
    store = Store(tmp_path / "events.sqlite3")
    assert seed(store) == 36
    assert seed(store) == 0
    result = evaluate_temporal(store.videos(), store.events(), k=5)
    assert result["train_events"] > 0
    assert result["test_positive_events"] > 0
    assert 0 <= result["recall_at_k"] <= 1
    assert 0 <= result["ndcg_at_k"] <= 1
    assert 0 <= result["catalog_coverage_at_k"] <= 1
    assert result["evaluated_users"] > 0


def test_evaluation_rejects_insufficient_data():
    with pytest.raises(ValueError, match="At least five"):
        evaluate_temporal([], [])


def test_temporal_evaluation_freezes_catalog_at_cutoff():
    videos = [
        Video("seen", "Training item", "ai", 0),
        Video("target", "Available holdout item", "ai", 4),
        Video("future", "Future release", "ai", 4.5),
    ]
    events = [Event("alice", "seen", "click", timestamp) for timestamp in range(1, 5)]
    events.extend([Event("alice", "target", "click", 5), Event("bob", "future", "click", 6)])

    result = evaluate_temporal(videos, events, k=1)

    assert result["cutoff_timestamp"] == 4
    assert result["evaluated_users"] == 1
    assert result["recall_at_k"] == 1
    assert result["catalog_coverage_at_k"] == 0.5


def _race(store: Store, batch: str, actions: tuple[str, str]) -> list[object]:
    barrier = threading.Barrier(2)
    outcomes: list[object] = []

    def submit(action: str) -> None:
        barrier.wait()
        try:
            outcomes.append(store.record_feedback(batch, "alice", "v1", action))
        except ValueError as exc:
            outcomes.append(exc)

    threads = [threading.Thread(target=submit, args=(action,)) for action in actions]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    return outcomes


@pytest.mark.parametrize(
    "actions", [("click", "skip"), ("like", "skip"), ("click", "click"), ("skip", "skip")]
)
def test_concurrent_feedback_on_one_impression_stores_one_action(tmp_path, actions):
    for trial in range(10):
        store = Store(tmp_path / f"race-{trial}.sqlite3")
        store.put_videos([Video("v1", "Example", "ai", 100)])
        batch = store.create_batch("alice", rank(store.videos(), [], "alice"))
        store.record_impressions(batch, "alice", ["v1"])

        outcomes = _race(store, batch, actions)

        stored = [event.action for event in store.events() if event.action != "impression"]
        assert len(stored) == 1 and stored[0] in actions
        assert outcomes.count(True) == 1
        loser = next(outcome for outcome in outcomes if outcome is not True)
        if actions[0] == actions[1]:
            assert loser is False  # idempotent resend
        else:
            assert isinstance(loser, ValueError) and "Conflicting" in str(loser)


@pytest.mark.parametrize("length", [0, MAX_ID_LENGTH + 1])
def test_store_rejects_ids_the_api_cannot_accept(tmp_path, length):
    store = Store(tmp_path / "ids.sqlite3")
    with pytest.raises(ValueError, match="video id"):
        store.put_videos([Video("v" * length, "Bad", "ai", 0)])
    with pytest.raises(ValueError, match="user_id"):
        store.create_batch("u" * length, [])
    assert store.videos() == []


def test_nul_in_ids_is_rejected_before_storage(tmp_path):
    path = tmp_path / "nul.sqlite3"
    store = Store(path)
    with pytest.raises(ValueError, match="NUL"):
        store.put_videos([Video("\x00abc", "Bad", "ai", 0)])
    with pytest.raises(ValueError, match="NUL"):
        store.create_batch("a\x00b", [])
    Store(path)  # still reopens


def test_concurrent_initialization_of_a_new_database(tmp_path):
    for trial in range(30):
        path = tmp_path / f"init-{trial}.sqlite3"
        barrier = threading.Barrier(8)
        errors: list[Exception] = []

        def open_store() -> None:
            barrier.wait()
            try:
                Store(path)
            except Exception as exc:  # noqa: BLE001 - collect any startup failure
                errors.append(exc)

        threads = [threading.Thread(target=open_store) for _ in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        assert errors == []


def test_legacy_database_with_nonconforming_ids_fails_loudly(tmp_path):
    path = tmp_path / "legacy.sqlite3"
    Store(path)
    long_id = "v" * (MAX_ID_LENGTH + 1)
    con = sqlite3.connect(path)
    with con:
        con.execute("INSERT INTO videos VALUES (?, 'Old', 'ai', 0)", (long_id,))
    con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    con.close()  # every connection closed, so the main file holds all data
    before = path.read_bytes()

    with pytest.raises(IncompatibleCatalogError, match="1 video ID"):
        Store(path)

    # Compare bytes before opening another connection, whose close may checkpoint.
    assert path.read_bytes() == before
    con = sqlite3.connect(path)
    try:
        assert con.execute("SELECT id FROM videos").fetchall() == [(long_id,)]
    finally:
        con.close()


@pytest.mark.parametrize("bad_id", ["v" * (MAX_ID_LENGTH + 1), "\x00abc", ""])
def test_rejected_legacy_delete_mode_database_is_not_modified(tmp_path, bad_id):
    # A Phase 1 style database that was never opened by this version: rollback
    # journal (DELETE mode) and only the original videos table.
    path = tmp_path / "phase1.sqlite3"
    con = sqlite3.connect(path)
    with con:
        con.execute(
            "CREATE TABLE videos (id TEXT PRIMARY KEY, title TEXT NOT NULL, "
            "category TEXT NOT NULL, published_at REAL NOT NULL)"
        )
        con.execute("INSERT INTO videos VALUES (?, 'Old', 'ai', 0)", (bad_id,))
    assert con.execute("PRAGMA journal_mode").fetchone()[0] == "delete"
    con.close()
    before = path.read_bytes()

    with pytest.raises(IncompatibleCatalogError, match="1 video ID"):
        Store(path)

    assert path.read_bytes() == before
    assert sorted(p.name for p in tmp_path.iterdir()) == ["phase1.sqlite3"]  # no -wal/-shm
    con = sqlite3.connect(path)
    try:
        assert con.execute("PRAGMA journal_mode").fetchone()[0] == "delete"
        assert con.execute("SELECT id FROM videos").fetchall() == [(bad_id,)]
        tables = {row[0] for row in con.execute("SELECT name FROM sqlite_master")}
        assert "events" not in tables  # schema setup never ran
    finally:
        con.close()


def test_conforming_legacy_delete_mode_database_is_upgraded(tmp_path):
    path = tmp_path / "phase1.sqlite3"
    con = sqlite3.connect(path)
    with con:
        con.execute(
            "CREATE TABLE videos (id TEXT PRIMARY KEY, title TEXT NOT NULL, "
            "category TEXT NOT NULL, published_at REAL NOT NULL)"
        )
        con.execute("INSERT INTO videos VALUES ('v1', 'Old', 'ai', 0)")
    con.close()

    store = Store(path)

    assert [video.id for video in store.videos()] == ["v1"]
    con = sqlite3.connect(path)
    try:
        assert con.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    finally:
        con.close()


def test_reopening_keeps_data_in_wal_mode(tmp_path):
    path = tmp_path / "reopen.sqlite3"
    store = Store(path)
    store.put_videos([Video("v1", "Example", "ai", 100)])
    batch = store.create_batch("alice", rank(store.videos(), [], "alice"))
    store.record_impressions(batch, "alice", ["v1"])

    reopened = Store(path)

    assert [event.action for event in reopened.events()] == ["impression"]
    with sqlite3.connect(path) as con:
        assert con.execute("PRAGMA journal_mode").fetchone()[0] == "wal"

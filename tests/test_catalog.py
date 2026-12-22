import math

import pytest
from fastapi.testclient import TestClient

from feedback_loop_engine.api import create_app
from feedback_loop_engine.engine import (
    DEFAULT_ACTION_WEIGHTS,
    Event,
    Item,
    Store,
    Video,
    evaluate_temporal,
    rank,
    resolve_action_weights,
)


def test_video_is_a_compatible_alias_for_item():
    assert Video is Item
    assert Video("v1", "t", "ai", 0) == Item("v1", "t", "ai", 0)


def test_upsert_inserts_updates_and_skips_unchanged(tmp_path):
    store = Store(tmp_path / "catalog.sqlite3")
    first = [Item("a", "A", "logo", 1), Item("b", "B", "tone", 2)]
    assert store.upsert_items(first) == {"inserted": 2, "updated": 0, "unchanged": 0}
    second = [Item("a", "A", "logo", 1), Item("b", "B v2", "tone", 3), Item("c", "C", "logo", 4)]
    assert store.upsert_items(second) == {"inserted": 1, "updated": 1, "unchanged": 1}
    assert store.items() == [Item("a", "A", "logo", 1), Item("b", "B v2", "tone", 3),
                             Item("c", "C", "logo", 4)]


@pytest.mark.parametrize(
    "bad",
    [
        Item("", "t", "ai", 0),
        Item("ok", "t", "", 0),
        Item("ok", "t", "a\x00i", 0),
        Item("ok", "x" * 513, "ai", 0),
        Item("ok", "t", "ai", math.nan),
        Item("ok", "t", "ai", math.inf),
    ],
)
def test_upsert_rejects_the_whole_call_on_one_bad_item(tmp_path, bad):
    store = Store(tmp_path / "catalog.sqlite3")
    with pytest.raises(ValueError):
        store.upsert_items([Item("good", "t", "ai", 0), bad])
    assert store.items() == []


def test_upsert_rejects_duplicate_ids_in_one_call(tmp_path):
    store = Store(tmp_path / "catalog.sqlite3")
    with pytest.raises(ValueError, match="unique"):
        store.upsert_items([Item("a", "1", "ai", 0), Item("a", "2", "ai", 0)])


def test_upserted_item_keeps_its_history(tmp_path):
    store = Store(tmp_path / "catalog.sqlite3")
    store.upsert_items([Item("a", "A", "logo", 1)])
    batch = store.create_batch("alice", rank(store.items(), [], "alice"))
    store.record_impressions(batch, "alice", ["a"])
    store.upsert_items([Item("a", "A renamed", "logo", 1)])
    assert [event.action for event in store.events()] == ["impression"]


def test_action_weights_change_ranking():
    day = 86400
    # Serif items are newer, so they lead on freshness when nothing else differs.
    items = [Item("s1", "S1", "serif", 30 * day), Item("s2", "S2", "serif", 30 * day),
             Item("m1", "M1", "mono", 0)]
    events = [Event("alice", "s1", "skip", 30 * day)]
    # Default: a skip pushes the whole category down.
    assert rank(items, events, "alice", k=1, now=30 * day)[0].video_id == "m1"
    # A caller that treats "not chosen" as neutral keeps the category.
    neutral = rank(items, events, "alice", k=1, now=30 * day, action_weights={"skip": 0})
    assert neutral[0].video_id == "s1"  # skip=0 no longer marks s1 as consumed


def test_action_weight_validation():
    assert resolve_action_weights(None) == DEFAULT_ACTION_WEIGHTS
    assert resolve_action_weights({"like": 5})["like"] == 5
    with pytest.raises(ValueError, match="Unknown action"):
        resolve_action_weights({"promote": 1})
    with pytest.raises(ValueError, match="finite"):
        resolve_action_weights({"click": math.inf})


def test_api_catalog_round_trip(tmp_path):
    client = TestClient(create_app(tmp_path / "api.sqlite3", action_weights={"like": 4}))
    body = {"items": [{"id": "logo-01", "title": "Monogram", "category": "logo",
                       "published_at": 10}]}
    assert client.put("/items", json=body).json() == {"inserted": 1, "updated": 0, "unchanged": 0}
    assert client.get("/items").json() == client.get("/videos").json()
    rec = client.post("/recommendations", json={"user_id": "u", "k": 1}).json()
    assert rec["items"][0]["video_id"] == "logo-01"


@pytest.mark.parametrize(
    "item",
    [
        {"id": "", "category": "c", "published_at": 0},
        {"id": "a", "category": "", "published_at": 0},
        {"id": "a", "category": "c", "published_at": "nan"},
        {"id": "a", "category": "c", "published_at": 0, "title": "x" * 513},
    ],
)
def test_api_rejects_invalid_catalog_items(tmp_path, item):
    client = TestClient(create_app(tmp_path / "api.sqlite3"))
    assert client.put("/items", json={"items": [item]}).status_code == 422
    assert client.get("/items").json() == []


def test_api_rejects_unknown_weight_at_startup(tmp_path):
    with pytest.raises(ValueError, match="Unknown action"):
        create_app(tmp_path / "api.sqlite3", action_weights={"promote": 1})


def _holdout_after_training_skip() -> tuple[list[Item], list[Event]]:
    items = [Item("seen", "Seen", "ai", 0), Item("target", "Target", "ai", 0)]
    events = [Event("alice", "seen", "click", t) for t in range(1, 5)]
    events.append(Event("alice", "target", "skip", 2.5))
    events.append(Event("alice", "target", "click", 5))
    return items, events


def test_evaluation_respects_zero_weight_skip():
    items, events = _holdout_after_training_skip()
    # Default: the training skip consumes "target", so nothing is left to evaluate.
    with pytest.raises(ValueError, match="No unseen positive"):
        evaluate_temporal(items, events, k=1)
    # skip=0: the ranker ignores the skip, and so does the evaluator.
    result = evaluate_temporal(items, events, k=1, action_weights={"skip": 0})
    assert result["evaluated_users"] == 1
    assert result["recall_at_k"] == 1


def test_evaluation_ignores_zero_weight_positive_actions():
    items = [Item(f"v{i}", "V", "ai", 0) for i in range(8)]
    events = [Event("alice", f"v{i}", "click", i) for i in range(5)]
    events += [Event("alice", f"v{i}", "like", 10 + i) for i in range(5, 8)]
    default = evaluate_temporal(items, events, k=3)
    no_likes = evaluate_temporal(items, events, k=3, action_weights={"like": 0})
    # Default: 8 positives, cut after the 6th (the first like, at t=15).
    assert default["cutoff_timestamp"] == 15
    assert default["test_positive_events"] == 2
    # like=0: only the 5 clicks count, so the cut falls after the 4th click
    # and the single holdout positive is the last click, not a like.
    assert no_likes["cutoff_timestamp"] == 3
    assert no_likes["test_positive_events"] == 1


def test_evaluation_rejects_unknown_weights():
    items, events = _holdout_after_training_skip()
    with pytest.raises(ValueError, match="Unknown action"):
        evaluate_temporal(items, events, action_weights={"promote": 1})

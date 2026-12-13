import sys

from fastapi.testclient import TestClient

from feedback_loop_engine.api import create_app
from feedback_loop_engine.demo import main, seed


def test_api_round_trip(tmp_path):
    app = create_app(tmp_path / "api.sqlite3")
    seed(app.state.store)
    client = TestClient(app)
    assert client.get("/health").json() == {"status": "ok"}
    response = client.post("/recommendations", json={"user_id": "new-user", "k": 3})
    assert response.status_code == 200
    body = response.json()
    assert len(body["items"]) == 3
    first = body["items"][0]["video_id"]
    feedback = {"request_id": body["request_id"], "user_id": "new-user", "video_id": first}
    assert client.post("/feedback", json={**feedback, "action": "like"}).status_code == 400
    assert client.post(
        "/impressions", json={"request_id": body["request_id"], "user_id": "new-user", "video_ids": [first]}
    ).json() == {"recorded": 1}
    assert client.post("/feedback", json={**feedback, "action": "like"}).json() == {"recorded": True}
    assert client.post("/feedback", json={**feedback, "action": "like"}).json() == {"recorded": False}
    later = client.post("/recommendations", json={"user_id": "new-user", "k": 10}).json()
    assert first not in [item["video_id"] for item in later["items"]]


def test_input_validation(tmp_path):
    client = TestClient(create_app(tmp_path / "blank.sqlite3"))
    assert client.post("/recommendations", json={"user_id": "", "k": 5}).status_code == 422
    assert client.post("/recommendations", json={"user_id": "ok", "k": 0}).status_code == 422
    assert client.post(
        "/feedback", json={"user_id": "ok", "request_id": "bad", "video_id": "v", "action": "other"}
    ).status_code == 422


def test_demo_and_api_share_configured_database(tmp_path, monkeypatch):
    database = tmp_path / "shared.sqlite3"
    override = tmp_path / "override.sqlite3"
    monkeypatch.setenv("FEEDBACK_LOOP_DB", str(database))
    monkeypatch.setattr(sys, "argv", ["demo", "seed"])

    main()

    assert len(create_app().state.store.videos()) == 36

    monkeypatch.setattr(sys, "argv", ["demo", "seed", "--db", str(override)])
    main()

    assert len(create_app(override).state.store.videos()) == 36


def test_importing_api_does_not_create_database(tmp_path, monkeypatch):
    import importlib

    import feedback_loop_engine.api as api_module

    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("FEEDBACK_LOOP_DB", raising=False)
    api_module = importlib.reload(api_module)
    assert not list(tmp_path.iterdir())
    assert api_module.app is api_module.app  # built lazily, then cached
    assert (tmp_path / "feedback_loop.sqlite3").exists()


def test_identifier_lengths_are_bounded(tmp_path):
    client = TestClient(create_app(tmp_path / "limits.sqlite3"))
    too_long = "x" * 129
    assert client.post("/recommendations", json={"user_id": too_long}).status_code == 422
    assert client.post(
        "/impressions", json={"user_id": "ok", "request_id": "r", "video_ids": [too_long]}
    ).status_code == 422
    assert client.post(
        "/feedback",
        json={"user_id": "ok", "request_id": "r" * 65, "video_id": "v", "action": "click"},
    ).status_code == 422

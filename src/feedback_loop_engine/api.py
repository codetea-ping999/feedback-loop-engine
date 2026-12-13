"""Local research API: requests, displays, and responses are separate events."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated, Literal

from fastapi import FastAPI, HTTPException
from pydantic import AfterValidator, BaseModel, Field

from feedback_loop_engine.engine import (
    MAX_ID_LENGTH,
    MAX_TITLE_LENGTH,
    Item,
    Store,
    default_db_path,
    rank,
    resolve_action_weights,
    validate_id,
)

# Same ID contract as the Store (engine.MAX_ID_LENGTH): every video the Store can
# hold, and so recommend, can also be sent back as an impression or feedback.
UserId = Annotated[
    str,
    Field(min_length=1, max_length=MAX_ID_LENGTH),
    AfterValidator(lambda value: validate_id(value, "user_id")),
]
RequestId = Annotated[str, Field(min_length=1, max_length=64)]  # server-issued UUIDs
VideoId = Annotated[
    str,
    Field(min_length=1, max_length=MAX_ID_LENGTH),
    AfterValidator(lambda value: validate_id(value, "video_id")),
]


class RecommendInput(BaseModel):
    user_id: UserId
    k: int = Field(default=10, ge=1, le=50)


class ImpressionsInput(BaseModel):
    user_id: UserId
    request_id: RequestId
    video_ids: list[VideoId] = Field(min_length=1, max_length=50)


class ItemInput(BaseModel):
    id: VideoId
    title: str = Field(default="", max_length=MAX_TITLE_LENGTH)
    category: Annotated[
        str,
        Field(min_length=1, max_length=MAX_ID_LENGTH),
        AfterValidator(lambda value: validate_id(value, "category")),
    ]
    published_at: float = Field(allow_inf_nan=False)


class CatalogInput(BaseModel):
    items: list[ItemInput] = Field(min_length=1, max_length=500)


class FeedbackInput(BaseModel):
    user_id: UserId
    request_id: RequestId
    video_id: VideoId
    action: Literal["click", "like", "skip"]


def create_app(
    db_path: str | Path | None = None,
    action_weights: dict[str, float] | None = None,
) -> FastAPI:
    """Build the API. ``action_weights`` is fixed per deployment, not per request."""
    store = Store(db_path or default_db_path())
    weights = resolve_action_weights(action_weights)
    app = FastAPI(title="Feedback Loop Engine", version="0.2.0")
    app.state.store = store
    app.state.action_weights = weights

    @app.get("/health")
    def health() -> dict:
        return {"status": "ok"}

    @app.get("/items")
    @app.get("/videos")
    def items() -> list[dict]:
        return [vars(item) for item in store.items()]

    @app.put("/items")
    def upsert_items(body: CatalogInput) -> dict:
        try:
            return store.upsert_items([Item(**item.model_dump()) for item in body.items])
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc

    @app.post("/recommendations")
    def recommendations(body: RecommendInput) -> dict:
        items = rank(
            store.items(), store.events(), body.user_id, k=body.k, action_weights=weights
        )
        request_id = store.create_batch(body.user_id, items)
        return {"request_id": request_id, "items": [item.to_dict() for item in items]}

    @app.post("/impressions")
    def impressions(body: ImpressionsInput) -> dict:
        try:
            count = store.record_impressions(body.request_id, body.user_id, body.video_ids)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        return {"recorded": count}

    @app.post("/feedback")
    def feedback(body: FeedbackInput) -> dict:
        try:
            recorded = store.record_feedback(
                body.request_id, body.user_id, body.video_id, body.action
            )
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        return {"recorded": recorded}

    return app


def __getattr__(name: str) -> FastAPI:
    """Build the default ``app`` on first access, not at import time.

    ``uvicorn feedback_loop_engine.api:app`` still works, but importing this module
    (e.g. for ``create_app`` in tests or another service) no longer creates a
    SQLite file in the current directory.
    """
    if name == "app":
        application = create_app()
        globals()["app"] = application
        return application
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, Field


class ProjectionEvent(BaseModel):
    event_id: UUID
    source: Literal["backend", "agent"]
    aggregate_type: Literal[
        "User",
        "Goal",
        "BodyMetric",
        "Meal",
        "Food",
        "Training",
        "Execution",
        "Session",
        "Run",
        "DailyHealth",
        "SleepSession",
        "DeviceWorkout",
    ]
    aggregate_id: str
    owner_id: str | None = None
    aggregate_version: int = Field(ge=1)
    operation: Literal["upsert", "delete"]
    occurred_at: datetime
    payload: dict[str, Any] = Field(default_factory=dict)
    schema_version: int = 1

    @property
    def key(self) -> str:
        return f"{self.source}:{self.aggregate_type}:{self.aggregate_id}"

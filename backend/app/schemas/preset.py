import json
from datetime import datetime
from uuid import UUID

from typing import Annotated

from pydantic import AfterValidator, BaseModel, ConfigDict, Field


def not_too_long(value: dict) -> dict:
    if len(json.dumps(value)) > 50_000:
        raise ValueError("The configuration is too long")
    return value


Config = Annotated[dict, AfterValidator(not_too_long)]


class PresetIn(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    description: str | None = Field(default=None, max_length=500)
    config_json: Config


class PresetPatch(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=100)
    description: str | None = Field(default=None, max_length=500)
    config_json: Config | None = None


class PresetOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    name: str
    description: str | None = None
    config_json: dict
    created_at: datetime
    updated_at: datetime

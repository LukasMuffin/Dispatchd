"""Request and response models for the HTTP API."""

import uuid
from datetime import datetime
from typing import Annotated, Any

from pydantic import AnyHttpUrl, BaseModel, Field, UrlConstraints


class TenantCreate(BaseModel):
    name: str = Field(min_length=1, max_length=200)


class Tenant(BaseModel):
    id: uuid.UUID
    name: str
    created_at: datetime


# http and https only, with a host. AnyHttpUrl already enforces both.
EndpointUrl = Annotated[AnyHttpUrl, UrlConstraints(max_length=2048)]


class EndpointCreate(BaseModel):
    url: EndpointUrl


class Endpoint(BaseModel):
    id: uuid.UUID
    url: str
    created_at: datetime


class EventCreate(BaseModel):
    type: str = Field(min_length=1, max_length=200)
    payload: dict[str, Any]


class EventAccepted(BaseModel):
    id: uuid.UUID
    type: str
    created_at: datetime

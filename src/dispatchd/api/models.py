"""Request and response models for the HTTP API."""

import uuid
from datetime import datetime

from pydantic import BaseModel, Field


class TenantCreate(BaseModel):
    name: str = Field(min_length=1, max_length=200)


class Tenant(BaseModel):
    id: uuid.UUID
    name: str
    created_at: datetime

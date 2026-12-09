# app/schemas/admin_analytics.py
import uuid
from decimal import Decimal
from pydantic import BaseModel, Field
from app.schemas.producer_analytics import TypeStats


class PlatformRevenueSummary(BaseModel):
    total_earnings: Decimal
    total_sales: int
    by_type: dict[str, TypeStats]
    by_provider: dict[str, Decimal]


class DailyRegistrationPoint(BaseModel):
    date: str  # YYYY-MM-DD (UTC)
    count: int


class UserGrowthStats(BaseModel):
    total_users: int
    new_users: int
    by_role: dict[str, int]
    daily_registrations: list[DailyRegistrationPoint] = Field(default_factory=list)


class TopContentItem(BaseModel):
    id: uuid.UUID
    title: str
    content_type: str
    thumbnail_url: str | None
    earnings: Decimal
    sales: int


class TopProducerItem(BaseModel):
    id: uuid.UUID
    full_name: str
    email: str
    total_earnings: Decimal
    total_sales: int

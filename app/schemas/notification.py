import uuid
from datetime import datetime

from pydantic import BaseModel


class NotificationResponse(BaseModel):
    id: uuid.UUID
    type: str
    title: str
    body: str
    data: dict
    read: bool
    read_at: datetime | None
    created_at: datetime

    model_config = {"from_attributes": True}

    @classmethod
    def from_row(cls, row) -> "NotificationResponse":
        return cls(
            id=row.id,
            type=row.type,
            title=row.title,
            body=row.body,
            data=row.data or {},
            read=row.read_at is not None,
            read_at=row.read_at,
            created_at=row.created_at,
        )

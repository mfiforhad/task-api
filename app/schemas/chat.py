from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator


class ChatRoomCreate(BaseModel):
    name: str = Field(min_length=1, max_length=100)

    @field_validator("name")
    @classmethod
    def name_must_not_be_blank(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("name cannot be blank")
        return value


class ChatRoomRead(BaseModel):
    id: UUID
    name: str
    created_by: UUID
    created_at: datetime

    model_config = ConfigDict(from_attributes=True)


class ChatMembershipRead(BaseModel):
    room_id: UUID
    joined: bool


class ChatMessageCreate(BaseModel):
    client_message_id: str = Field(min_length=1, max_length=64)
    content: str = Field(min_length=1, max_length=4000)

    @field_validator("content")
    @classmethod
    def content_must_not_be_blank(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("content cannot be blank")
        return value


class ChatMessageRead(BaseModel):
    id: UUID
    room_id: UUID
    sender_id: UUID
    client_message_id: str
    seq: int
    content: str
    created_at: datetime

    model_config = ConfigDict(from_attributes=True)


class ChatHistoryPage(BaseModel):
    items: list[ChatMessageRead]
    next_after_seq: int


class PresenceUser(BaseModel):
    id: UUID
    display_name: str


class PresenceRead(BaseModel):
    room_id: UUID
    users: list[PresenceUser]

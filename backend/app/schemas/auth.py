import uuid
from datetime import datetime
from typing import Literal

from pydantic import EmailStr, Field, model_validator

from app.core.rbac import RoleName
from app.models import PermissionEffect, ServerAccess, User
from app.schemas.common import ApiModel, StrictModel

# Length is the control that matters for passwords; composition rules are not imposed.
Password = Field(min_length=12, max_length=128)


class RegisterRequest(StrictModel):
    email: EmailStr
    password: str = Password
    full_name: str = Field(default="", max_length=200)


class LoginRequest(StrictModel):
    email: EmailStr
    password: str = Field(min_length=1, max_length=128)


class RefreshRequest(StrictModel):
    refresh_token: str = Field(min_length=16, max_length=256)


class TokenResponse(ApiModel):
    access_token: str
    refresh_token: str
    token_type: Literal["bearer"] = "bearer"  # noqa: S105 - a scheme name, not a secret
    expires_in: int


class UserOut(ApiModel):
    id: uuid.UUID
    email: str
    full_name: str
    role: str
    is_active: bool
    permissions: list[str]
    created_at: datetime

    @classmethod
    def from_user(cls, user: User) -> "UserOut":
        return cls(
            id=user.id,
            email=user.email,
            full_name=user.full_name,
            role=user.role.name,
            is_active=user.is_active,
            permissions=sorted(user.permission_names),
            created_at=user.created_at,
        )


class UserCreate(StrictModel):
    email: EmailStr
    password: str = Password
    full_name: str = Field(default="", max_length=200)
    role: RoleName = RoleName.VIEWER


class UserUpdate(StrictModel):
    role: RoleName | None = None
    is_active: bool | None = None
    full_name: str | None = Field(default=None, max_length=200)

    @model_validator(mode="after")
    def _at_least_one(self) -> "UserUpdate":
        if self.role is None and self.is_active is None and self.full_name is None:
            raise ValueError("At least one field must be provided")
        return self


class RoleOut(ApiModel):
    name: str
    description: str
    permissions: list[str]


class ServerGrantIn(StrictModel):
    access_level: ServerAccess


class ToolGrantIn(StrictModel):
    effect: PermissionEffect


class ServerGrantOut(ApiModel):
    server_id: uuid.UUID
    server_name: str
    access_level: str


class ToolGrantOut(ApiModel):
    tool_id: uuid.UUID
    tool_name: str
    server_id: uuid.UUID
    server_name: str
    effect: str


class UserGrantsOut(ApiModel):
    servers: list[ServerGrantOut]
    tools: list[ToolGrantOut]

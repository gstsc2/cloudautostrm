from pydantic import BaseModel, ConfigDict, Field


class PermissionOut(BaseModel):
    id: int
    code: str
    name: str
    description: str | None = None


class RoleOut(BaseModel):
    id: int
    name: str
    description: str | None = None
    permissions: list[PermissionOut] = []


class RoleCreateIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=2, max_length=64)
    description: str | None = Field(default=None, max_length=255)


class RoleUpdateIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    description: str | None = Field(default=None, max_length=255)


class RoleSetPermissionsIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    permission_ids: list[int] = Field(default_factory=list)

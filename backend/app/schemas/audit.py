from pydantic import BaseModel


class AuditEvent(BaseModel):
    seq: int
    timestamp_utc: str
    actor: str
    ip: str
    action: str
    description: str
    result: str


class AuditEventList(BaseModel):
    items: list[AuditEvent]
    total: int
    page: int
    page_size: int


class AuditVerifyResponse(BaseModel):
    intact: bool
    first_invalid_seq: int | None = None
    message: str

import hmac
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Header, Query, Response, status
from pydantic import BaseModel, ConfigDict, Field

from app.api.deps import ApiError
from app.core.config import Settings, get_settings
from app.services.detection import RULE_CANARYTOKEN, raise_alert

router = APIRouter(prefix="/webhooks", tags=["webhooks"])


def require_webhook_secret(
    settings: Annotated[Settings, Depends(get_settings)],
    header_secret: Annotated[str | None, Header(alias="X-Webhook-Secret")] = None,
    query_secret: Annotated[str | None, Query(alias="secret")] = None,
) -> None:
    expected = settings.canary_webhook_secret.get_secret_value()
    if not expected:
        raise ApiError(status.HTTP_404_NOT_FOUND, "Not found", "webhook_disabled")
    provided = header_secret or query_secret or ""
    if not hmac.compare_digest(provided.encode("utf-8"), expected.encode("utf-8")):
        raise ApiError(status.HTTP_401_UNAUTHORIZED, "Invalid webhook secret", "invalid_secret")


class CanarytokenPayload(BaseModel):
    """Canarytokens alert JSON; unknown fields are ignored. `manage_url` is accepted but never
    stored (it carries the token's management credentials)."""

    model_config = ConfigDict(extra="ignore")

    memo: str = Field(default="", max_length=1000)
    channel: str = Field(default="", max_length=100)
    time: str = Field(default="", max_length=100)
    src_ip: str = Field(default="", max_length=100)
    manage_url: str = Field(default="", max_length=2000)
    additional_data: dict[str, Any] | None = None


@router.post(
    "/canarytokens",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[Depends(require_webhook_secret)],
)
def canarytokens_webhook(body: CanarytokenPayload) -> Response:
    description = f"Canarytoken triggered via {body.channel or 'unknown channel'}"
    if body.memo:
        description += f": {body.memo}"
    if body.time:
        description += f" (token time: {body.time})"
    raise_alert(RULE_CANARYTOKEN, "canarytokens", body.src_ip or None, description)
    return Response(status_code=status.HTTP_204_NO_CONTENT)

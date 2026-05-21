import logging
from datetime import datetime

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from master.app.core.auth import UserPrincipal, require_user_principal
from master.app.core.responses import ok
from master.app.db.session import get_db
from master.app.services.api_token_service import ApiTokenService
from shared.timezone import parse_datetime_utc8

logger = logging.getLogger("master.api_token_routes")

router = APIRouter(prefix="/api/v1", tags=["api-token"])


class CreateApiTokenRequest(BaseModel):
    name: str | None = Field(default=None, max_length=128)
    expires_at: str | None = None


@router.post("/api-tokens")
def create_api_token(
    payload: CreateApiTokenRequest,
    principal: UserPrincipal = Depends(require_user_principal),
    db: Session = Depends(get_db),
):
    service = ApiTokenService(db)
    expires_at = None
    if payload.expires_at:
        expires_at = parse_datetime_utc8(payload.expires_at)
    data = service.create_token(
        principal=principal,
        name=payload.name,
        expires_at=expires_at,
    )
    return ok(data)


@router.get("/api-tokens")
def list_api_tokens(
    principal: UserPrincipal = Depends(require_user_principal),
    db: Session = Depends(get_db),
):
    service = ApiTokenService(db)
    data = service.list_tokens(principal)
    return ok(data)


@router.post("/api-tokens/{token_id}/deactivate")
def deactivate_api_token(
    token_id: int,
    principal: UserPrincipal = Depends(require_user_principal),
    db: Session = Depends(get_db),
):
    service = ApiTokenService(db)
    data = service.deactivate_token(token_id, principal)
    return ok(data)


@router.post("/api-tokens/{token_id}/activate")
def activate_api_token(
    token_id: int,
    principal: UserPrincipal = Depends(require_user_principal),
    db: Session = Depends(get_db),
):
    service = ApiTokenService(db)
    data = service.activate_token(token_id, principal)
    return ok(data)


@router.delete("/api-tokens/{token_id}")
def delete_api_token(
    token_id: int,
    principal: UserPrincipal = Depends(require_user_principal),
    db: Session = Depends(get_db),
):
    service = ApiTokenService(db)
    data = service.delete_token(token_id, principal)
    return ok(data)

import logging
from datetime import datetime

from sqlalchemy.orm import Session

from master.app.core.auth import UserPrincipal
from master.app.core.errors import AppError
from master.app.repositories.api_token_repo import ApiTokenRepository
from shared.timezone import isoformat_utc8

logger = logging.getLogger("master.api_token_service")


class ApiTokenService:
    def __init__(self, db: Session) -> None:
        self.db = db
        self.repo = ApiTokenRepository(db)

    def create_token(
        self,
        principal: UserPrincipal,
        name: str | None = None,
        expires_at: datetime | None = None,
    ) -> dict:
        row, raw_token = self.repo.create_token(
            user_id=principal.user_id,
            username=principal.username,
            name=name,
            expires_at=expires_at,
        )
        self.db.commit()
        return {
            "id": row.id,
            "token": raw_token,
            "token_prefix": row.token_prefix,
            "name": row.name,
            "is_active": row.is_active,
            "expires_at": isoformat_utc8(row.expires_at) if row.expires_at else None,
            "created_at": isoformat_utc8(row.created_at),
        }

    def list_tokens(self, principal: UserPrincipal) -> list[dict]:
        rows = self.repo.list_by_user(principal.user_id)
        return [
            {
                "id": row.id,
                "token": row.token_plain,
                "token_prefix": row.token_prefix,
                "name": row.name,
                "is_active": row.is_active,
                "last_used_at": isoformat_utc8(row.last_used_at) if row.last_used_at else None,
                "expires_at": isoformat_utc8(row.expires_at) if row.expires_at else None,
                "created_at": isoformat_utc8(row.created_at),
            }
            for row in rows
        ]

    def deactivate_token(self, token_id: int, principal: UserPrincipal) -> dict:
        row = self.repo.deactivate(token_id, principal.user_id)
        if row is None:
            raise AppError(code="RESOURCE_NOT_FOUND", message="token not found", status_code=404)
        self.db.commit()
        return {"id": row.id, "is_active": row.is_active}

    def activate_token(self, token_id: int, principal: UserPrincipal) -> dict:
        row = self.repo.activate(token_id, principal.user_id)
        if row is None:
            raise AppError(code="RESOURCE_NOT_FOUND", message="token not found", status_code=404)
        self.db.commit()
        return {"id": row.id, "is_active": row.is_active}

    def delete_token(self, token_id: int, principal: UserPrincipal) -> dict:
        deleted = self.repo.delete(token_id, principal.user_id)
        if not deleted:
            raise AppError(code="RESOURCE_NOT_FOUND", message="token not found", status_code=404)
        self.db.commit()
        return {"id": token_id, "deleted": True}

    def resolve_api_key(self, api_key: str) -> UserPrincipal:
        row = self.repo.validate_api_key(api_key)
        if row is None:
            raise AppError(code="AUTH_FAILED", message="invalid apiKey", status_code=401)
        self.repo.touch_last_used(row.id)
        self.db.commit()
        from master.app.core.auth import authenticate_user_principal
        return authenticate_user_principal(
            user_id=row.user_id,
            username=row.username,
            user_role="user",
            user_token="",
            auth_source="api_token",
        )

import hashlib
import secrets
from datetime import datetime

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from master.app.models.entities import ApiToken
from shared.timezone import now_utc


class ApiTokenRepository:
    def __init__(self, db: Session) -> None:
        self.db = db

    @staticmethod
    def hash_token(token: str) -> str:
        return hashlib.sha256(token.encode("utf-8")).hexdigest()

    @staticmethod
    def generate_token() -> tuple[str, str, str]:
        raw = secrets.token_urlsafe(48)
        token_hash = hashlib.sha256(raw.encode("utf-8")).hexdigest()
        prefix = raw[:8]
        return raw, token_hash, prefix

    def create_token(
        self,
        user_id: str,
        username: str | None = None,
        name: str | None = None,
        expires_at: datetime | None = None,
    ) -> tuple[ApiToken, str]:
        raw, token_hash, prefix = self.generate_token()
        row = ApiToken(
            token_hash=token_hash,
            token_prefix=prefix,
            token_plain=raw,
            name=name,
            user_id=user_id,
            username=username,
            is_active=True,
            expires_at=expires_at,
        )
        self.db.add(row)
        self.db.flush()
        return row, raw

    def get_by_hash(self, token_hash: str) -> ApiToken | None:
        return self.db.scalar(select(ApiToken).where(ApiToken.token_hash == token_hash))

    def find_by_api_key(self, api_key: str) -> ApiToken | None:
        token_hash = self.hash_token(api_key)
        return self.get_by_hash(token_hash)

    def list_by_user(self, user_id: str) -> list[ApiToken]:
        rows = self.db.execute(
            select(ApiToken)
            .where(ApiToken.user_id == user_id)
            .order_by(ApiToken.created_at.desc())
        ).scalars().all()
        return list(rows)

    def deactivate(self, token_id: int, user_id: str) -> ApiToken | None:
        row = self.db.scalar(
            select(ApiToken).where(ApiToken.id == token_id, ApiToken.user_id == user_id)
        )
        if row is None:
            return None
        row.is_active = False
        self.db.flush()
        return row

    def activate(self, token_id: int, user_id: str) -> ApiToken | None:
        row = self.db.scalar(
            select(ApiToken).where(ApiToken.id == token_id, ApiToken.user_id == user_id)
        )
        if row is None:
            return None
        row.is_active = True
        self.db.flush()
        return row

    def delete(self, token_id: int, user_id: str) -> bool:
        row = self.db.scalar(
            select(ApiToken).where(ApiToken.id == token_id, ApiToken.user_id == user_id)
        )
        if row is None:
            return False
        self.db.delete(row)
        self.db.flush()
        return True

    def touch_last_used(self, token_id: int) -> None:
        self.db.execute(
            update(ApiToken)
            .where(ApiToken.id == token_id)
            .values(last_used_at=now_utc())
        )
        self.db.flush()

    def validate_api_key(self, api_key: str) -> ApiToken | None:
        row = self.find_by_api_key(api_key)
        if row is None:
            return None
        if not row.is_active:
            return None
        if row.expires_at is not None and row.expires_at < now_utc():
            return None
        return row

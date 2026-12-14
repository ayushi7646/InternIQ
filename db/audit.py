import uuid
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from core.logging import request_id_var
from db.models import AuditLog


def record_audit(
    session: AsyncSession,
    *,
    org_id: uuid.UUID | None,
    user_id: uuid.UUID | None,
    action: str,
    target_type: str,
    target_id: str | uuid.UUID | None = None,
    detail: dict[str, Any] | None = None,
) -> None:
    """Add an audit row to the caller's transaction (committed with the action itself)."""
    session.add(
        AuditLog(
            org_id=org_id,
            user_id=user_id,
            action=action,
            target_type=target_type,
            target_id=str(target_id) if target_id else None,
            detail=detail,
            request_id=request_id_var.get(),
        )
    )

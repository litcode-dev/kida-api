"""Writing and reading the admin audit log."""
import uuid
from collections.abc import Iterable

from pydantic_core import to_jsonable_python
from sqlalchemy import func, inspect, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.models.admin_audit_log import AdminAction, AdminAuditLog
from app.models.drone_pad import Drone
from app.models.drum_kit import DrumKit
from app.models.loop import Loop
from app.models.user import User
from app.services.account_deletion_service import subject_hash

# Details somebody typed. They can hold anything, a person's name included (an
# AI loop is titled with its owner's prompt), so they are erased along with the
# account they were written about.
_FREE_TEXT_DETAILS = ("reason", "note", "title", "changes")


def record(
    db: AsyncSession,
    actor: User,
    action: AdminAction,
    *,
    target: User | None = None,
    **details,
) -> None:
    """Stage an audit row for the caller's transaction.

    Call it before the commit that makes the change, never after: the two then
    land together, and an action that fails or turns out to change nothing
    leaves no row. Details that are None are dropped. Do not pass names or
    emails of people; only the keys in ``_FREE_TEXT_DETAILS`` are erased when
    the target's account is.
    """
    _stage(db, actor, action, target.id if target else None, details)


def record_item(
    db: AsyncSession,
    actor: User,
    action: AdminAction,
    item: Loop | Drone | DrumKit,
    **details,
) -> None:
    """``record`` for content. The target is whoever owns the item."""
    _stage(
        db, actor, action, item.created_by,
        {"item_id": str(item.id), "title": item.title, **details},
    )


def record_item_edit(
    db: AsyncSession,
    actor: User,
    action: AdminAction,
    item: Loop | Drone | DrumKit,
    fields: Iterable[str],
    replaced: list[str],
) -> None:
    """Record the old and new value of each of ``fields`` that was changed.

    Reads the item's unsaved changes, so call it after setting them and before
    anything flushes. ``replaced`` names the files swapped for new ones. An edit
    that changed nothing leaves no row.
    """
    attrs = inspect(item).attrs
    changes = {}
    for field in fields:
        history = attrs[field].history
        if history.has_changes():
            changes[field] = {
                "from": history.deleted[0] if history.deleted else None,
                "to": history.added[0],
            }
    if changes or replaced:
        record_item(
            db, actor, action, item,
            changes=to_jsonable_python(changes) or None, replaced=replaced or None,
        )


def _stage(
    db: AsyncSession,
    actor: User,
    action: AdminAction,
    target_id: uuid.UUID | None,
    details: dict,
) -> None:
    db.add(
        AdminAuditLog(
            action=action.value,
            actor_id=actor.id,
            actor_hash=subject_hash(actor.id),
            actor_role=actor.role.value,
            target_user_id=target_id,
            target_hash=subject_hash(target_id) if target_id else None,
            details={k: v for k, v in details.items() if v is not None},
        )
    )


async def forget_target(db: AsyncSession, user_id: uuid.UUID) -> None:
    """Strip what identifies an account being deleted. Part of that transaction."""
    details = AdminAuditLog.details
    for key in _FREE_TEXT_DETAILS:
        details = details.op("-")(key)
    await db.execute(
        update(AdminAuditLog)
        .where(AdminAuditLog.target_user_id == user_id)
        .values(target_user_id=None, details=details)
        .execution_options(synchronize_session=False)
    )


def _person(user: User | None) -> dict | None:
    if user is None:
        return None
    return {"id": user.id, "full_name": user.full_name, "email": user.email}


async def list_logs(
    db: AsyncSession,
    *,
    page: int,
    page_size: int,
    action: AdminAction | None = None,
    actor_id: uuid.UUID | None = None,
    target_user_id: uuid.UUID | None = None,
) -> dict:
    """One page, newest first. People are matched by hash, so an id still finds
    its history after the account is deleted."""
    filters = []
    if action:
        filters.append(AdminAuditLog.action == action.value)
    if actor_id:
        filters.append(AdminAuditLog.actor_hash == subject_hash(actor_id))
    if target_user_id:
        filters.append(AdminAuditLog.target_hash == subject_hash(target_user_id))

    total = await db.scalar(
        select(func.count()).select_from(AdminAuditLog).where(*filters)
    )
    actor, target = aliased(User), aliased(User)
    rows = await db.execute(
        select(AdminAuditLog, actor, target)
        .outerjoin(actor, actor.id == AdminAuditLog.actor_id)
        .outerjoin(target, target.id == AdminAuditLog.target_user_id)
        .where(*filters)
        .order_by(AdminAuditLog.created_at.desc(), AdminAuditLog.id.desc())
        .offset((page - 1) * page_size)
        .limit(page_size)
    )
    return {
        "total": total,
        "page": page,
        "page_size": page_size,
        "items": [
            {
                "id": entry.id,
                "action": entry.action,
                "actor": _person(actor_row),
                "actor_role": entry.actor_role,
                "target": _person(target_row),
                "target_deleted": entry.target_hash is not None and target_row is None,
                "details": entry.details,
                "created_at": entry.created_at,
            }
            for entry, actor_row, target_row in rows.all()
        ],
    }

"""Producer analytics: SQL summaries and bounded, independently paged items."""
import uuid
from datetime import datetime
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.download import Download
from app.models.drone_pad import Drone, DronePad
from app.models.drum_kit import DrumKit
from app.models.loop import Loop
from app.models.purchase import Purchase
from app.schemas.producer_analytics import (
    AnalyticsItem, AnalyticsParams, AnalyticsSection, AnalyticsSummary, TypeStats,
)

_ZERO = Decimal("0")


def _activity(table, model, source, columns, from_dt, to_dt):
    """Join activity to an owned catalogue or page inside PostgreSQL."""
    if model is Drone:
        key = DronePad.drone_id
        query = select(*columns).select_from(table).join(
            DronePad, table.drone_pad_id == DronePad.id,
        )
    else:
        key = table.loop_id if model is Loop else table.drum_kit_id
        query = select(*columns).select_from(table)
    query = query.join(source, key == source.c.id)
    date = table.created_at if table is Purchase else table.downloaded_at
    if from_dt:
        query = query.where(date >= from_dt)
    if to_dt:
        query = query.where(date <= to_dt)
    return query, key


async def _section(
    db: AsyncSession, model, producer_id: uuid.UUID,
    from_dt: datetime | None, to_dt: datetime | None,
    page_number: int, page_size: int, cf_base: str,
) -> tuple[AnalyticsSection, TypeStats]:
    owned = select(model.id).where(model.created_by == producer_id).cte("owned")
    sales, _ = _activity(Purchase, model, owned, [
        func.coalesce(func.sum(Purchase.amount_paid), _ZERO).label("earnings"),
        func.count(Purchase.id).label("sales"),
    ], from_dt, to_dt)
    downloads, _ = _activity(Download, model, owned, [
        func.count(Download.id),
    ], from_dt, to_dt)
    sales = sales.subquery()
    totals = (await db.execute(select(
        sales.c.earnings, sales.c.sales,
        downloads.scalar_subquery().label("downloads"),
        select(func.count()).select_from(owned).scalar_subquery().label("total"),
    ))).one()

    thumbnail = model.thumbnail_url if model is Drone else model.thumbnail_s3_key
    page = (
        select(model.id, model.title, thumbnail.label("thumbnail"), model.created_at)
        .where(model.created_by == producer_id)
        .order_by(model.created_at.desc(), model.id.desc())
        .offset((page_number - 1) * page_size).limit(page_size)
        .cte("catalogue_page")
    )
    # These aggregates touch only the selected page; no catalogue-wide Python
    # maps or expanding lists of bind parameters are needed.
    earnings, key = _activity(Purchase, model, page, [
        func.coalesce(func.sum(Purchase.amount_paid), _ZERO).label("earnings"),
        func.count(Purchase.id).label("sales"),
    ], from_dt, to_dt)
    earnings = earnings.add_columns(key.label("item_id")).group_by(key).subquery()
    counts, key = _activity(Download, model, page, [
        func.count(Download.id).label("downloads"),
    ], from_dt, to_dt)
    counts = counts.add_columns(key.label("item_id")).group_by(key).subquery()
    rows = (await db.execute(
        select(
            page.c.id, page.c.title, page.c.thumbnail,
            func.coalesce(earnings.c.earnings, _ZERO).label("earnings"),
            func.coalesce(earnings.c.sales, 0).label("sales"),
            func.coalesce(counts.c.downloads, 0).label("downloads"),
        )
        .select_from(page)
        .outerjoin(earnings, earnings.c.item_id == page.c.id)
        .outerjoin(counts, counts.c.item_id == page.c.id)
        .order_by(page.c.created_at.desc(), page.c.id.desc())
    )).all()
    section = AnalyticsSection(
        items=[AnalyticsItem(
            id=row.id, title=row.title,
            thumbnail_url=f"{cf_base}/{row.thumbnail}" if row.thumbnail else None,
            earnings=row.earnings, sales=row.sales, downloads=row.downloads,
        ) for row in rows],
        total=totals.total, page=page_number, page_size=page_size,
    )
    return section, TypeStats(
        earnings=totals.earnings, sales=totals.sales, downloads=totals.downloads,
    )


async def get_producer_analytics(
    db: AsyncSession, producer_id: uuid.UUID, params: AnalyticsParams,
) -> dict:
    from app.config import get_settings

    cf_base = get_settings().s3_cloudfront_url.rstrip("/")
    from_dt, to_dt = params.resolve_window()
    sections, stats = {}, {}
    for name, model, page in (
        ("loops", Loop, params.loops_page),
        ("drones", Drone, params.drones_page),
        ("drum_kits", DrumKit, params.drum_kits_page),
    ):
        section, totals = await _section(
            db, model, producer_id, from_dt, to_dt, page, params.page_size, cf_base,
        )
        sections[name] = section.model_dump()
        stats[name] = totals
    summary = AnalyticsSummary(
        total_earnings=sum((v.earnings for v in stats.values()), _ZERO),
        total_sales=sum(v.sales for v in stats.values()),
        total_downloads=sum(v.downloads for v in stats.values()),
        by_type=stats,
    )
    return {
        "period": {
            "from": from_dt.date().isoformat() if from_dt else None,
            "to": to_dt.date().isoformat() if to_dt else None,
        },
        "summary": summary.model_dump(), **sections,
    }

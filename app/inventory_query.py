"""Paginated PostgreSQL reads for inventory endpoints."""

from __future__ import annotations

import math
from typing import Any

from sqlalchemy import DateTime, cast, func, literal_column, or_, select

from .admin_db_models import AdminDeploymentDB, AdminProjectDB, AdminRequestDB, AdminResourceDB
from .database import SessionLocal
from .filters import _timestamp, parse_date_range

# Fixed JSON keys keep expression indexes usable with generic prepared plans.
_REQUEST_DEPLOYMENT_ID = AdminRequestDB.payload[literal_column("'deploymentId'")].astext
_REQUEST_STATUS = AdminRequestDB.payload[literal_column("'status'")].astext

# vRA documents `sort=property,(asc|desc)` with a default of `createdAt,DESC` on these lists.
DEFAULT_SORT = ("createdAt,DESC",)
_SORT_FIELDS = {
    AdminDeploymentDB: {"id": "id", "name": "text", "createdAt": "date", "lastUpdatedAt": "date"},
    AdminResourceDB: {"id": "id", "name": "text", "createdAt": "date"},
    AdminRequestDB: {"id": "id", "createdAt": "date", "updatedAt": "date"},
}


def normalize_page(page: int, size: int, max_size: int | None = None) -> tuple[int, int]:
    page = max(page, 0)
    size = size if size > 0 else 20
    return page, min(size, max_size) if max_size is not None else size


def page_result(items: list, total: int, page: int, size: int) -> dict[str, Any]:
    total_pages = max(1, math.ceil(total / size))
    return {
        "content": items,
        "totalElements": total,
        "totalPages": total_pages,
        "number": page,
        "size": size,
        "numberOfElements": len(items),
        "empty": not items,
        "first": page == 0,
        "last": page >= total_pages - 1,
        "pageable": {"pageNumber": page, "pageSize": size, "offset": page * size},
    }


class UnsupportedSortError(ValueError):
    pass


def _sort_fields(sort: list[str], allowed: set[str]) -> list[tuple[str, bool]]:
    fields = []
    for criterion in sort:
        names = [part.strip() for part in criterion.split(",")]
        descending = False
        if len(names) > 1 and names[-1].lower() in {"asc", "desc"}:
            descending = names.pop().lower() == "desc"
        if not names or any(name not in allowed for name in names):
            raise UnsupportedSortError(f"Unsupported sort criterion: {criterion}")
        for name in names:
            fields.append((name, descending))
    return fields


def _order(model: type, sort: list[str] | None) -> list:
    allowed = _SORT_FIELDS[model]
    clauses = []
    for name, descending in _sort_fields(sort or DEFAULT_SORT, set(allowed)):
        if allowed[name] == "id":
            expression = model.id
        elif allowed[name] == "date":
            expression = cast(model.payload[name].astext, DateTime(timezone=True))
        else:
            expression = model.payload[name].astext
        clauses.append(expression.desc() if descending else expression.asc())
    # Equal dates must not swap between two page requests.
    clauses.append(model.id.asc())
    return clauses


def sort_documents(
    items: list[dict[str, Any]], sort: list[str] | None, date_fields: set[str],
) -> list[dict[str, Any]]:
    if not sort:
        return items
    fields = _sort_fields(sort, date_fields | {"id"})
    result = sorted(items, key=lambda item: item["id"])
    for name, descending in reversed(fields):
        result.sort(
            key=lambda item: item[name] if name == "id" else _timestamp(item[name]),
            reverse=descending,
        )
    return result


def _date_conditions(model: type, field: str, interval: str | None) -> list:
    start, end = parse_date_range(interval)
    if start is None and end is None:
        return []
    value = cast(model.payload[field].astext, DateTime(timezone=True))
    conditions = []
    if start is not None:
        conditions.append(value >= start)
    if end is not None:
        conditions.append(value <= end)
    return conditions


def _page(
    session, model: type, conditions: list, page: int, size: int, sort: list[str] | None = None,
) -> dict[str, Any]:
    order = _order(model, sort)
    total = session.scalar(select(func.count()).select_from(model).where(*conditions))
    items = session.execute(
        select(model.payload).where(*conditions).order_by(*order).limit(size).offset(page * size)
    ).scalars().all()
    return page_result(items, total, page, size)


def _pending_requests(session) -> list[dict[str, Any]]:
    return list(session.execute(
        select(AdminRequestDB.payload).where(
            _REQUEST_STATUS.in_(["PENDING", "INPROGRESS"])
        ).order_by(AdminRequestDB.id)
    ).scalars())


def deployments_page(
    page: int, size: int, deleted: bool, interval: str | None,
    include_resources: bool, include_pending: bool,
    *, created_interval: str | None = None, sort: list[str] | None = None,
) -> tuple[dict[str, Any], dict[str, dict[str, Any]], list[dict[str, Any]]]:
    deleted_value = AdminDeploymentDB.payload["deleted"].astext
    status = AdminDeploymentDB.payload["status"].astext
    is_deleted = func.coalesce(
        or_(
            deleted_value == "true",
            (~AdminDeploymentDB.payload.has_key("deleted") & (status == "DELETE_SUCCESSFUL")),
        ),
        False,
    )
    conditions = [is_deleted if deleted else ~is_deleted]
    conditions.extend(_date_conditions(AdminDeploymentDB, "lastUpdatedAt", interval))
    conditions.extend(_date_conditions(AdminDeploymentDB, "createdAt", created_interval))
    with SessionLocal.begin() as session:
        result = _page(session, AdminDeploymentDB, conditions, page, size, sort)
        resource_ids = [
            ref["id"] for deployment in result["content"]
            for ref in deployment.get("resources") or []
        ] if include_resources else []
        resources = {}
        if resource_ids:
            rows = session.execute(
                select(AdminResourceDB.id, AdminResourceDB.payload)
                .where(AdminResourceDB.id.in_(resource_ids))
            )
            resources = {row.id: row.payload for row in rows}
        pending = _pending_requests(session) if include_pending or include_resources else []
    return result, resources, pending


def resources_page(
    page: int, size: int, statuses: set[str] | None, interval: str | None,
    include_pending: bool, *, sort: list[str] | None = None,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    conditions = _date_conditions(AdminResourceDB, "createdAt", interval)
    if statuses is not None:
        conditions.append(AdminResourceDB.payload["syncStatus"].astext.in_(statuses))
    with SessionLocal.begin() as session:
        result = _page(session, AdminResourceDB, conditions, page, size, sort)
        pending = _pending_requests(session) if include_pending else []
    return result, pending


def object_payload(model: type, identity: str) -> dict[str, Any] | None:
    with SessionLocal() as session:
        return session.scalar(select(model.payload).where(model.id == identity))


def projects_page(top: int, skip: int) -> dict[str, Any]:
    with SessionLocal() as session:
        total = session.execute(select(func.count()).select_from(AdminProjectDB)).scalar_one()
        items = list(session.scalars(select(AdminProjectDB.payload).order_by(AdminProjectDB.id)
                                     .offset(skip).limit(top)))
        return {"content": items, "totalElements": total, "numberOfElements": len(items)}


def counts() -> dict[str, int]:
    with SessionLocal() as session:
        return {
            name: session.execute(select(func.count()).select_from(model)).scalar_one()
            for name, model in (
                ("deployments", AdminDeploymentDB),
                ("resources", AdminResourceDB),
                ("requests", AdminRequestDB),
            )
        }


def requests_page(
    deployment_id: str, page: int, size: int, sort: list[str] | None = None,
) -> dict[str, Any] | None:
    with SessionLocal.begin() as session:
        deployment = session.scalar(select(AdminDeploymentDB.payload).where(AdminDeploymentDB.id == deployment_id))
        if deployment is None or deployment.get("deleted") is True:
            return None
        conditions = [
            _REQUEST_DEPLOYMENT_ID == deployment_id,
            func.coalesce(AdminRequestDB.payload["deleted"].astext, "false") != "true",
        ]
        return _page(session, AdminRequestDB, conditions, page, size, sort)

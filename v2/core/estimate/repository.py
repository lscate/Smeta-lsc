"""Persistence for editable estimates shared by every client."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import Engine, insert, select, update

from v2.db.schema import estimate_revisions, estimates


def _now() -> str:
    return datetime.now(UTC).isoformat()


def create(
    engine: Engine, brief: dict[str, Any], result: dict[str, Any], rules_version: str = "",
    edits: list[dict[str, Any]] | None = None, reason: str = "created",
) -> int:
    now = _now()
    with engine.begin() as connection:
        estimate_id = connection.execute(insert(estimates).values(
            brief_json=json.dumps(brief, ensure_ascii=False),
            rules_version=rules_version,
            result_json=json.dumps(result, ensure_ascii=False),
            created_at=now, updated_at=now,
        )).inserted_primary_key[0]
        connection.execute(insert(estimate_revisions).values(
            estimate_id=estimate_id,
            result_json=json.dumps({"brief": brief, "edits": edits or [], "rules_version": rules_version},
                                   ensure_ascii=False),
            reason=reason, created_at=now,
        ))
    return int(estimate_id)


def get(engine: Engine, estimate_id: int) -> dict[str, Any] | None:
    with engine.connect() as connection:
        row = connection.execute(select(estimates).where(estimates.c.id == estimate_id)).first()
        if row is None:
            return None
        revisions = connection.execute(
            select(estimate_revisions.c.id, estimate_revisions.c.reason,
                   estimate_revisions.c.created_at)
            .where(estimate_revisions.c.estimate_id == estimate_id)
            .order_by(estimate_revisions.c.id)
        ).all()
        latest = connection.execute(
            select(estimate_revisions.c.result_json).where(
                estimate_revisions.c.estimate_id == estimate_id
            ).order_by(estimate_revisions.c.id.desc()).limit(1)
        ).scalar_one_or_none()
    meta = json.loads(latest) if latest else {"edits": []}
    return {
        "id": row.id,
        "brief": json.loads(row.brief_json),
        "result": json.loads(row.result_json),
        "rules_version": row.rules_version,
        "edits": meta.get("edits", []),
        "revisions": [dict(revision._mapping) for revision in revisions],
    }


def add_revision(
    engine: Engine, estimate_id: int, brief: dict[str, Any], edits: list[dict[str, Any]],
    result: dict[str, Any], reason: str = "edit", rules_version: str = "",
) -> bool:
    now = _now()
    with engine.begin() as connection:
        exists = connection.execute(select(estimates.c.id).where(estimates.c.id == estimate_id)).first()
        if exists is None:
            return False
        connection.execute(insert(estimate_revisions).values(
            estimate_id=estimate_id,
            result_json=json.dumps({"brief": brief, "edits": edits, "rules_version": rules_version}, ensure_ascii=False),
            reason=reason, created_at=now,
        ))
        stale = connection.execute(
            select(estimate_revisions.c.id).where(
                estimate_revisions.c.estimate_id == estimate_id
            ).order_by(estimate_revisions.c.id.desc()).offset(11)
        ).scalars().all()
        if stale:
            connection.execute(estimate_revisions.delete().where(estimate_revisions.c.id.in_(stale)))
        connection.execute(update(estimates).where(estimates.c.id == estimate_id).values(
            brief_json=json.dumps(brief, ensure_ascii=False),
            rules_version=rules_version,
            result_json=json.dumps(result, ensure_ascii=False), updated_at=now,
        ))
    return True


def set_result(engine: Engine, estimate_id: int, result: dict[str, Any]) -> None:
    with engine.begin() as connection:
        connection.execute(update(estimates).where(estimates.c.id == estimate_id).values(
            result_json=json.dumps(result, ensure_ascii=False), updated_at=_now(),
        ))


def undo(engine: Engine, estimate_id: int) -> dict[str, Any] | None:
    """Remove the latest revision and restore the preceding brief/edit log."""
    with engine.begin() as connection:
        rows = connection.execute(
            select(estimate_revisions).where(estimate_revisions.c.estimate_id == estimate_id)
            .order_by(estimate_revisions.c.id.desc()).limit(2)
        ).all()
        if len(rows) < 2:
            return None
        connection.execute(estimate_revisions.delete().where(estimate_revisions.c.id == rows[0].id))
        prior = json.loads(rows[1].result_json)
        current = connection.execute(select(estimates).where(estimates.c.id == estimate_id)).first()
        if current is None:
            return None
        connection.execute(update(estimates).where(estimates.c.id == estimate_id).values(
            brief_json=json.dumps(prior["brief"], ensure_ascii=False),
            rules_version=prior.get("rules_version", current.rules_version),
            updated_at=_now(),
        ))
        return {"brief": prior["brief"], "edits": prior["edits"],
                "rules_version": prior.get("rules_version", current.rules_version)}

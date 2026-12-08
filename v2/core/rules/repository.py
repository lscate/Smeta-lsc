"""Versioned storage of the norms and the slot templates.

One monotonic version covers both tables. An estimate stores a single `rules_version`,
and reproducing it a month later has to bring back the norms **and** the composition it
was built with; two independent counters would make that a guess.

Both tables are append-only and sparse: a save writes only the groups that actually
changed, and reading version `V` takes, per key, the newest row with version ≤ `V`. So
`v0007` is a complete set of rules even when it physically contains one row.

Nothing is written without passing `validation`: a template whose shares do not add up to
one would break инвариант I8 on the first plan built with it, and the place to catch that
is the save, not the estimate.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal

from sqlalchemy import Engine, func, insert, select

from v2.core.formats import EventFormat
from v2.core.rules.defaults import default_rules, default_templates
from v2.core.rules.models import RULE_KEYS, FormatTemplate, RuleSet, SlotSpec
from v2.core.rules.validation import ValidationResult, validate_rules, validate_template
from v2.db.schema import (
    VERSION_PREFIX,
    format_templates,
    rules,
    rules_versions,
    version_label,
    version_seq,
)

_VERSION_SEQ = version_seq(rules_versions.c.version)


class RulesInvalid(ValueError):
    """A save that was refused. Carries the findings so the API can show all of them."""

    def __init__(self, result: ValidationResult) -> None:
        self.result = result
        super().__init__("; ".join(finding.message for finding in result.errors))


@dataclass(frozen=True, slots=True)
class RulesVersion:
    version: str
    created_at: str
    author: str
    note: str


@dataclass(frozen=True, slots=True)
class SaveResult:
    """`created` is false when the payload matched what was already stored.

    Same rule as the catalog import: a save that changes nothing must not invent a
    version, otherwise every estimate points at a different one for no reason.
    """

    version: str
    created: bool
    changed: list[str]


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def current_version(engine: Engine) -> str | None:
    with engine.connect() as connection:
        return connection.execute(
            select(rules_versions.c.version).order_by(_VERSION_SEQ.desc()).limit(1)
        ).scalar_one_or_none()


def list_versions(engine: Engine) -> list[RulesVersion]:
    with engine.connect() as connection:
        rows = connection.execute(
            select(rules_versions).order_by(_VERSION_SEQ.desc())
        ).all()
    return [
        RulesVersion(
            version=row._mapping["version"],
            created_at=row._mapping["created_at"],
            author=row._mapping["author"],
            note=row._mapping["note"],
        )
        for row in rows
    ]


def get_version(engine: Engine, version: str) -> RulesVersion | None:
    return next((item for item in list_versions(engine) if item.version == version), None)


def _next_version(engine: Engine) -> str:
    with engine.connect() as connection:
        last = connection.execute(select(func.max(_VERSION_SEQ))).scalar_one_or_none()
    return version_label((last or 0) + 1)


def _seq(version: str) -> int:
    return int(version[len(VERSION_PREFIX):])


def _latest_per_key(engine: Engine, table, key_column, version: str | None) -> dict[str, dict]:
    """Newest row per key at or before `version` — the sparse read.

    The tables hold a handful of rows per version, so the collapse happens in Python:
    a correlated MAX() subquery would read the same way as this loop and be harder to
    follow when a version turns out to be missing a key.
    """
    with engine.connect() as connection:
        statement = select(table).order_by(version_seq(table.c.version).asc())
        if version is not None:
            statement = statement.where(version_seq(table.c.version) <= _seq(version))
        rows = connection.execute(statement).all()
    latest: dict[str, dict] = {}
    for row in rows:
        mapping = dict(row._mapping)
        latest[mapping[key_column]] = mapping
    return latest


# ------------------------------------------------------------------------ норм ы ------


def load_rules(engine: Engine, version: str | None = None) -> RuleSet:
    """The `RuleSet` as of `version` (the newest one by default).

    Missing keys fall back to the defaults: that is what makes an older version readable
    after a new group of norms is introduced, instead of failing to load.
    """
    stored = _latest_per_key(engine, rules, "key", version)
    payload = {
        key: json.loads(row["value_json"]) for key, row in stored.items() if key in RULE_KEYS
    }
    if not payload:
        return default_rules()
    return RuleSet.model_validate({**default_rules().model_dump(mode="json"), **payload})


def save_rules(
    engine: Engine, ruleset: RuleSet, *, author: str = "", note: str = ""
) -> SaveResult:
    result = validate_rules(ruleset)
    if not result.ok:
        raise RulesInvalid(result)

    stored = load_rules(engine)
    # Compared as models, not as their JSON: a YAML round trip writes `0.10` as `0.1`,
    # and `Decimal("0.1") == Decimal("0.10")`, while the two strings are not equal. By
    # the string a save of untouched YAML would look like a change of three groups.
    after = ruleset.model_dump(mode="json")
    changed = [key for key in RULE_KEYS if getattr(stored, key) != getattr(ruleset, key)]
    existing = current_version(engine)
    if not changed and existing is not None:
        return SaveResult(version=existing, created=False, changed=[])

    version = _next_version(engine)
    stamp = _now()
    with engine.begin() as connection:
        connection.execute(
            insert(rules_versions).values(
                version=version, created_at=stamp, author=author, note=note
            )
        )
        for key in changed or list(RULE_KEYS):
            connection.execute(
                insert(rules).values(
                    key=key,
                    version=version,
                    value_json=json.dumps(after[key], ensure_ascii=False, sort_keys=True),
                    created_at=stamp,
                )
            )
    return SaveResult(version=version, created=True, changed=changed or list(RULE_KEYS))


# --------------------------------------------------------------------- шаблоны --------


def _row_to_template(mapping: dict) -> FormatTemplate:
    return FormatTemplate(
        format=EventFormat(mapping["format"]),
        slots=[SlotSpec.model_validate(slot) for slot in json.loads(mapping["slots_json"])],
        default_grams_per_guest=Decimal(mapping["default_grams"]),
        note=mapping["note"],
    )


def load_templates(engine: Engine, version: str | None = None) -> dict[EventFormat, FormatTemplate]:
    stored = _latest_per_key(engine, format_templates, "format", version)
    loaded = {
        EventFormat(key): _row_to_template(row)
        for key, row in stored.items()
        if key in set(EventFormat)
    }
    # Same fallback as the norms: a format whose template has never been saved reads as
    # its default, so an old version stays loadable after a new format is introduced.
    return {**default_templates(), **loaded}


def load_template(
    engine: Engine, event_format: EventFormat, version: str | None = None
) -> FormatTemplate:
    return load_templates(engine, version)[event_format]


def save_template(
    engine: Engine, template: FormatTemplate, *, author: str = "", note: str = ""
) -> SaveResult:
    result = validate_template(template)
    if not result.ok:
        raise RulesInvalid(result)

    stored = load_template(engine, template.format)
    existing = current_version(engine)
    if stored == template and existing is not None:
        return SaveResult(version=existing, created=False, changed=[])

    version = _next_version(engine)
    stamp = _now()
    with engine.begin() as connection:
        connection.execute(
            insert(rules_versions).values(
                version=version, created_at=stamp, author=author, note=note
            )
        )
        connection.execute(
            insert(format_templates).values(
                format=template.format.value,
                version=version,
                slots_json=json.dumps(
                    [slot.model_dump(mode="json") for slot in template.slots],
                    ensure_ascii=False,
                ),
                default_grams=str(template.default_grams_per_guest),
                note=template.note,
                created_at=stamp,
            )
        )
    return SaveResult(version=version, created=True, changed=[template.format.value])


# ------------------------------------------------------------------------ seed --------


def seed(
    engine: Engine, *, author: str = "система", note: str = "", force: bool = False
) -> str | None:
    """Write the initial version from `defaults`. Idempotent: does nothing twice.

    After this, `defaults.py` is history — every read goes to the database, which is what
    makes «состав фуршета меняется правкой шаблона» true.

    `force` пишет defaults поверх — следующей версией, не затирая прошлые. Нужен ровно
    тогда, когда нормы меняет не менеджер, а ответ заказчика: правки 2026-09-19 иначе
    остались бы в коде и не дошли бы до базы, в которой уже есть своя версия.
    """
    current = current_version(engine)
    if current is not None and not force:
        return None
    version = _next_version(engine) if current is not None else version_label(1)
    stamp = _now()
    ruleset = default_rules()
    templates = default_templates()
    with engine.begin() as connection:
        connection.execute(
            insert(rules_versions).values(
                version=version,
                created_at=stamp,
                author=author,
                note=note or "Нормы v1 и шаблоны слотов четырёх форматов",
            )
        )
        payload = ruleset.model_dump(mode="json")
        for key in RULE_KEYS:
            connection.execute(
                insert(rules).values(
                    key=key,
                    version=version,
                    value_json=json.dumps(payload[key], ensure_ascii=False, sort_keys=True),
                    created_at=stamp,
                )
            )
        for event_format, template in templates.items():
            connection.execute(
                insert(format_templates).values(
                    format=event_format.value,
                    version=version,
                    slots_json=json.dumps(
                        [slot.model_dump(mode="json") for slot in template.slots],
                        ensure_ascii=False,
                    ),
                    default_grams=str(template.default_grams_per_guest),
                    note=template.note,
                    created_at=stamp,
                )
            )
    return version

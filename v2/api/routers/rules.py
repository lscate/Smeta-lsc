"""`/api/rules` — the endpoints behind the rules page (06-api.md, «Правила»).

No business logic lives here. The router decodes a payload (structured or YAML), hands it
to `core.rules`, and turns the result into DTOs. The one thing it is allowed to decide is
the HTTP shape of a refusal: an invalid template is `422` with every finding, not a
`500`, because the manager has to see all of them at once and fix them in one pass.
"""

from __future__ import annotations

from dataclasses import asdict
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import ValidationError
from sqlalchemy import Engine

from v2.api.deps import get_engine
from v2.api.schemas.rules import (
    FindingOut,
    RuleFieldOut,
    RuleGroupOut,
    RulesIn,
    RulesOut,
    SaveOut,
    SlotPoolOut,
    TemplateIn,
    TemplateOut,
    TemplatesOut,
    TemplateSummaryOut,
    ValidationOut,
    VersionOut,
)
from v2.core.formats import EventFormat, title
from v2.core.rules import pools as pool_reader
from v2.core.rules import repository as repo
from v2.core.rules import yaml_io
from v2.core.rules.models import RULE_GROUP_TITLES, RULE_KEYS, FormatTemplate, RuleSet
from v2.core.rules.validation import Finding, ValidationResult, validate_rules, validate_template

router = APIRouter(prefix="/api/rules", tags=["rules"])

EngineDep = Annotated[Engine, Depends(get_engine)]


def _invalid(code: str, message: str, **details: Any) -> HTTPException:
    return HTTPException(status_code=422, detail={"code": code, "message": message, **details})


def _findings_out(findings: list[Finding]) -> list[FindingOut]:
    return [
        FindingOut(
            code=finding.code,
            severity=finding.severity,
            message=finding.message,
            slot=finding.slot,
            payload=finding.payload,
        )
        for finding in findings
    ]


def _validation_out(result: ValidationResult, extra: list[Finding] | None = None) -> ValidationOut:
    findings = [*result.findings, *(extra or [])]
    return ValidationOut(
        ok=not any(finding.severity == "error" for finding in findings),
        weight_share_total=str(result.weight_share_total),
        findings=_findings_out(findings),
    )


def _payload(structured: dict[str, Any] | None, text: str | None, field: str) -> dict[str, Any]:
    """One of the two input shapes, decoded. Both empty is a client bug, not a save."""
    if structured is None and text is None:
        raise _invalid("PAYLOAD_MISSING", f"Не передано ни {field}, ни yaml")
    if text is not None:
        try:
            decoded = yaml_io.load(text)
        except ValueError as error:
            raise _invalid("YAML_INVALID", str(error)) from None
        if not isinstance(decoded, dict):
            raise _invalid("YAML_INVALID", "YAML должен описывать объект, а не список или скаляр")
        return decoded
    return structured  # type: ignore[return-value]


def _readable(error: ValidationError) -> str:
    """Pydantic's own text is a multi-line dump with URLs; a manager needs the fields."""
    return "; ".join(
        f"{'.'.join(str(part) for part in item['loc'])}: {item['msg']}"
        for item in error.errors()
    )


def _refuse(error: repo.RulesInvalid) -> HTTPException:
    return _invalid(
        "RULES_INVALID",
        "Правила не сохранены: есть ошибки",
        findings=[asdict(finding) for finding in error.result.findings],
    )


# ------------------------------------------------------------------------ норм ы ------


def _rule_groups() -> list[RuleGroupOut]:
    """Titles, units and v1 values straight from the model's field metadata.

    Declared once in `core.rules.models` and read here, so a new norm shows up on the page
    with its explanation instead of needing a second table to be kept in sync.
    """
    groups: list[RuleGroupOut] = []
    for key in RULE_KEYS:
        annotation = RuleSet.model_fields[key].annotation
        fields: list[RuleFieldOut] = []
        for name, info in annotation.model_fields.items():  # type: ignore[union-attr]
            extra = info.json_schema_extra or {}
            fields.append(
                RuleFieldOut(
                    name=name,
                    description=info.description or "",
                    unit=str(extra.get("unit") or ""),
                    v1=extra.get("v1"),
                )
            )
        groups.append(
            RuleGroupOut(key=key, title=RULE_GROUP_TITLES.get(key, key), fields=fields)
        )
    return groups


def _rules_out(engine: Engine, ruleset: RuleSet) -> RulesOut:
    version = repo.current_version(engine)
    meta = repo.get_version(engine, version) if version else None
    payload = ruleset.model_dump(mode="json")
    return RulesOut(
        version=version,
        created_at=meta.created_at if meta else None,
        author=meta.author if meta else "",
        note=meta.note if meta else "",
        rules=payload,
        yaml=yaml_io.dump(ruleset.model_dump()),
        groups=_rule_groups(),
        validation=_validation_out(validate_rules(ruleset)),
    )


@router.get("", response_model=RulesOut)
def get_rules(engine: EngineDep) -> RulesOut:
    return _rules_out(engine, repo.load_rules(engine))


@router.put("", response_model=SaveOut)
def put_rules(engine: EngineDep, payload: RulesIn) -> SaveOut:
    decoded = _payload(payload.rules, payload.yaml, "rules")
    try:
        ruleset = RuleSet.model_validate(decoded)
    except ValidationError as error:
        raise _invalid("RULES_MALFORMED", f"Правила не разобраны — {_readable(error)}") from None
    try:
        saved = repo.save_rules(engine, ruleset, author=payload.author, note=payload.note)
    except repo.RulesInvalid as error:
        raise _refuse(error) from None
    return SaveOut(version=saved.version, created=saved.created, changed=saved.changed)


@router.get("/versions", response_model=list[VersionOut])
def get_versions(engine: EngineDep) -> list[VersionOut]:
    return [VersionOut(**asdict(version)) for version in repo.list_versions(engine)]


# --------------------------------------------------------------------- шаблоны --------


def _template_out(engine: Engine, template: FormatTemplate) -> TemplateOut:
    result = validate_template(template)
    pools = pool_reader.template_pools(engine, template)
    extra = pool_reader.pool_findings(pools, template)
    return TemplateOut(
        version=repo.current_version(engine),
        format=template.format.value,
        title=title(template.format),
        template=template.model_dump(mode="json"),
        yaml=yaml_io.dump(template.model_dump()),
        validation=_validation_out(result, extra),
        pools=[
            SlotPoolOut(
                slot=pool.slot,
                size=pool.size,
                min=None if pool.minimum is None else str(pool.minimum),
                median=None if pool.median is None else str(pool.median),
                max=None if pool.maximum is None else str(pool.maximum),
            )
            for pool in pools.values()
        ],
    )


@router.get("/templates", response_model=TemplatesOut)
def get_templates(engine: EngineDep) -> TemplatesOut:
    templates = repo.load_templates(engine)
    return TemplatesOut(
        version=repo.current_version(engine),
        templates=[
            TemplateSummaryOut(
                format=event_format.value,
                title=title(event_format),
                slots=len(template.slots),
                weight_share_total=str(template.weight_share_total),
                default_grams_per_guest=str(template.default_grams_per_guest),
                ok=validate_template(template).ok,
            )
            for event_format, template in templates.items()
        ],
    )


@router.get("/templates/{event_format}", response_model=TemplateOut)
def get_template(engine: EngineDep, event_format: EventFormat) -> TemplateOut:
    return _template_out(engine, repo.load_template(engine, event_format))


def _decode_template(
    event_format: EventFormat, structured: dict[str, Any] | None, text: str | None
) -> FormatTemplate:
    decoded = _payload(structured, text, "template")
    # The path wins over the body: saving «фуршет» into the banquet because a copied YAML
    # still said `format: buffet` is the kind of mistake no version history undoes.
    decoded = {**decoded, "format": event_format.value}
    try:
        return FormatTemplate.model_validate(decoded)
    except ValidationError as error:
        raise _invalid("TEMPLATE_MALFORMED", f"Шаблон не разобран — {_readable(error)}") from None


@router.put("/templates/{event_format}", response_model=SaveOut)
def put_template(engine: EngineDep, event_format: EventFormat, payload: TemplateIn) -> SaveOut:
    template = _decode_template(event_format, payload.template, payload.yaml)
    try:
        saved = repo.save_template(engine, template, author=payload.author, note=payload.note)
    except repo.RulesInvalid as error:
        raise _refuse(error) from None
    return SaveOut(version=saved.version, created=saved.created, changed=saved.changed)


@router.post("/templates/{event_format}/validate", response_model=TemplateOut)
def validate_draft(engine: EngineDep, event_format: EventFormat, payload: TemplateIn) -> TemplateOut:
    """Check a draft without saving — what the editor calls while the manager types.

    Not in 06-api.md: `dry-run` there runs reference briefs through the pipeline, which
    does not exist until stage 3. This is the part that can be answered today, and the
    part the Σ highlighting needs to be authoritative rather than a second implementation
    of the same sum in JavaScript.
    """
    return _template_out(engine, _decode_template(event_format, payload.template, payload.yaml))

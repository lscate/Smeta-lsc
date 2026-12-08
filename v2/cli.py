"""Command line of v2: catalog, rules, `plan` and `serve`.

`grid-run` executes the default format × budget × weight regression matrix.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from v2.api.deps import get_engine, get_settings
from v2.core.catalog import repository as repo
from v2.core.catalog.importer import current_version, import_catalog, reapply_exclusions
from v2.core.formats import EventFormat, title
from v2.core.rules import repository as rules_repo
from v2.core.rules import yaml_io
from v2.core.rules.pools import pool_findings, template_pools
from v2.core.rules.validation import validate_template


def _import(args: argparse.Namespace) -> int:
    settings = get_settings()
    engine = get_engine()
    path = Path(args.csv) if args.csv else settings.absolute(settings.menu_csv_path)
    # Порог «блюдо или ингредиент» — норма из правил, а не число в импортёре.
    diff = import_catalog(
        engine,
        path,
        force=args.force,
        note=args.note,
        min_dish_output=rules_repo.load_rules(engine).catalog.min_dish_output,
    )
    if not diff.created_version:
        print(f"Каталог не изменился ({diff.rows_total} строк), версия прежняя: {diff.version}")
    else:
        print(
            f"Версия {diff.version}: всего {diff.rows_total}, "
            f"добавлено {len(diff.added)}, обновлено {len(diff.updated)}, "
            f"удалено {len(diff.removed)}, без изменений {diff.unchanged}"
        )
    for warning in diff.warnings:
        print(f"  ! {warning['code']} #{warning['item_id']} {warning['name']}: {warning['message']}")
    return 0


def _reapply(_args: argparse.Namespace) -> int:
    changed = reapply_exclusions(get_engine())
    print(f"Стоп-лист переприменён, изменено строк: {changed}")
    return 0


def _stats(args: argparse.Namespace) -> int:
    engine = get_engine()
    version = current_version(engine)
    if version is None:
        print("Каталог не импортирован: сначала `python -m v2.cli import-catalog`", file=sys.stderr)
        return 1
    print(f"Каталог {version}")
    header = f"{'Пул':<22}{'n':>6}" + "".join(f"{f'p{p:02d}':>10}" for p in repo.PERCENTILES)
    print(header)
    for pool in repo.food_pools(engine, auto_selectable_only=args.auto_only):
        if not pool.count:
            continue
        # Печатаются все четыре знака, с которыми значение и хранится: округление до
        # копеек превращало 2,175 в 2,17 и делало порог достижимости зависимым от
        # правила округления (08-roadmap.md, решение от 2026-09-17).
        values = "".join(f"{pool.percentiles[p]:>10}" for p in repo.PERCENTILES)
        print(f"{pool.pool:<22}{pool.count:>6}{values}")
    return 0


def _seed_rules(args: argparse.Namespace) -> int:
    version = rules_repo.seed(get_engine(), note=args.note, force=args.force)
    if version is None:
        print(f"Правила уже есть, текущая версия {rules_repo.current_version(get_engine())}")
        print("Перезаписать нормы и шаблоны из кода: seed-rules --force")
    elif args.force:
        print(f"Нормы и шаблоны из кода записаны версией {version}")
    else:
        print(f"Начальная версия правил {version}: нормы v1 и шаблоны четырёх форматов")
    return 0


def _rules(args: argparse.Namespace) -> int:
    """Шаблон или нормы в том же YAML, что показывает страница `/rules`."""
    engine = get_engine()
    version = rules_repo.current_version(engine)
    if version is None:
        print("Правил нет: сначала `python -m v2.cli seed-rules`", file=sys.stderr)
        return 1
    if args.format is None:
        print(yaml_io.dump(rules_repo.load_rules(engine, args.version).model_dump()), end="")
        return 0
    template = rules_repo.load_template(engine, EventFormat(args.format), args.version)
    print(yaml_io.dump(template.model_dump()), end="")
    return 0


def _check_rules(_args: argparse.Namespace) -> int:
    """Проверить все шаблоны против живого каталога. Пустой обязательный слот — ошибка."""
    engine = get_engine()
    failed = False
    for event_format in EventFormat:
        template = rules_repo.load_template(engine, event_format)
        result = validate_template(template)
        pools = template_pools(engine, template)
        findings = [*result.findings, *pool_findings(pools, template)]
        errors = [finding for finding in findings if finding.severity == "error"]
        failed = failed or bool(errors)
        mark = "ошибки" if errors else "ок"
        print(
            f"{title(event_format):<12} слотов {len(template.slots):>2}  "
            f"Σ {template.weight_share_total}  {mark}"
        )
        for slot in template.slots:
            pool = pools[slot.key]
            print(
                f"    {slot.key:<14} {slot.kind:<7} доля {slot.weight_share} "
                f"видов {slot.count.target}  пул {pool.size}"
            )
        for finding in findings:
            where = f" [{finding.slot}]" if finding.slot else ""
            print(f"    ! {finding.severity} {finding.code}{where}: {finding.message}")
    return 1 if failed else 0


def _plan(args: argparse.Namespace) -> int:
    """Бриф из YAML → смета, диагнозы и инварианты. Без веба и без LLM."""
    from v2.core.planning.brief import Brief, BriefIncomplete
    from v2.core.planning.context import load_context
    from v2.core.planning.pipeline import plan

    try:
        brief = Brief.model_validate(yaml_io.load(Path(args.brief).read_text(encoding="utf-8")))
    except (OSError, ValueError) as error:
        print(f"Бриф не прочитан: {error}", file=sys.stderr)
        return 2
    engine = get_engine()
    context = load_context(engine, brief.formats or None, rules_version=args.rules_version)
    try:
        result = plan(brief, context, seed=args.seed)
    except BriefIncomplete as error:
        print(f"{error}", file=sys.stderr)
        return 2

    t = result.targets
    print(
        f"Каталог {result.catalog_version}, правила {result.rules_version}, "
        f"seed {result.normalized.seed}, отпечаток {result.fingerprint}"
    )
    if t is not None:
        print(
            f"Цель: {t.weight_target} г ({t.weight_band[0]:.0f}…{t.weight_band[1]:.0f}), "
            f"бюджет {t.budget_total:.0f} ({t.cost_band[0]:.0f}…{t.cost_band[1]:.0f}), "
            f"еда {t.food_budget:.0f} ₽, {t.target_specific_base} ₽/г без комиссии — "
            f"{result.feasibility.verdict if result.feasibility else ''}"
        )
    for line in result.lines:
        grams = f"{line.output:>6} {line.unit:<2}" if line.output else " " * 9
        print(
            f"  {line.slot_key:<24} {(line.name[:48]):<48} {grams} × {line.quantity:>4} "
            f"= {line.total:>11.2f}"
        )
    totals = result.totals
    print(
        f"Итого {totals['cost']:.2f} ₽ ({totals['cost_per_guest']} ₽/гость), "
        f"{totals['weight']} г ({totals['grams_per_guest']} г/гость)"
    )
    for diagnostic in result.diagnostics:
        where = f" [{diagnostic.slot}]" if diagnostic.slot else ""
        payload = {k: v for k, v in diagnostic.payload.items() if k != "items"}
        print(f"  ! {diagnostic.severity} {diagnostic.code.value}{where} {payload}")
    print("Инварианты: " + "  ".join(f"{c.code} {c.status}" for c in result.invariants))
    if args.trace:
        for step in result.trace:
            where = f" [{step.slot}]" if step.slot else ""
            print(f"    {step.stage:<11} {step.action:<20}{where} {step.math}")
    violated = any(check.status == "violated" for check in result.invariants)
    return 1 if violated else 0


def _grid_run(args: argparse.Namespace) -> int:
    """Compact report: one row per default matrix cell, no estimate bodies."""
    from v2.core.planning.grid import run_grid

    formats = tuple(EventFormat(value) for value in args.format) if args.format else tuple(EventFormat)
    result = run_grid(
        get_engine(),
        formats=formats,
        city=args.city,
        seeds=tuple(args.seed or [7]),
        rules_version=args.rules_version,
    )
    print(
        f"Каталог {result.catalog_version}, правила {result.rules_version}, "
        + ", ".join(f"{key}={value}" for key, value in sorted(result.summary.items()))
    )
    print("формат         гости  цель ₽/гость  цель г  факт ₽/гость  факт г  Δ₽      Δг      статус")
    for cell in result.cells:
        print(
            f"{cell.format.value:<15}{cell.guests:>6}{cell.budget_per_guest:>15}"
            f"{cell.grams_per_guest:>8}{cell.actual_budget_per_guest:>15}"
            f"{cell.actual_grams_per_guest:>8}{cell.budget_deviation * 100:>7.1f}%"
            f"{cell.weight_deviation * 100:>7.1f}%  {cell.status}"
        )
    return 1 if result.summary.get("broken") else 0


def _seed_presets(_args: argparse.Namespace) -> int:
    """Девять типовых смет; уже созданные (и отредактированные) не трогает."""
    from v2.api.routers.presets import seed_missing

    created = seed_missing(get_engine())
    print(f"Создано типовых смет: {len(created)}" + (f" ({', '.join(created)})" if created else ""))
    return 0


def _serve(_args: argparse.Namespace) -> int:
    import uvicorn

    settings = get_settings()
    uvicorn.run("v2.api.main:app", host=settings.api_host, port=settings.api_port, reload=True)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="v2", description="AI Catering v2")
    commands = parser.add_subparsers(dest="command", required=True)

    importer = commands.add_parser("import-catalog", help="импорт CSV каталога")
    importer.add_argument("--csv", default=None, help="путь к CSV, по умолчанию из настроек")
    importer.add_argument(
        "--force", action="store_true", help="переписать все строки и создать версию"
    )
    importer.add_argument("--note", default="", help="комментарий к версии")
    importer.set_defaults(handler=_import)

    reapply = commands.add_parser(
        "reapply-exclusions", help="переприменить стоп-лист после правки JSON"
    )
    reapply.set_defaults(handler=_reapply)

    stats = commands.add_parser("catalog-stats", help="перцентили ₽/г по пулам")
    stats.add_argument(
        "--auto-only", action="store_true", help="только позиции, доступные автоподбору"
    )
    stats.set_defaults(handler=_stats)

    seed = commands.add_parser("seed-rules", help="записать начальную версию правил")
    seed.add_argument("--note", default="", help="комментарий к версии")
    seed.add_argument(
        "--force",
        action="store_true",
        help="записать нормы и шаблоны из кода новой версией поверх существующих",
    )
    seed.set_defaults(handler=_seed_rules)

    show = commands.add_parser("rules", help="показать нормы или шаблон формата в YAML")
    show.add_argument(
        "--format",
        choices=[value.value for value in EventFormat],
        default=None,
        help="шаблон формата; без него печатаются нормы",
    )
    show.add_argument("--version", default=None, help="версия правил, по умолчанию текущая")
    show.set_defaults(handler=_rules)

    check = commands.add_parser("check-rules", help="проверить шаблоны против каталога")
    check.set_defaults(handler=_check_rules)

    planner = commands.add_parser("plan", help="собрать смету по брифу из YAML")
    planner.add_argument("--brief", required=True, help="YAML с брифом (поля Brief)")
    planner.add_argument("--seed", type=int, default=None, help="seed, по умолчанию из брифа")
    planner.add_argument("--rules-version", default=None, help="версия правил, по умолчанию текущая")
    planner.add_argument("--trace", action="store_true", help="напечатать трейс по шагам")
    planner.set_defaults(handler=_plan)

    grid = commands.add_parser("grid-run", help="прогнать матрицу формат × бюджет × вес")
    grid.add_argument(
        "--format",
        action="append",
        choices=[value.value for value in EventFormat],
        help="ограничить форматом; можно повторить",
    )
    grid.add_argument("--city", default="Москва")
    grid.add_argument("--seed", action="append", type=int, default=None)
    grid.add_argument("--rules-version", default=None)
    grid.set_defaults(handler=_grid_run)

    presets = commands.add_parser("seed-presets", help="создать девять типовых смет")
    presets.set_defaults(handler=_seed_presets)

    serve = commands.add_parser("serve", help="поднять API")
    serve.set_defaults(handler=_serve)

    args = parser.parse_args(argv)
    return int(args.handler(args))


if __name__ == "__main__":
    raise SystemExit(main())

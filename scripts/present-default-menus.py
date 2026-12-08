"""Write the test matrix of nine v2 menu previews for a customer presentation.

Run: .venv/bin/python scripts/present-default-menus.py
"""

from __future__ import annotations

import argparse
from decimal import ROUND_HALF_UP, Decimal
from itertools import groupby
from pathlib import Path

from v2.api.deps import get_engine
from v2.core.formats import EventFormat, title
from v2.core.planning.brief import Brief
from v2.core.planning.context import load_context
from v2.core.planning.pipeline import plan

FORMATS = (EventFormat.BUFFET, EventFormat.BANQUET, EventFormat.COFFEE_BREAK)
# Exact hard-rule bounds from scripts/prove-menu-minimum.py (v0001/v0013, 50 guests,
# Moscow).  The test matrix stays 7% inside either bound, so it tests representative
# menus rather than intentionally asking the heuristic to hit a boundary.
PROVEN_BOUNDS = {
    EventFormat.BUFFET: (Decimal("3665"), Decimal("11750")),
    EventFormat.BANQUET: (Decimal("6217"), Decimal("34568.50")),
    EventFormat.COFFEE_BREAK: (Decimal("2620"), Decimal("4390")),
}


def _test_levels(
    lower: Decimal, upper: Decimal, *, grams: tuple[Decimal | None, Decimal | None, Decimal | None] = (None, None, None)
) -> tuple[tuple[str, Decimal, bool, Decimal | None], ...]:
    inside_lower = (lower * Decimal("1.07")).quantize(Decimal("1"), ROUND_HALF_UP)
    inside_upper = (upper * Decimal("0.93")).quantize(Decimal("1"), ROUND_HALF_UP)
    middle = ((inside_lower + inside_upper) / 2).quantize(Decimal("1"), ROUND_HALF_UP)
    return (
        ("Бюджет", inside_lower, True, grams[0]),
        ("Средний", middle, True, grams[1]),
        ("Премиум", inside_upper, True, grams[2]),
    )


LEVELS = {
    event_format: _test_levels(
        *PROVEN_BOUNDS[event_format],
        grams=(Decimal("1100"), Decimal("1300"), Decimal("1500"))
        if event_format is EventFormat.BANQUET else (None, None, None),
    )
    for event_format in FORMATS
}
# Manager-approved test points override the proof-derived banquet upper edge: the
# premium offer is deliberately positioned at 25,000 ₽ and 1,300 g, not at the
# theoretical 93%-of-maximum boundary.
LEVELS[EventFormat.BANQUET] = (
    ("Бюджет", Decimal("6652"), True, Decimal("1100")),
    ("Средний", Decimal("19401"), True, Decimal("1300")),
    ("Премиум", Decimal("25000"), True, Decimal("1300")),
)


def number(value: Decimal, places: int = 0) -> str:
    """A readable Russian presentation number without meaningless zeroes."""
    rendered = f"{value:,.{places}f}".replace(",", " ")
    return rendered.rstrip("0").rstrip(".") if places else rendered


def render_line(line) -> str:
    quantity = number(line.quantity, places=2)
    price = number(line.unit_price, places=2)
    total = number(line.total, places=2)
    if line.counts_as_food_weight:
        output = number(line.output, places=1)
        return (
            f"  {line.name}\n"
            f"    {quantity} порц. × {output} г; {price} ₽/порция; итого {total} ₽"
        )
    return f"  {line.name}\n    {quantity} ед. × {price} ₽; итого {total} ₽"


def render(*, guests: int = 50, city: str = "Москва", seed: int = 7) -> str:
    context = load_context(get_engine(), list(FORMATS))
    if not context.catalog_version or not context.rules_version:
        raise RuntimeError("Сначала импортируйте каталог и сохраните правила v2")
    parts = [
        f"ВАРИАНТЫ МЕНЮ НА {guests} ГОСТЕЙ",
        f"Город: {city}. Каталог: {context.catalog_version}. Правила: {context.rules_version}. Seed: {seed}.",
        "Цена включает все строки сметы; вес учитывает только блюда в граммах.",
        "Тестовая матрица: ±7% от доказанных min/max, средняя точка между ними.",
        "Вес — дефолт шаблона формата; фактические предупреждения не скрываются.",
    ]
    for event_format in FORMATS:
        default_grams = context.templates[event_format].default_grams_per_guest
        for level, budget, show_budget_target, level_grams in LEVELS[event_format]:
            grams = level_grams or default_grams
            result = plan(
                Brief(guests=guests, formats=[event_format], budget_per_guest=budget,
                      grams_per_guest=grams, city=city),
                context,
                seed=seed,
            )
            totals = result.totals
            parts.extend((
                "",
                "=" * 72,
                f"{title(event_format).upper()} — {level.upper()}",
                (
                    f"Цель: {number(budget)} ₽/гость; {number(grams)} г/гость."
                    if show_budget_target
                    else f"Максимальный состав текущего шаблона; {number(grams)} г/гость."
                ),
                f"Итого: {number(totals['cost'], places=2)} ₽ за {guests}; "
                f"{number(totals['cost_per_guest'], places=2)} ₽/гость.",
                f"Вес: {number(totals['weight'])} г всего; "
                f"{number(totals['grams_per_guest'], places=1)} г/гость.",
            ))
            if show_budget_target and (
                result.stopped or any(check.status == "violated" for check in result.invariants)
            ):
                parts.append("ВНИМАНИЕ: вариант требует проверки менеджером (смета не прошла проверки).")
            for section, lines in groupby(result.lines, key=lambda line: line.section):
                parts.append("")
                parts.append(section.upper())
                parts.extend(render_line(line) for line in lines)
            diagnostic_codes = [d.code.value for d in result.diagnostics]
            if diagnostic_codes:
                parts.append("Замечания: " + ", ".join(dict.fromkeys(diagnostic_codes)))
    return "\n".join(parts) + "\n"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=Path("runtime/v2-default-menus-50.txt"))
    parser.add_argument("--guests", type=int, default=50)
    parser.add_argument("--city", default="Москва")
    parser.add_argument("--seed", type=int, default=7)
    args = parser.parse_args()
    if args.guests < 1:
        parser.error("--guests должен быть положительным")
    content = render(guests=args.guests, city=args.city, seed=args.seed)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(content, encoding="utf-8")
    print(f"Готово: {args.output}")


if __name__ == "__main__":
    main()

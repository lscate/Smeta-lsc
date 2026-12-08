"""Prove the minimum and maximum cost of a default v2 menu with GLPK.

This is an audit tool, not the planner: the planner remains deterministic and fast.
The model uses the live, auto-selectable slot pools and the same portion rules, then
solves an integer programme.  It is deliberately explicit about its assumptions so a
manager can reproduce a claimed minimum with the catalog and rules versions printed.

Run: .venv/bin/python scripts/prove-menu-minimum.py
"""

from __future__ import annotations

import re
import shutil
import subprocess
import tempfile
from collections import defaultdict
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

from v2.api.deps import get_engine
from v2.core.formats import EventFormat
from v2.core.planning.brief import Brief
from v2.core.planning.context import load_context
from v2.core.planning.pipeline import _prepare
from v2.core.text_match import matches, terms

GUESTS = 50
# The requested ranges, each with the standard ±10% tolerance.
WEIGHT_BANDS = {
    EventFormat.BUFFET: (Decimal("900") * Decimal("0.9"), Decimal("900") * Decimal("1.1")),
    EventFormat.BANQUET: (Decimal("1100") * Decimal("0.9"), Decimal("1500") * Decimal("1.1")),
    EventFormat.COFFEE_BREAK: (Decimal("350") * Decimal("0.9"), Decimal("350") * Decimal("1.1")),
}


@dataclass(frozen=True)
class Choice:
    variable: str
    item_id: int
    name: str
    output: int
    price_cents: int
    slot: str


def cents(value: Decimal) -> int:
    return int((value * 100).to_integral_value(rounding=ROUND_HALF_UP))


def grams(value: Decimal) -> int:
    if value != value.to_integral_value():
        raise ValueError(f"GLPK audit needs whole-gram outputs, got {value}")
    return int(value)


def prepared_default(event_format: EventFormat, context):
    """Use the pipeline's own skeleton and hard filters as the solver's input."""
    return _prepare(
        Brief(
            guests=GUESTS,
            formats=[event_format],
            budget_per_guest=Decimal("50000"),
            grams_per_guest={
                EventFormat.BUFFET: Decimal("900"),
                EventFormat.BANQUET: Decimal("1200"),
                EventFormat.COFFEE_BREAK: Decimal("350"),
            }[event_format],
            city="Москва",
        ),
        context,
        7,
    )


def build_model(
    event_format: EventFormat, context, *, direction: str
) -> tuple[str, dict[str, Choice], Decimal]:
    """Build an exact MILP for default required food slots at 50 guests.

    Ordinary rows can be half or one serving (25 or 50 portions).  A slot uses the
    template's minimum..maximum number of kinds, and the total portions are a whole
    number of guest rounds, exactly as invariant I10 requires.  Shared plates use
    their independent 5..10 range and one row for every named group.
    """
    prepared = prepared_default(event_format, context)
    choices: dict[str, Choice] = {}
    objective: list[str] = []
    constraints: list[str] = []
    binaries: list[str] = []
    generals: list[str] = []
    item_uses: dict[int, list[str]] = defaultdict(list)
    weight_terms: list[str] = []
    serial = 0

    def new(item, slot: str, suffix: str = "") -> Choice:
        nonlocal serial
        serial += 1
        variable = f"x_{serial}"
        choice = Choice(variable, item.id, item.name, grams(item.output), cents(item.price), slot)
        choices[variable] = choice
        binaries.append(variable)
        item_uses[item.id].append(variable)
        return choice

    for active_slot in prepared.stages[0].slots:
        spec = active_slot.spec
        if not spec.required or spec.kind == "drink":
            continue
        slot = spec.key
        rows, _ = prepared.selector.hard_filter(active_slot)
        if spec.kind == "shared":
            for group_index, group in enumerate(spec.groups):
                group_rows = [item for item in rows if matches(item.name, terms(group))]
                if not group_rows:
                    raise RuntimeError(f"Shared group {group!r} has no candidate")
                vars_for_group: list[str] = []
                qty_terms: list[str] = []
                for item in group_rows:
                    choice = new(item, slot, f"g{group_index}")
                    q = f"q_{choice.variable}"
                    generals.append(q)
                    vars_for_group.append(choice.variable)
                    qty_terms.append(q)
                    constraints += [
                        f" {q} - 5 {choice.variable} >= 0",
                        f" {q} - 10 {choice.variable} <= 0",
                    ]
                    objective.append(f" {choice.price_cents} {q}")
                    weight_terms.append(f" {choice.output} {q}")
                constraints.append(" " + " +".join(vars_for_group) + " = 1")
            continue

        # Every selected ordinary item receives 25 or 50 portions: x + z is 1 or 2.
        item_vars: list[str] = []
        units: list[str] = []
        for item in rows:
            choice = new(item, slot)
            z = f"z_{choice.variable}"
            binaries.append(z)
            constraints.append(f" {z} - {choice.variable} <= 0")
            item_vars.append(choice.variable)
            units.append(f"{choice.variable} + {z}")
            objective.append(f" {choice.price_cents * 25} {choice.variable} + {choice.price_cents * 25} {z}")
            weight_terms.append(f" {choice.output * 25} {choice.variable} + {choice.output * 25} {z}")
        cap = min(spec.count.max, context.rules.selection.max_kinds_per_slot)
        constraints += [
            " " + " +".join(item_vars) + f" >= {spec.count.min}",
            " " + " +".join(item_vars) + f" <= {cap}",
        ]
        rounds = f"r_{slot}"
        generals.append(rounds)
        constraints += [
            " " + " +".join(units) + f" - 2 {rounds} = 0",
            f" {rounds} >= 1",
            f" {rounds} <= {cap}",
        ]
        # Alternate banquet categories are one meat and one fish at the required two kinds.
        if spec.filters.protein == "alternate":
            meat_ids = {item.id for item in rows if getattr(item.protein, "value", None) == "meat"}
            fish_ids = {item.id for item in rows if getattr(item.protein, "value", None) == "fish"}
            meat = [variable for variable in item_vars if choices[variable].item_id in meat_ids]
            fish = [variable for variable in item_vars if choices[variable].item_id in fish_ids]
            if meat and fish:
                constraints += [" " + " +".join(meat) + " >= 1", " " + " +".join(fish) + " >= 1"]

    for uses in item_uses.values():
        if len(uses) > 1:
            constraints.append(" " + " +".join(uses) + " <= 1")

    low_g, high_g = WEIGHT_BANDS[event_format]
    low = int(low_g * GUESTS)
    high = int(high_g * GUESTS)
    lines = [direction, " obj:" + " +".join(objective), "Subject To"]
    lines += [f" c{index}:" + value for index, value in enumerate(constraints, start=1)]
    lines += [" weight_low:" + " +".join(weight_terms) + f" >= {low}", " weight_high:" + " +".join(weight_terms) + f" <= {high}"]
    if generals:
        lines += ["Generals", *generals]
    lines += ["Binaries", *binaries, "End", ""]
    reserve = sum((line.total for line in prepared.reserve), Decimal("0"))
    return "\n".join(lines), choices, reserve


def solve(event_format: EventFormat, context, *, direction: str) -> Decimal:
    if not shutil.which("glpsol"):
        raise RuntimeError("Для точного аудита нужен установленный GLPK (glpsol)")
    model, choices, reserve = build_model(event_format, context, direction=direction)
    with tempfile.TemporaryDirectory(prefix="v2-menu-minimum-") as directory:
        lp = Path(directory) / "model.lp"
        report = Path(directory) / "solution.txt"
        lp.write_text(model, encoding="utf-8")
        completed = subprocess.run(["glpsol", "--lp", str(lp), "-o", str(report)], text=True, capture_output=True, check=False)
        if completed.returncode:
            raise RuntimeError(completed.stderr or completed.stdout)
        text = report.read_text(encoding="utf-8")
    match = re.search(r"Objective:\s+obj\s+=\s+([0-9.eE+-]+)", text)
    if not match:
        raise RuntimeError("GLPK did not return an optimal objective")
    food = Decimal(match.group(1)) / 100
    selected: list[tuple[str, Choice, Decimal]] = []
    for line in text.splitlines():
        parts = line.split()
        if len(parts) >= 4 and parts[1] in choices and parts[2] == "*":
            selected.append((parts[1], choices[parts[1]], Decimal(parts[3])))
    label = "minimum" if direction == "Minimize" else "maximum"
    total = food + reserve
    print(f"{event_format.value}: exact food {label} {food} ₽; reserve {reserve} ₽; total {total} ₽; {total / GUESTS} ₽/guest")
    print(f"  weight band: {WEIGHT_BANDS[event_format][0]}…{WEIGHT_BANDS[event_format][1]} g/guest")
    for _variable, choice, active in selected:
        if active:
            print(f"  {choice.slot}: #{choice.item_id} {choice.name}")
    return total / GUESTS


def main() -> None:
    formats = (EventFormat.BUFFET, EventFormat.BANQUET, EventFormat.COFFEE_BREAK)
    context = load_context(get_engine(), list(formats))
    print(f"catalog {context.catalog_version}; rules {context.rules_version}; guests {GUESTS}")
    for event_format in formats:
        low = solve(event_format, context, direction="Minimize")
        high = solve(event_format, context, direction="Maximize")
        print(f"{event_format.value}: proven range {low}…{high} ₽/guest\n")


if __name__ == "__main__":
    main()

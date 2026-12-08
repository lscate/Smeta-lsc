"""YAML in and out for the `/rules` editor.

The editor shows YAML because a slot template is nested and a manager edits it faster as
text than through twenty inputs. That convenience must not cost precision, so both
directions are pinned:

* **out** — a `Decimal` is written as a bare scalar (`weight_share: 0.35`), not a quoted
  string, because `'0.35'` in a config file reads like a mistake;
* **in** — the float resolver is removed from the loader, so `0.35` comes back as the
  string `"0.35"` and pydantic builds `Decimal("0.35")` from it. With plain `safe_load`
  the same text would arrive as a binary float and `float` is forbidden in the domain
  (05-data-model.md): `Decimal(0.1)` is 0,1000000000000000055511151231257827.

Integers stay integers — `count.target: 3` is a count, not money — and booleans stay
booleans.
"""

from __future__ import annotations

import copy
from decimal import Decimal
from enum import StrEnum
from typing import Any

import yaml


class DecimalSafeLoader(yaml.SafeLoader):
    """`SafeLoader` that hands fractional numbers over as strings."""


# The implicit resolver is what turns `0.35` into a float. Dropping it for every first
# character it is registered under leaves the scalar untyped, i.e. a string.
DecimalSafeLoader.yaml_implicit_resolvers = {
    first: [
        (tag, regexp)
        for tag, regexp in resolvers
        if tag != "tag:yaml.org,2002:float"
    ]
    for first, resolvers in copy.deepcopy(yaml.SafeLoader.yaml_implicit_resolvers).items()
}


class RulesDumper(yaml.SafeDumper):
    """`SafeDumper` that writes Decimals unquoted and repeats values instead of anchoring."""

    def ignore_aliases(self, data: Any) -> bool:
        # Shares reuse the same `Decimal` objects, and PyYAML would turn the second
        # occurrence into `*id001`. Correct YAML, unreadable configuration.
        return True


def _represent_decimal(dumper: yaml.SafeDumper, value: Decimal) -> yaml.ScalarNode:
    """`0.4500` → `0.45`, `15000` → `15000`, and never a quoted string.

    A whole number is written with the int tag so the loader returns `int`, which
    `Decimal` accepts exactly; anything with a fraction keeps the float tag and comes
    back as a string (see the loader below).
    """
    text = format(value, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    tag = "tag:yaml.org,2002:float" if "." in text else "tag:yaml.org,2002:int"
    return dumper.represent_scalar(tag, text or "0")


def _represent_enum(dumper: yaml.SafeDumper, value: StrEnum) -> yaml.ScalarNode:
    """`EventFormat.BUFFET` is `buffet` in YAML — both as a value and as a mapping key."""
    return dumper.represent_str(str(value))


RulesDumper.add_representer(Decimal, _represent_decimal)
RulesDumper.add_multi_representer(StrEnum, _represent_enum)


def dump(data: Any) -> str:
    """Render a `model_dump()` (Decimals intact) as the YAML the editor shows."""
    return yaml.dump(
        data,
        Dumper=RulesDumper,
        allow_unicode=True,
        sort_keys=False,
        default_flow_style=False,
        width=100,
    )


def load(text: str) -> Any:
    """Parse editor YAML. Raises `ValueError` with the line, which the API passes on."""
    try:
        return yaml.load(text, Loader=DecimalSafeLoader)
    except yaml.YAMLError as error:
        mark = getattr(error, "problem_mark", None)
        where = f" (строка {mark.line + 1}, столбец {mark.column + 1})" if mark else ""
        raise ValueError(f"YAML не разобран{where}: {getattr(error, 'problem', error)}") from error

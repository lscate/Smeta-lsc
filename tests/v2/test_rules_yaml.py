"""YAML of the `/rules` editor: pretty on the way out, exact on the way back."""

from __future__ import annotations

from decimal import Decimal

import pytest

from v2.core.formats import EventFormat
from v2.core.rules import yaml_io
from v2.core.rules.defaults import default_rules, default_templates
from v2.core.rules.models import FormatTemplate, RuleSet


def _walk(value):
    if isinstance(value, dict):
        for item in value.values():
            yield from _walk(item)
    elif isinstance(value, list):
        for item in value:
            yield from _walk(item)
    else:
        yield value


@pytest.mark.parametrize("event_format", list(EventFormat))
def test_template_round_trip(event_format: EventFormat) -> None:
    template = default_templates()[event_format]
    text = yaml_io.dump(template.model_dump())
    assert FormatTemplate.model_validate(yaml_io.load(text)) == template


def test_rules_round_trip() -> None:
    rules = default_rules()
    assert RuleSet.model_validate(yaml_io.load(yaml_io.dump(rules.model_dump()))) == rules


def test_fractions_never_become_floats() -> None:
    """`Decimal(0.1)` — это 0,1000000000000000055511151231257827, и в домене такому не место."""
    loaded = yaml_io.load("weight_share: 0.35\ncount: 3\nflag: true\n")
    assert loaded["weight_share"] == "0.35"
    assert Decimal(loaded["weight_share"]) == Decimal("0.35")
    assert loaded["count"] == 3
    assert loaded["flag"] is True


def test_nothing_in_a_parsed_template_is_a_float() -> None:
    text = yaml_io.dump(default_templates()[EventFormat.BUFFET].model_dump())
    assert not [value for value in _walk(yaml_io.load(text)) if isinstance(value, float)]


def test_decimals_are_written_unquoted_and_trimmed() -> None:
    """`weight_share: '0.3000'` в конфиге читается как ошибка, поэтому 0.3 без кавычек."""
    text = yaml_io.dump(default_templates()[EventFormat.COFFEE_BREAK].model_dump())
    assert "weight_share: 0.3" in text
    assert "'0.3'" not in text
    assert "!!float" not in text


def test_whole_numbers_stay_whole() -> None:
    text = yaml_io.dump(default_rules().model_dump())
    assert "banquet_manager_price: 15000" in text
    assert "15000.0" not in text


def test_repeated_values_are_not_anchored() -> None:
    """PyYAML иначе превращает второе вхождение той же доли в `*id001`."""
    text = yaml_io.dump(default_templates()[EventFormat.BUFFET].model_dump())
    assert "&id001" not in text and "*id001" not in text


def test_enums_are_plain_strings() -> None:
    text = yaml_io.dump(default_templates()[EventFormat.BANQUET].model_dump())
    assert text.startswith("format: banquet\n")
    assert "!!python" not in text


def test_russian_is_not_escaped() -> None:
    text = yaml_io.dump(default_templates()[EventFormat.COFFEE_BREAK].model_dump())
    assert "Выпечка" in text


def test_broken_yaml_reports_the_line() -> None:
    with pytest.raises(ValueError, match="строка"):
        yaml_io.load("slots:\n  - key: a\n   title: b\n")


def test_loader_refuses_arbitrary_objects() -> None:
    """Редактор принимает текст от пользователя: `!!python/object` не должен исполняться."""
    with pytest.raises(ValueError):
        yaml_io.load("value: !!python/object/apply:os.system ['echo hi']\n")

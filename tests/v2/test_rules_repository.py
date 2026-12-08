"""Versioned storage of the rules: one counter, append-only, no version without a change."""

from __future__ import annotations

from decimal import Decimal

import pytest
from sqlalchemy import Engine, select

from v2.core.formats import EventFormat
from v2.core.rules import repository as repo
from v2.core.rules.defaults import default_rules, default_templates
from v2.db.schema import format_templates
from v2.db.schema import rules as rules_table


def _with_commission(value: str):
    rules = default_rules()
    return rules.model_copy(
        update={"money": rules.money.model_copy(update={"commission_percent": Decimal(value)})}
    )


def test_seed_writes_the_initial_version(seeded: Engine) -> None:
    assert repo.current_version(seeded) == "v0001"
    versions = repo.list_versions(seeded)
    assert len(versions) == 1
    assert versions[0].author == "система"


def test_seed_is_idempotent(seeded: Engine) -> None:
    assert repo.seed(seeded) is None
    assert len(repo.list_versions(seeded)) == 1


def test_seed_stores_all_four_templates(seeded: Engine) -> None:
    stored = repo.load_templates(seeded)
    assert set(stored) == set(EventFormat)
    assert stored == default_templates()


def test_saving_the_same_rules_invents_no_version(seeded: Engine) -> None:
    """Иначе каждая смета ссылается на свою версию без единой правки."""
    result = repo.save_rules(seeded, repo.load_rules(seeded), author="менеджер")
    assert result == repo.SaveResult(version="v0001", created=False, changed=[])
    assert repo.current_version(seeded) == "v0001"


def test_saving_a_change_writes_only_the_changed_group(seeded: Engine) -> None:
    result = repo.save_rules(seeded, _with_commission("12"), author="менеджер", note="комиссия")
    assert result.version == "v0002"
    assert result.changed == ["money"]
    with seeded.connect() as connection:
        rows = connection.execute(
            select(rules_table.c.key).where(rules_table.c.version == "v0002")
        ).all()
    assert [row[0] for row in rows] == ["money"]


def test_an_older_version_still_reads_as_a_whole(seeded: Engine) -> None:
    """Разреженная запись: в v0002 одна строка, но читается полный набор норм."""
    repo.save_rules(seeded, _with_commission("12"), author="менеджер")
    assert repo.load_rules(seeded, "v0002").money.commission_percent == Decimal("12")
    assert repo.load_rules(seeded, "v0001").money.commission_percent == Decimal("0")
    assert repo.load_rules(seeded, "v0002").staff.banquet_manager_price == Decimal("15000")


def test_one_counter_covers_norms_and_templates(seeded: Engine) -> None:
    """Смета хранит один `rules_version`: он обязан вернуть и нормы, и состав."""
    repo.save_rules(seeded, _with_commission("12"), author="менеджер")
    template = repo.load_template(seeded, EventFormat.BUFFET)
    repo.save_template(
        seeded, template.model_copy(update={"note": "правка"}), author="менеджер"
    )
    assert repo.current_version(seeded) == "v0003"
    assert repo.load_rules(seeded, "v0003").money.commission_percent == Decimal("12")
    assert repo.load_template(seeded, EventFormat.BUFFET, "v0003").note == "правка"
    assert repo.load_template(seeded, EventFormat.BUFFET, "v0002").note != "правка"


def test_template_round_trips_through_the_database(seeded: Engine) -> None:
    original = repo.load_template(seeded, EventFormat.BANQUET)
    edited = original.model_copy(update={"default_grams_per_guest": Decimal("1300")})
    repo.save_template(seeded, edited, author="менеджер")
    stored = repo.load_template(seeded, EventFormat.BANQUET)
    assert stored == edited
    assert stored.default_grams_per_guest == Decimal("1300")
    assert stored.slots == original.slots


def test_saving_an_unbalanced_template_is_refused_and_writes_nothing(seeded: Engine) -> None:
    template = repo.load_template(seeded, EventFormat.BUFFET)
    slots = list(template.slots)
    slots[0] = slots[0].model_copy(update={"weight_share": Decimal("0.5")})
    with pytest.raises(repo.RulesInvalid) as error:
        repo.save_template(seeded, template.model_copy(update={"slots": slots}), author="a")
    assert "WEIGHT_SHARE_SUM" in {finding.code for finding in error.value.result.errors}
    assert repo.current_version(seeded) == "v0001"
    with seeded.connect() as connection:
        rows = connection.execute(select(format_templates.c.version)).all()
    assert {row[0] for row in rows} == {"v0001"}


def test_saving_invalid_norms_is_refused(seeded: Engine) -> None:
    with pytest.raises(repo.RulesInvalid):
        repo.save_rules(seeded, _with_commission("500"), author="a")
    assert repo.current_version(seeded) == "v0001"


def test_empty_store_reads_as_the_defaults(engine: Engine) -> None:
    """До первого seed страница `/rules` показывает нормы, а не пустой экран."""
    assert repo.current_version(engine) is None
    assert repo.load_rules(engine) == default_rules()
    assert repo.load_templates(engine) == default_templates()


def test_versions_are_ordered_by_number_not_by_time(seeded: Engine) -> None:
    """Две записи в одну секунду — норма, и ничья по времени ломала бы «текущую версию»."""
    for value in ("11", "12", "13"):
        repo.save_rules(seeded, _with_commission(value), author="менеджер")
    assert [version.version for version in repo.list_versions(seeded)] == [
        "v0004",
        "v0003",
        "v0002",
        "v0001",
    ]
    assert repo.current_version(seeded) == "v0004"

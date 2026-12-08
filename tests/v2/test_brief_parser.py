from v2.adapters.brief_parser import _normalize_constraints


def test_normalize_constraints_uses_name_when_raw_is_missing() -> None:
    brief = {
        "exclusions": [
            {"type": "ingredient", "name": "блины"},
            {"type": "group", "name": "гарниры"},
        ],
        "preferences": [{"raw": "канапе", "name": "ignored"}],
    }

    _normalize_constraints(brief)

    assert [item["raw"] for item in brief["exclusions"]] == ["блины", "гарниры"]
    assert brief["preferences"][0]["raw"] == "канапе"

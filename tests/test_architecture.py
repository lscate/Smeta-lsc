"""Guards for the layering the refactor introduced.

A directory rename would only look like architecture; these tests are what actually
keeps the boundaries from eroding as features are added.
"""

import ast
from pathlib import Path

import pytest

PACKAGE = Path(__file__).parents[1] / "catering_bot"

# Only these modules may know that the transport is Telegram.
TELEGRAM_AWARE = {"app/handlers.py", "app/middleware.py", "bot.py", "telegram_client.py",
                  "live_e2e.py"}

# Business rules must not depend on the dialog that drives them.
DIALOG_FREE = {
    "planner.py", "menu_editor.py", "models.py", "business_rules.py",
    "menu_exclusions.py", "menu_tags.py", "tag_profile.py",
    "text_match.py", "catalog.py", "exporters.py", "contract.py", "client_pdf.py",
    "db.py", "llm.py", "passport.py", "dialog_log.py", "prompt_loader.py",
    "drive.py", "mirror.py",
}


def modules() -> list[tuple[str, ast.Module]]:
    result = []
    for path in sorted(PACKAGE.rglob("*.py")):
        relative = path.relative_to(PACKAGE).as_posix()
        result.append((relative, ast.parse(path.read_text(encoding="utf-8"))))
    return result


def imported_names(tree: ast.Module) -> set[str]:
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            names.add(node.module)
    return names


@pytest.mark.parametrize(("name", "tree"), modules(), ids=lambda value: value)
def test_only_the_adapter_layer_imports_aiogram(name, tree):
    if isinstance(tree, str):
        return
    uses_aiogram = any(
        imported.split(".")[0] == "aiogram" for imported in imported_names(tree)
    )
    assert not uses_aiogram or name in TELEGRAM_AWARE, (
        f"{name} imports aiogram; keep Telegram inside {sorted(TELEGRAM_AWARE)}"
    )


@pytest.mark.parametrize(("name", "tree"), modules(), ids=lambda value: value)
def test_domain_modules_do_not_import_the_dialog_layer(name, tree):
    if isinstance(tree, str) or name not in DIALOG_FREE:
        return
    offenders = {
        imported for imported in imported_names(tree)
        if imported.startswith("catering_bot.app")
    }
    assert not offenders, f"{name} depends on the dialog layer: {sorted(offenders)}"


def test_the_legacy_replacement_path_is_really_gone():
    """Two competing implementations of «замени X на Y» is what this refactor removed."""
    sources = "\n".join(
        path.read_text(encoding="utf-8") for path in PACKAGE.rglob("*.py")
    )
    assert "legacy_replacements_migrated" not in sources
    assert "_replace_menu_items" not in sources
    assert sources.count("def parse_replacements") == 1


def test_the_remote_archive_never_deletes_or_shares_anything():
    """The dialog archive holds passport scans and signed contracts.

    Local storage stays the source of truth until the customer has agreed a retention
    policy, and the Drive folder must never be opened to anyone but the service account
    it was explicitly shared with. Both are one grep away from being lost in a refactor.
    """
    source = (PACKAGE / "drive.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    called = {
        node.func.attr for node in ast.walk(tree)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
    }
    assert "delete" not in called, "the mirror must never remove a Drive file"
    assert "permissions" not in called, "sharing is configured by hand, not by the bot"
    for forbidden in ("unlink", "rmtree", "anyoneWithLink", '"anyone"'):
        assert forbidden not in source, f"{forbidden} has no place in the archive mirror"

    mirror = (PACKAGE / "mirror.py").read_text(encoding="utf-8")
    for forbidden in ("unlink", "rmtree", "shutil"):
        assert forbidden not in mirror

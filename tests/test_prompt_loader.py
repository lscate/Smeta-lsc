from catering_bot.prompt_loader import PromptLoader


def test_google_doc_edit_url_becomes_text_export():
    assert PromptLoader.export_url(
        "https://docs.google.com/document/d/abc123/edit?usp=sharing"
    ) == "https://docs.google.com/document/d/abc123/export?format=txt"


async def test_constraint_instruction_is_kept_for_an_external_prompt(tmp_path):
    fallback = tmp_path / "system.txt"
    fallback.write_text("Обычная инструкция", encoding="utf-8")
    loader = PromptLoader(fallback)

    prompt = await loader.load()

    assert "menu_exclusions" in prompt
    assert "menu_preferences" in prompt

from __future__ import annotations

import argparse
import asyncio
import json
import mimetypes
from decimal import Decimal
from pathlib import Path

from aiogram.types import FSInputFile

from catering_bot.catalog import MenuCatalog
from catering_bot.config import Settings
from catering_bot.contract import ContractRenderer
from catering_bot.db import Database
from catering_bot.dialog_log import DialogLog
from catering_bot.exporters import EstimateExporter, money
from catering_bot.llm import OpenAICompatibleLLM
from catering_bot.models import Order, OrderStatus, OrderUpdate, StoredSession
from catering_bot.passport import PassportService
from catering_bot.planner import MenuPlanner
from catering_bot.prompt_loader import PromptLoader
from catering_bot.telegram_client import create_telegram_bot

DEFAULT_FIXTURE = Path("tests/fixtures/daria_dialog.json")


async def run_live_demo(
    *,
    fixture_path: Path,
    passport_path: Path,
    chat_id: int | None,
    send_telegram: bool,
) -> Path:
    settings = Settings()
    fixture = json.loads(fixture_path.read_text(encoding="utf-8"))
    bot = create_telegram_bot(settings) if send_telegram else None
    chat_id = chat_id or settings.e2e_telegram_chat_id
    if send_telegram and chat_id is None:
        if bot:
            await bot.session.close()
        raise RuntimeError(
            "Для отправки персональных документов требуется явный --chat-id или "
            "E2E_TELEGRAM_CHAT_ID. Запустите бота и отправьте ему /id."
        )
    effective_chat_id = chat_id or 0

    database = Database(settings.database_path)
    catalog = MenuCatalog(database)
    catalog.import_csv(settings.menu_csv_path)
    llm = OpenAICompatibleLLM(settings)
    prompt = await PromptLoader(
        settings.fallback_prompt_path, settings.system_prompt_google_doc_url
    ).load(force_refresh=True)
    dialog_log = DialogLog(settings.dialog_log_dir, database)
    dialog_id = dialog_log.start(effective_chat_id, source="live-e2e")
    dialog_path = dialog_log.path(dialog_id)
    order = Order(chat_id=effective_chat_id)

    source_image = Path(fixture["source_image"])
    if source_image.exists():
        dialog_log.received_file(
            dialog_id,
            source_image.name,
            source_image.read_bytes(),
            metadata={"purpose": "source conversation screenshot"},
        )
    conversation = []
    for message in fixture["messages"]:
        dialog_log.message(
            dialog_id,
            direction="received" if message["role"] == "client" else "context",
            kind="fixture-text",
            text=message["text"],
            metadata={"role": message["role"]},
        )
        conversation.append(f"{message['role']}: {message['text']}")

    update = await llm.extract_order_update("\n\n".join(conversation), order, prompt)
    update.apply_to(order)
    extracted_missing = order.missing_required_fields
    dialog_log.snapshot(dialog_id, "01_llm_order_update.json", update.model_dump(mode="json"))

    # The real client did not provide time or budget. Explicit demo assumptions let the test
    # exercise downstream code; production chat must ask for these values.
    completion = OrderUpdate.model_validate(fixture["demo_completion"])
    completion.apply_to(order)
    order.preferences = order.preferences or fixture["messages"][1]["text"]
    session = StoredSession(order=order, dialog_id=dialog_id)
    database.save_session(session)
    dialog_log.snapshot(
        dialog_id,
        "02_order.json",
        {
            "order": order.model_dump(mode="json"),
            "missing_after_llm": extracted_missing,
            "demo_assumptions": fixture["assumptions"],
        },
    )

    estimate = MenuPlanner(
        catalog, commission_percent=Decimal(str(settings.commission_percent))
    ).build(order)
    session.estimate = estimate
    session.order.status = OrderStatus.MENU_APPROVED
    database.save_session(session)
    dialog_log.snapshot(dialog_id, "03_estimate.json", estimate.model_dump(mode="json"))

    exporter = EstimateExporter(settings.output_dir, settings.menu_image_dir)
    xlsx, photo_pdf, plain_pdf = exporter.export_variants(estimate)
    outgoing = [
        (xlsx, "Смета XLSX для правок"),
        (photo_pdf, "КП с фотографиями блюд"),
        (plain_pdf, "КП без фотографий блюд"),
    ]
    logged_outgoing = [
        (dialog_log.sent_file(dialog_id, path, metadata={"caption": caption}), caption)
        for path, caption in outgoing
    ]

    passport_content = passport_path.read_bytes()
    logged_passport = dialog_log.received_file(
        dialog_id,
        passport_path.name,
        passport_content,
        metadata={"purpose": "passport OCR", "contains_personal_data": True},
    )
    passport = await PassportService(llm).recognize(
        passport_content,
        mimetypes.guess_type(passport_path.name)[0] or "application/octet-stream",
    )
    session.passport = passport
    session.order.status = OrderStatus.PASSPORT_REVIEW
    database.save_session(session)
    dialog_log.snapshot(dialog_id, "04_passport_ocr.json", passport.model_dump(mode="json"))
    dialog_log.message(
        dialog_id,
        direction="internal",
        kind="confirmation",
        text="E2E test auto-confirmed OCR data; production requires the Telegram button.",
    )

    contract = ContractRenderer(
        settings.contract_template_path, settings.output_dir,
        signature_path=settings.contract_signature_path,
        stamp_path=settings.contract_stamp_path,
    ).render(
        estimate, passport
    )
    logged_contract = dialog_log.sent_file(
        dialog_id, contract, metadata={"caption": "Тестовый заполненный договор"}
    )
    session.order.status = OrderStatus.CONTRACT_READY
    database.save_session(session)

    summary = (
        "LIVE E2E AI Catering\n"
        f"Fixture: {fixture['name']}\n"
        f"Клиент: {order.client_name}, гостей: {order.guest_count}\n"
        f"Итого: {money(estimate.total)}\n"
        f"Каталог → расчёт → два КП → OCR → договор: выполнено.\n"
        f"Debug log: {dialog_id}"
    )
    dialog_log.message(dialog_id, direction="sent", kind="summary", text=summary)
    if bot:
        try:
            await bot.send_message(effective_chat_id, summary)
            for path, caption in logged_outgoing:
                await bot.send_document(effective_chat_id, FSInputFile(path), caption=caption)
            await bot.send_message(
                effective_chat_id,
                "Паспорт распознан. В live E2E подтверждение выполнено тестовым runner; "
                "в обычном диалоге требуется кнопка «Данные верны». "
                f"Полученный файл сохранён как {logged_passport.name}.",
            )
            await bot.send_document(
                effective_chat_id,
                FSInputFile(logged_contract),
                caption="Тестовый заполненный договор — содержит персональные данные",
            )
        finally:
            await bot.session.close()
    print(f"dialog_log={dialog_path}")
    print(f"total={money(estimate.total)}")
    print(f"telegram_chat_id={effective_chat_id if send_telegram else 'not-sent'}")
    return dialog_path


def main() -> None:
    parser = argparse.ArgumentParser(description="Live end-to-end AI Catering smoke test")
    parser.add_argument("--fixture", type=Path, default=DEFAULT_FIXTURE)
    parser.add_argument("--passport", type=Path, required=True)
    parser.add_argument("--chat-id", type=int)
    parser.add_argument(
        "--send-telegram",
        action="store_true",
        help="Send all generated artifacts through the real Telegram Bot API",
    )
    args = parser.parse_args()
    asyncio.run(
        run_live_demo(
            fixture_path=args.fixture,
            passport_path=args.passport,
            chat_id=args.chat_id,
            send_telegram=args.send_telegram,
        )
    )


if __name__ == "__main__":
    main()

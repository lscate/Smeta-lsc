from __future__ import annotations

import argparse
import asyncio
from datetime import date, time
from decimal import Decimal
from math import ceil
from pathlib import Path

from catering_bot.catalog import MenuCatalog
from catering_bot.config import get_settings
from catering_bot.db import Database
from catering_bot.drive import (
    GoogleDriveStorage,
    build_service,
    dialog_files,
    folder_id_from,
)
from catering_bot.exporters import EstimateExporter, money
from catering_bot.llm import OpenAICompatibleLLM
from catering_bot.menu_tags import MenuTagCatalog, MenuTagger
from catering_bot.models import EventFormat, Order
from catering_bot.planner import MenuPlanner
from catering_bot.tag_profile import MenuTagIndex


def mirror_dialogs(settings, *, dry_run: bool, only: str | None) -> int:
    """Idempotently push the local dialog archive to Google Drive.

    Prints counts and dialog ids only. File names carry client names and document
    titles, so they never reach the terminal or a log line.
    """
    root = Path(settings.dialog_log_dir)
    dialogs = sorted(
        path for path in root.iterdir()
        if path.is_dir() and (only is None or path.name == only)
    ) if root.is_dir() else []
    if not dialogs:
        print("Нечего зеркалировать: каталоги диалогов не найдены.")
        return 0

    if dry_run:
        print(f"Папка назначения: {folder_id_from(settings.google_drive_folder_id) or '—'}")
        for path in dialogs:
            files = list(dialog_files(path))
            size = sum(item.stat().st_size for item in files)
            print(f"{path.name}: файлов {len(files)}, {size / 1024:.0f} КБ")
        print(f"Всего диалогов: {len(dialogs)}. Загрузка не выполнялась (--dry-run).")
        return 0

    if not settings.drive_mirror_enabled:
        print(
            "Не настроены GOOGLE_DRIVE_FOLDER_ID и GOOGLE_SERVICE_ACCOUNT_FILE. "
            "Локальный архив не тронут."
        )
        return 1

    storage = GoogleDriveStorage(
        build_service(settings.google_service_account_file),
        settings.google_drive_folder_id,
    )
    uploaded = unchanged = failed = 0
    for path in dialogs:
        report = storage.mirror_dialog(path)
        uploaded += report.uploaded
        unchanged += report.unchanged
        failed += report.failed
        print(report)
    print(
        f"Итого: диалогов {len(dialogs)}, загружено файлов {uploaded}, "
        f"без изменений {unchanged}, ошибок {failed}. Локальные копии сохранены."
    )
    return 1 if failed else 0


def main() -> None:
    parser = argparse.ArgumentParser(description="AI Catering maintenance commands")
    subparsers = parser.add_subparsers(dest="command", required=True)
    subparsers.add_parser("import-menu", help="Import menu CSV into SQLite")
    subparsers.add_parser(
        "init-menu-tags",
        help="Создать таблицы тегов и загрузить справочник из JSON",
    )
    tag_menu = subparsers.add_parser(
        "tag-menu",
        help="Разметить небольшой батч блюд через LLM и записать фактические токены",
    )
    tag_menu.add_argument("--event", help="Только позиции, содержащие это событие")
    tag_menu.add_argument("--batch-size", type=int, default=25, choices=range(1, 31))
    tag_menu.add_argument(
        "--max-batches", type=int, default=1,
        help="Число батчей; по умолчанию безопасный один пилотный батч",
    )
    tag_menu.add_argument(
        "--all", action="store_true",
        help="Разметить все неразмеченные позиции меню, а не один батч",
    )
    tag_menu.add_argument(
        "--retag", action="store_true",
        help="Сначала забыть непроверенную разметку в этой области и разметить заново",
    )
    subparsers.add_parser("demo", help="Generate a demo estimate without Telegram or LLM")
    plan_menu = subparsers.add_parser(
        "plan-menu",
        help="Показать подобранное меню и теги каждой позиции без Telegram и LLM",
    )
    plan_menu.add_argument("--guests", type=int, default=60)
    plan_menu.add_argument("--budget", type=Decimal, default=Decimal("300000"))
    plan_menu.add_argument(
        "--format", dest="event_format", default=EventFormat.BUFFET.value,
        choices=[fmt.value for fmt in EventFormat],
    )
    plan_menu.add_argument(
        "--extra-format", dest="extra_formats", action="append", default=[],
        choices=[fmt.value for fmt in EventFormat],
        help="Дополнительный этап того же мероприятия, например банкет после фуршета",
    )
    plan_menu.add_argument("--preferences", default="", help="Пожелания клиента текстом")
    plan_menu.add_argument("--city", default="Москва")
    plan_menu.add_argument(
        "--seed", type=int, help="Seed вариативности; без него подбор детерминирован",
    )
    mirror = subparsers.add_parser(
        "mirror-dialogs", help="Зеркалировать архив диалогов в Google Drive"
    )
    mirror.add_argument(
        "--dry-run", action="store_true",
        help="Показать, что будет загружено, ничего не отправляя",
    )
    mirror.add_argument("--dialog", help="Только один dialog_id")
    args = parser.parse_args()

    settings = get_settings()
    if args.command == "mirror-dialogs":
        raise SystemExit(
            mirror_dialogs(settings, dry_run=args.dry_run, only=args.dialog)
        )

    database = Database(settings.database_path)
    catalog = MenuCatalog(database)
    if args.command == "import-menu":
        count = catalog.import_csv(settings.menu_csv_path, force=True)
        tag_catalog = MenuTagCatalog(database)
        tag_catalog.seed(settings.menu_tags_path)
        if settings.menu_tag_overrides_path.is_file():
            tag_catalog.apply_overrides(settings.menu_tag_overrides_path)
        print(f"Импортировано позиций: {count}")
        return

    if args.command == "init-menu-tags":
        menu_count = catalog.import_csv(settings.menu_csv_path)
        tag_catalog = MenuTagCatalog(database)
        category_count, tag_count = tag_catalog.seed(settings.menu_tags_path)
        override_count = (
            tag_catalog.apply_overrides(settings.menu_tag_overrides_path)
            if settings.menu_tag_overrides_path.is_file() else 0
        )
        print(
            f"Справочник тегов готов: категорий {category_count}, тегов {tag_count}, "
            f"позиций меню {menu_count}, ручных связей {override_count}. "
            "Разметка LLM не запускалась."
        )
        return

    if args.command == "tag-menu":
        if args.max_batches < 1:
            parser.error("--max-batches должен быть положительным")
        catalog.import_csv(settings.menu_csv_path)
        tag_catalog = MenuTagCatalog(database)
        tag_catalog.seed(settings.menu_tags_path)
        if args.retag:
            forgotten = tag_catalog.forget_unreviewed(event=args.event)
            print(f"Забыто непроверенных связей: {forgotten}. Проверенные сохранены.")
        pending, skipped = tag_catalog.pending_count(event=args.event)
        items = tag_catalog.untagged_items(
            event=args.event,
            limit=pending if args.all else args.batch_size * args.max_batches,
        )
        if not items:
            print("Неразмеченных позиций для выбранного фильтра не осталось.")
            return
        batches = ceil(len(items) / args.batch_size)
        print(
            f"К разметке {len(items)} позиций из {pending} неразмеченных, батчей {batches}. "
            f"Вне разметки оставлено {skipped} строк: персонал, логистика, аренда, напитки "
            "и анимация подбираются не по вкусу."
        )
        tagger = MenuTagger(database, OpenAICompatibleLLM(settings), settings.menu_tags_path)
        run_id = tagger.start_run(
            event=args.event,
            batch_size=args.batch_size,
            planned_items=len(items),
        )
        names = {item.id: item.name for item in items}
        results = []
        failures = 0
        for number, offset in enumerate(range(0, len(items), args.batch_size), start=1):
            chunk = items[offset: offset + args.batch_size]
            try:
                result = asyncio.run(tagger.tag_batch(
                    run_id=run_id, batch_number=number, items=chunk,
                ))
            except Exception as error:  # noqa: BLE001 - one bad batch must not kill the run
                failures += 1
                print(f"Батч {number} не удался: {error}")
                # Three failures in a row mean the model or the schema is wrong, not the
                # batch: stop instead of paying for another forty of the same.
                if failures >= 3:
                    tagger.finish_run(run_id, status="failed")
                    print("Три неудачных батча подряд — разметка остановлена.")
                    raise SystemExit(1) from error
                continue
            failures = 0
            results.append(result)
            print(
                f"Батч {result.batch_number}/{batches}: {len(result.decisions)} блюд; "
                f"input={result.prompt_tokens}, cached={result.cached_tokens}, "
                f"output={result.completion_tokens}, reasoning={result.reasoning_tokens}, "
                f"стоимость={result.cost_rub if result.cost_rub is not None else 'неизвестна'} ₽"
            )
            if result.dropped_tags:
                print(f"Отброшены неизвестные теги: {', '.join(result.dropped_tags)}")
            if result.corrected_tags:
                print(
                    "Сняты не подтверждённые названием теги: "
                    f"{', '.join(result.corrected_tags)}"
                )
            for decision in result.decisions:
                print(f"{decision.item_id}: {names[decision.item_id]} → {', '.join(decision.tags)}")
        tagger.finish_run(run_id)
        total = sum(
            (result.cost_rub for result in results if result.cost_rub is not None),
            Decimal("0"),
        )
        tagged = sum(len(result.decisions) for result in results)
        print(f"Размечено позиций: {tagged}, стоимость прогона: {total} ₽")
        return

    if args.command == "plan-menu":
        catalog.import_csv(settings.menu_csv_path)
        tags = MenuTagIndex(database, settings.menu_tags_path)
        planner = MenuPlanner(
            catalog,
            commission_percent=Decimal(str(settings.commission_percent)),
            tags=tags,
        )
        order = Order(
            chat_id=0,
            client_name="Тест",
            client_phone="+7 900 000-00-00",
            guest_count=args.guests,
            event_date=date.today(),
            start_time=time(18, 0),
            end_time=time(23, 0),
            event_format=EventFormat(args.event_format),
            additional_formats=[EventFormat(value) for value in args.extra_formats],
            venue_city=args.city,
            venue_address=args.city,
            budget_total=args.budget,
            preferences=args.preferences or None,
            needs_service=True,
        )
        profile = planner.tag_profile(order)
        estimate = planner.build(order, variation_seed=args.seed)
        print(f"Формат: {order.format_label}; уровень: {planner.segment(order).value}")
        print(
            "Пожелания → теги: "
            f"предпочесть [{tags.parser.labels(profile.preferred) or '—'}], "
            f"исключить [{tags.parser.labels(profile.excluded) or '—'}]"
        )
        print(f"Размечено позиций в каталоге: {tags.tagged_item_count}\n")
        for line in estimate.lines:
            if line.kind != "menu" or line.item_id is None:
                continue
            codes = sorted(tags.tags_for(line.item_id))
            print(
                f"{line.section:<18} {line.name[:58]:<58} {money(line.unit_price):>12} "
                f"× {line.quantity}  [{', '.join(codes) or 'без тегов'}]"
            )
        print(f"\nИтого: {money(estimate.total)}; на гостя: {money(estimate.per_person)}")
        for warning in estimate.warnings:
            print(f"• {warning}")
        return

    catalog.import_csv(settings.menu_csv_path)
    order = Order(
        chat_id=0,
        manager_name="Демо",
        client_name="Тестовый клиент",
        client_phone="+7 900 000-00-00",
        guest_count=60,
        event_date=date.today(),
        start_time=time(18, 0),
        end_time=time(23, 0),
        event_format=EventFormat.BUFFET,
        venue_city="Москва",
        venue_address="Москва",
        budget_total=Decimal("300000"),
        needs_service=True,
    )
    planner = MenuPlanner(
        catalog, commission_percent=Decimal(str(settings.commission_percent))
    )
    estimate = planner.build(order)
    xlsx, photo_pdf, plain_pdf = EstimateExporter(
        settings.output_dir, settings.menu_image_dir
    ).export_variants(estimate)
    print(f"Итого: {money(estimate.total)}")
    print(xlsx)
    print(photo_pdf)
    print(plain_pdf)


if __name__ == "__main__":
    main()

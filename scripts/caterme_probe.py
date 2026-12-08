"""Fetch a small, private CaterMe orders sample through a real browser.

Credentials are intentionally read from the process environment only.  The output
directory is created with owner-only permissions because a lead can contain PII.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

from dotenv import load_dotenv
from playwright.sync_api import sync_playwright

from catering_bot.caterme import parse_order_page

BASE_URL = "https://caterme.ru"
ORDERS_URL = f"{BASE_URL}/orders"
CHROME = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
OUTPUT_DIR = Path("runtime/caterme")
OUTPUT_PATH = OUTPUT_DIR / "orders-sample.json"


def main() -> None:
    load_dotenv()
    proxy_server = os.getenv("CATERME_PROXY")

    OUTPUT_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
    OUTPUT_DIR.chmod(0o700)

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            headless=False,
            executable_path=CHROME,
            proxy={"server": proxy_server} if proxy_server else None,
        )
        context = browser.new_context(locale="ru-RU")
        page = context.new_page()
        page.goto(ORDERS_URL, wait_until="domcontentloaded", timeout=60_000)
        links = page.locator("a").evaluate_all(
            "links => links.map(link => ({text: link.innerText.trim(), href: link.href}))"
        )
        order_links = [link for link in links if "/orders/" in link["href"]][:3]
        if len(order_links) != 3:
            raise RuntimeError(f"Expected at least three order links, received {len(order_links)}")

        orders = []
        for link in order_links:
            detail = context.new_page()
            detail.goto(link["href"], wait_until="domcontentloaded", timeout=60_000)
            parsed = parse_order_page(detail.locator("body").inner_text(), link["href"])
            orders.append(
                {
                    "source_title": link["text"],
                    "order_id": parsed.order_id,
                    "source_url": parsed.source_url,
                    "order_update": parsed.update.model_dump(mode="json", exclude_none=True),
                    "missing_from_source": parsed.missing_from_source,
                }
            )
            detail.close()
        browser.close()

    OUTPUT_PATH.write_text(
        json.dumps({"orders": orders}, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    OUTPUT_PATH.chmod(0o600)
    print(f"Saved {len(orders)} orders to {OUTPUT_PATH}")


if __name__ == "__main__":
    main()

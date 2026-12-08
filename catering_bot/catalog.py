from __future__ import annotations

import csv
import sqlite3
from decimal import Decimal, InvalidOperation
from pathlib import Path

from catering_bot import text_match
from catering_bot.db import Database
from catering_bot.models import MenuItem


def _decimal(value: str) -> Decimal:
    cleaned = value.strip().replace(" ", "").replace(",", ".")
    try:
        return Decimal(cleaned or "0")
    except InvalidOperation as error:
        raise ValueError(f"Некорректное число в каталоге: {value!r}") from error


class MenuCatalog:
    """Structured catalog access; an LLM never receives the entire 1098-row menu."""

    def __init__(self, database: Database):
        self.database = database

    def import_csv(self, path: Path | str, *, force: bool = False) -> int:
        with Path(path).open(encoding="utf-8-sig") as source:
            rows = list(csv.DictReader(source))
        values = [
            (
                int(row["ID"]),
                row["Descriptions"].strip(),
                str(_decimal(row["Price"])),
                str(_decimal(row["Output in gr/ml"])),
                row["In"].strip(),
                row["Events"].strip(),
                row["Submenu-1"].strip(),
                row["Submenu-2"].strip(),
                row["Submenu-3"].strip(),
                row["Sign"].strip(),
            )
            for row in rows
        ]
        with self.database.connect() as connection:
            count = connection.execute("SELECT COUNT(*) FROM menu_items").fetchone()[0]
            if count and not force:
                return count

            connection.executemany(
                """
                INSERT INTO menu_items(
                    id, name, price, output, unit, event,
                    submenu1, submenu2, submenu3, section
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    name = excluded.name,
                    price = excluded.price,
                    output = excluded.output,
                    unit = excluded.unit,
                    event = excluded.event,
                    submenu1 = excluded.submenu1,
                    submenu2 = excluded.submenu2,
                    submenu3 = excluded.submenu3,
                    section = excluded.section
                """,
                values,
            )
            imported_ids = {value[0] for value in values}
            stored_ids = {
                row[0] for row in connection.execute("SELECT id FROM menu_items").fetchall()
            }
            # Delete only entries actually removed from the source. Existing IDs are
            # updated in place so their reviewed tag associations survive a menu refresh.
            connection.executemany(
                "DELETE FROM menu_items WHERE id = ?",
                [(item_id,) for item_id in stored_ids - imported_ids],
            )
        return len(rows)

    @staticmethod
    def _row_to_item(row: sqlite3.Row) -> MenuItem:
        return MenuItem(
            id=row["id"],
            name=row["name"],
            price=Decimal(row["price"]),
            output=Decimal(row["output"]),
            unit=row["unit"],
            event=row["event"],
            submenu1=row["submenu1"],
            submenu2=row["submenu2"],
            submenu3=row["submenu3"],
            section=row["section"],
        )

    def get(self, item_id: int) -> MenuItem | None:
        with self.database.connect() as connection:
            row = connection.execute("SELECT * FROM menu_items WHERE id = ?", (item_id,)).fetchone()
        return self._row_to_item(row) if row else None

    @staticmethod
    def _filter(
        query: str,
        event: str | None,
        section: str | None,
        submenu: str | None,
    ) -> tuple[str, list[object]]:
        clauses: list[str] = []
        params: list[object] = []
        if query:
            # Stems, not raw words: «рыбу» has to find «Рыбное ассорти».
            for term in text_match.search_terms(query):
                clauses.append("casefold(name || ' ' || submenu1 || ' ' || submenu2) LIKE ?")
                params.append(f"%{term}%")
        if event:
            clauses.append("casefold(event) LIKE ?")
            params.append(f"%{event.casefold()}%")
        if section:
            clauses.append("casefold(section) = ?")
            params.append(section.casefold())
        if submenu:
            clauses.append("casefold(submenu1 || ' ' || submenu2) LIKE ?")
            params.append(f"%{submenu.casefold()}%")
        return " AND ".join(clauses) if clauses else "1 = 1", params

    def search(
        self,
        query: str = "",
        *,
        event: str | None = None,
        section: str | None = None,
        submenu: str | None = None,
        limit: int = 20,
        cheapest_first: bool = False,
    ) -> list[MenuItem]:
        where, params = self._filter(query, event, section, submenu)
        order = "CAST(price AS REAL), id" if cheapest_first else "id"
        params.append(max(1, min(limit, 100)))
        with self.database.connect() as connection:
            rows = connection.execute(
                f"SELECT * FROM menu_items WHERE {where} ORDER BY {order} LIMIT ?", params
            ).fetchall()
        return [self._row_to_item(row) for row in rows]

    def candidates(
        self,
        query: str = "",
        *,
        event: str | None = None,
        section: str | None = None,
        submenu: str | None = None,
    ) -> list[MenuItem]:
        """Every catalog row matching the filter, cheapest first — planner only.

        `search()` keeps its 100-row cap because its results are shown to a person or
        ranked for the editor. The planner needs the whole category instead: picking the
        premium level means reading the expensive end, and the standard level the middle,
        neither of which survives a cap applied to a 284-row section.
        """
        where, params = self._filter(query, event, section, submenu)
        with self.database.connect() as connection:
            rows = connection.execute(
                f"SELECT * FROM menu_items WHERE {where} ORDER BY CAST(price AS REAL), id",
                params,
            ).fetchall()
        return [self._row_to_item(row) for row in rows]

    def all_for_event(self, event: str) -> list[MenuItem]:
        return self.search(event=event, limit=100)

"""End-of-day cash drawer close (offline).

Compares book cash (ledger CASH) to a counted amount, records the session in
settings + audit_log, and optionally posts a balanced ledger adjustment so the
book matches the count.

A close may be **per cash box** (``cashbox_id``) or company-wide (``None``);
per-box closes are stored under their own settings key so several drawers can
be closed independently on the same day.
"""

from __future__ import annotations

import json
from datetime import date, datetime

from nano_offline.core.database import Database

LAST_CLOSE_KEY = "cash_day_close_last_json"


def _close_key(cashbox_id: int | None) -> str:
    return LAST_CLOSE_KEY if cashbox_id is None else f"{LAST_CLOSE_KEY}:{int(cashbox_id)}"


class CashDayCloseService:
    def __init__(self, db: Database):
        self.db = db

    @staticmethod
    def _box_clause(cashbox_id: int | None) -> str:
        return " AND cashbox_id=?" if cashbox_id is not None else ""

    def book_cash(self, *, cashbox_id: int | None = None) -> float:
        clause = self._box_clause(cashbox_id)
        params = (int(cashbox_id),) if cashbox_id is not None else ()
        with self.db.connect() as conn:
            row = conn.execute(
                "SELECT COALESCE(SUM(debit-credit),0) FROM ledger_entries WHERE account_code='CASH'" + clause,
                params,
            ).fetchone()
            return float(row[0] or 0)

    def today_cash_movement(self, *, cashbox_id: int | None = None) -> dict:
        today = date.today().isoformat()
        clause = self._box_clause(cashbox_id)
        params: list[object] = [today]
        if cashbox_id is not None:
            params.append(int(cashbox_id))
        with self.db.connect() as conn:
            row = conn.execute(
                "SELECT COALESCE(SUM(debit),0) AS inflow, COALESCE(SUM(credit),0) AS outflow"
                " FROM ledger_entries WHERE account_code='CASH' AND entry_date=?" + clause,
                params,
            ).fetchone()
            inflow = float(row[0] or 0)
            outflow = float(row[1] or 0)
        return {"date": today, "inflow": inflow, "outflow": outflow, "net": inflow - outflow}

    def last_close(self, *, cashbox_id: int | None = None) -> dict | None:
        with self.db.connect() as conn:
            row = conn.execute(
                "SELECT value FROM settings WHERE key=?", (_close_key(cashbox_id),)
            ).fetchone()
        if not row or not row[0]:
            return None
        try:
            return json.loads(str(row[0]))
        except Exception:
            return None

    def close_day(
        self,
        *,
        counted_cash: float,
        note: str = "",
        post_adjustment: bool = True,
        username: str | None = None,
        user_id: int | None = None,
        cashbox_id: int | None = None,
    ) -> dict:
        """Record a day close (per box when ``cashbox_id`` is given)."""
        cashbox_id = int(cashbox_id) if cashbox_id is not None else None
        book = self.book_cash(cashbox_id=cashbox_id)
        counted = float(counted_cash or 0)
        variance = counted - book
        movement = self.today_cash_movement(cashbox_id=cashbox_id)
        today = date.today().isoformat()
        now = datetime.now().isoformat(timespec="seconds")

        payload = {
            "date": today,
            "closed_at": now,
            "cashbox_id": cashbox_id,
            "book_cash": book,
            "counted_cash": counted,
            "variance": variance,
            "inflow": movement["inflow"],
            "outflow": movement["outflow"],
            "note": (note or "").strip(),
            "username": username or "",
        }

        with self.db.transaction() as conn:
            conn.execute(
                "INSERT INTO settings(key,value) VALUES(?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (_close_key(cashbox_id), json.dumps(payload, ensure_ascii=False)),
            )
            conn.execute(
                "INSERT INTO audit_log(action,entity_type,entity_id,details,user_id,username)"
                " VALUES('day_close','cash',?,?,?,?)",
                (
                    cashbox_id,
                    json.dumps(
                        {"book": book, "counted": counted, "variance": variance,
                         "note": payload["note"], "cashbox_id": cashbox_id},
                        ensure_ascii=False,
                    ),
                    user_id,
                    username,
                ),
            )
            if post_adjustment and abs(variance) > 1e-6:
                amount = abs(float(variance))
                if variance > 0:
                    conn.execute(
                        "INSERT INTO ledger_entries(entry_date,account_code,debit,credit,source_type,source_id,description,cashbox_id)"
                        " VALUES(?,?,?,?,'day_close',?,?,?)",
                        (today, "CASH", amount, 0.0, cashbox_id, f"فائض جرد الصندوق — إغلاق {today}", cashbox_id),
                    )
                    conn.execute(
                        "INSERT INTO ledger_entries(entry_date,account_code,debit,credit,source_type,source_id,description)"
                        " VALUES(?,?,?,?,'day_close',?,?)",
                        (today, "CASH_OVERAGE", 0.0, amount, cashbox_id, f"فائض جرد الصندوق — إغلاق {today}"),
                    )
                else:
                    conn.execute(
                        "INSERT INTO ledger_entries(entry_date,account_code,debit,credit,source_type,source_id,description)"
                        " VALUES(?,?,?,?,'day_close',?,?)",
                        (today, "CASH_SHORTAGE", amount, 0.0, cashbox_id, f"عجز جرد الصندوق — إغلاق {today}"),
                    )
                    conn.execute(
                        "INSERT INTO ledger_entries(entry_date,account_code,debit,credit,source_type,source_id,description,cashbox_id)"
                        " VALUES(?,?,?,?,'day_close',?,?,?)",
                        (today, "CASH", 0.0, amount, cashbox_id, f"عجز جرد الصندوق — إغلاق {today}", cashbox_id),
                    )
                payload["adjustment_posted"] = True
            else:
                payload["adjustment_posted"] = False

        payload["book_cash_after"] = self.book_cash(cashbox_id=cashbox_id)
        return payload


__all__ = ["CashDayCloseService", "LAST_CLOSE_KEY"]
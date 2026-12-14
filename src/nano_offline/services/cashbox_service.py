"""Cash boxes (الصناديق): multiple cash funds with ledger-derived balances.

The single source of truth is the general ledger: a box's balance is the net of
its ``CASH`` ledger entries (``ledger_entries.cashbox_id``). Opening balances,
transfers and day-close variances post two-sided entries tagged with the box;
receipts/payments/expenses carry their box on ``payments``/``expenses``.
"""

from __future__ import annotations

from datetime import date

from nano_offline.core import money
from nano_offline.core import event_bus
from nano_offline.core.asyncdb import Offloadable, blocking
from nano_offline.core.database import Database

EPSILON = 1e-9
DEFAULT_BOX_NAME = "الصندوق الرئيسي"
BOX_TYPES = ("نقدي", "كاشير", "خزنة", "بنكي")


class CashboxService(Offloadable):
    def __init__(self, db: Database):
        self.db = db

    # ---- internal helpers -------------------------------------------------
    @staticmethod
    def _default_id(conn) -> int:
        row = conn.execute(
            "SELECT id FROM cashboxes WHERE is_default=1 ORDER BY id LIMIT 1"
        ).fetchone()
        if row is not None:
            return int(row["id"])
        row = conn.execute("SELECT id FROM cashboxes ORDER BY id LIMIT 1").fetchone()
        if row is not None:
            return int(row["id"])
        cur = conn.execute(
            "INSERT INTO cashboxes(name,box_type,is_default,is_active) VALUES(?,?,1,1)",
            (DEFAULT_BOX_NAME, "نقدي"),
        )
        return int(cur.lastrowid)

    def default_box_id(self) -> int:
        with self.db.connect() as conn:
            return self._default_id(conn)

    @staticmethod
    def _cash_entry(conn, *, box_id, entry_date, debit, credit, source_type, source_id, description):
        conn.execute(
            "INSERT INTO ledger_entries(entry_date,account_code,debit,credit,"
            "source_type,source_id,description,cashbox_id) VALUES(?,?,?,?,?,?,?,?)",
            (entry_date, "CASH", debit, credit, source_type, source_id, description, box_id),
        )

    # ---- reads ------------------------------------------------------------
    @blocking
    def list_boxes(self, *, include_inactive: bool = True) -> list[dict]:
        sql = (
            "SELECT b.*, "
            "COALESCE((SELECT SUM(debit-credit) FROM ledger_entries l "
            "  WHERE l.account_code='CASH' AND l.cashbox_id=b.id),0) AS balance "
            "FROM cashboxes b "
        )
        if not include_inactive:
            sql += "WHERE b.is_active=1 "
        sql += "ORDER BY b.is_default DESC, b.name"
        with self.db.connect() as conn:
            return [dict(r) for r in conn.execute(sql).fetchall()]

    @blocking
    def get_box(self, box_id: int) -> dict | None:
        with self.db.connect() as conn:
            row = conn.execute(
                "SELECT b.*, COALESCE((SELECT SUM(debit-credit) FROM ledger_entries l "
                "WHERE l.account_code='CASH' AND l.cashbox_id=b.id),0) AS balance "
                "FROM cashboxes b WHERE b.id=?",
                (int(box_id),),
            ).fetchone()
            return dict(row) if row is not None else None

    @blocking
    def opening_balance(self, box_id: int) -> float:
        """The box's opening-balance posting (stored currency), for editing."""
        with self.db.connect() as conn:
            return float(conn.execute(
                "SELECT COALESCE(SUM(debit-credit),0) FROM ledger_entries "
                "WHERE source_type='cashbox_open' AND cashbox_id=?",
                (int(box_id),),
            ).fetchone()[0])

    @blocking
    def total_balance(self) -> float:
        with self.db.connect() as conn:
            return float(
                conn.execute(
                    "SELECT COALESCE(SUM(debit-credit),0) FROM ledger_entries "
                    "WHERE account_code='CASH' AND cashbox_id IS NOT NULL"
                ).fetchone()[0]
            )

    @blocking
    def transfers(self, *, limit: int = 500) -> list[dict]:
        """All cash transfers (both legs) with their box names."""
        with self.db.connect() as conn:
            rows = conn.execute(
                "SELECT l.entry_date, l.debit, l.credit, l.description, l.cashbox_id, "
                "       COALESCE(b.name,'') AS box_name "
                "FROM ledger_entries l LEFT JOIN cashboxes b ON b.id=l.cashbox_id "
                "WHERE l.source_type='cash_transfer' AND l.account_code='CASH' "
                "ORDER BY l.entry_date DESC, l.id DESC LIMIT ?",
                (int(limit),),
            ).fetchall()
            return [dict(r) for r in rows]

    @blocking
    def movements(self, box_id: int, *, limit: int = 500) -> list[dict]:
        with self.db.connect() as conn:
            return [
                dict(r)
                for r in conn.execute(
                    "SELECT entry_date,debit,credit,description,source_type,source_id "
                    "FROM ledger_entries WHERE account_code='CASH' AND cashbox_id=? "
                    "ORDER BY entry_date DESC, id DESC LIMIT ?",
                    (int(box_id), int(limit)),
                ).fetchall()
            ]

    # ---- writes -----------------------------------------------------------
    @blocking
    def display_balances(self) -> dict[int, float]:
        """Per-box balance in the CURRENT display currency, each posting at its
        own historical display_rate."""
        from nano_offline.core import currency

        with self.db.connect() as conn:
            settings = {str(r["key"]): str(r["value"]) for r in conn.execute("SELECT key,value FROM settings").fetchall()}
            code = currency.get_display_currency(settings)
            factor = "1.0" if code == currency.DISPLAY_CURRENCY_USD else f"COALESCE(display_rate, {currency.get_exchange_rate(settings)})"
            rows = conn.execute(
                f"SELECT cashbox_id, SUM((debit-credit)*{factor}) AS net FROM ledger_entries "
                "WHERE account_code='CASH' AND cashbox_id IS NOT NULL GROUP BY cashbox_id"
            ).fetchall()
        return {int(row["cashbox_id"]): float(row["net"] or 0) for row in rows}

    @staticmethod
    def _opening_snapshot(conn) -> tuple[float, str]:
        """Display rate/currency to stamp on the box opening balance now."""
        from nano_offline.core import currency

        rows = {str(r["key"]): str(r["value"]) for r in conn.execute("SELECT key,value FROM settings").fetchall()}
        return currency.get_exchange_rate(rows), currency.get_display_currency(rows)

    def create_box(
        self,
        name: str,
        *,
        box_type: str = "نقدي",
        location: str = "",
        responsible: str = "",
        code: str = "",
        opening_balance: float = 0,
        opening_date: str | None = None,
    ) -> int:
        name = str(name or "").strip()
        if not name:
            raise ValueError("اسم الصندوق مطلوب")
        with self.db.transaction() as conn:
            snap_rate, snap_code = self._opening_snapshot(conn)
            cur = conn.execute(
                "INSERT INTO cashboxes(name,box_type,location,responsible,code,opening_exchange_rate,opening_currency_code) "
                "VALUES(?,?,?,?,?,?,?)",
                (name, str(box_type or "نقدي").strip() or "نقدي",
                 (location or "").strip() or None, (responsible or "").strip() or None,
                 (code or "").strip() or None, snap_rate, snap_code),
            )
            box_id = int(cur.lastrowid)
            opening = float(opening_balance or 0)
            if abs(opening) > EPSILON:
                self._post_opening(conn, box_id, opening, opening_date)
            conn.execute(
                "INSERT INTO audit_log(action,entity_type,entity_id,details) VALUES('create','cashbox',?,?)",
                (box_id, name),
            )
            event_bus.publish(event_bus.CASHBOX_CHANGED, {"action": "create", "box_id": box_id})
            return box_id

    def update_box(self, box_id: int, *, name: str, box_type: str, location: str,
                   responsible: str, code: str, is_active: bool = True) -> None:
        name = str(name or "").strip()
        if not name:
            raise ValueError("اسم الصندوق مطلوب")
        with self.db.transaction() as conn:
            conn.execute(
                "UPDATE cashboxes SET name=?,box_type=?,location=?,responsible=?,code=?,"
                "is_active=?,updated_at=CURRENT_TIMESTAMP WHERE id=?",
                (name, str(box_type or "نقدي").strip() or "نقدي",
                 (location or "").strip() or None, (responsible or "").strip() or None,
                 (code or "").strip() or None, 1 if is_active else 0, int(box_id)),
            )
        event_bus.publish(event_bus.CASHBOX_CHANGED, {"action": "update", "box_id": int(box_id)})

    def set_default(self, box_id: int) -> None:
        with self.db.transaction() as conn:
            conn.execute("UPDATE cashboxes SET is_default=0")
            conn.execute("UPDATE cashboxes SET is_default=1,is_active=1 WHERE id=?", (int(box_id),))
        event_bus.publish(event_bus.CASHBOX_CHANGED, {"action": "default", "box_id": int(box_id)})

    def deactivate(self, box_id: int) -> None:
        with self.db.transaction() as conn:
            box = conn.execute("SELECT is_default FROM cashboxes WHERE id=?", (int(box_id),)).fetchone()
            if box is None:
                return
            balance = float(conn.execute(
                "SELECT COALESCE(SUM(debit-credit),0) FROM ledger_entries "
                "WHERE account_code='CASH' AND cashbox_id=?", (int(box_id),)
            ).fetchone()[0])
            if abs(balance) > EPSILON:
                raise ValueError("لا يمكن تعطيل صندوق له رصيد غير صفري — حوّل رصيده أولًا")
            if int(box["is_default"] or 0):
                raise ValueError("لا يمكن تعطيل الصندوق الافتراضي")
            conn.execute("UPDATE cashboxes SET is_active=0 WHERE id=?", (int(box_id),))
        event_bus.publish(event_bus.CASHBOX_CHANGED, {"action": "deactivate", "box_id": int(box_id)})

    def _post_opening(self, conn, box_id: int, amount: float, when: str | None) -> None:
        entry_date = (when or date.today().isoformat())
        amount = money.quantized(abs(amount))
        debit = amount if amount > 0 else 0.0
        credit = -amount if amount < 0 else 0.0
        self._cash_entry(
            conn, box_id=box_id, entry_date=entry_date, debit=debit, credit=credit,
            source_type="cashbox_open", source_id=box_id, description="رصيد افتتاحي — صندوق",
        )
        # Equity side (not tied to a box).
        conn.execute(
            "INSERT INTO ledger_entries(entry_date,account_code,debit,credit,source_type,source_id,description)"
            " VALUES(?,?,?,?,?,?,?)",
            (entry_date, "OPENING_EQUITY", credit, debit, "cashbox_open", box_id, "رصيد افتتاحي — صندوق"),
        )

    def set_opening_balance(
        self, box_id: int, amount: float, *, when: str | None = None,
        rate: float | None = None, code: str | None = None,
    ) -> None:
        """Set/replace a box's opening balance (reverses any prior opening).

        ``rate``/``code`` pin the historical display snapshot; when omitted the
        current settings are captured so a fresh opening behaves as before.
        """
        with self.db.transaction() as conn:
            conn.execute(
                "DELETE FROM ledger_entries WHERE source_type='cashbox_open' AND source_id=?",
                (int(box_id),),
            )
            snap_rate, snap_code = self._opening_snapshot(conn)
            if rate is not None and float(rate) > 0:
                snap_rate = float(rate)
            if code:
                snap_code = str(code).strip().upper()
            conn.execute(
                "UPDATE cashboxes SET opening_exchange_rate=?,opening_currency_code=?,updated_at=CURRENT_TIMESTAMP WHERE id=?",
                (snap_rate, snap_code, int(box_id)),
            )
            if abs(float(amount or 0)) > EPSILON:
                self._post_opening(conn, int(box_id), float(amount), when)
        event_bus.publish(event_bus.CASHBOX_CHANGED, {"action": "opening", "box_id": int(box_id)})

    def set_opening_bulk(self, openings: dict[int, float], *, when: str | None = None) -> None:
        for box_id, amount in openings.items():
            self.set_opening_balance(int(box_id), float(amount), when=when)

    def transfer(self, from_id: int, to_id: int, amount: float, *,
                 transfer_date: str | None = None, notes: str = "") -> None:
        from_id, to_id = int(from_id), int(to_id)
        amount = money.quantized(abs(float(amount or 0)))
        if from_id == to_id:
            raise ValueError("لا يمكن التحويل إلى نفس الصندوق")
        if amount <= EPSILON:
            raise ValueError("المبلغ غير صحيح")
        when = transfer_date or date.today().isoformat()
        with self.db.transaction() as conn:
            for bid in (from_id, to_id):
                if conn.execute("SELECT 1 FROM cashboxes WHERE id=?", (bid,)).fetchone() is None:
                    raise ValueError("الصندوق غير موجود")
            self._cash_entry(conn, box_id=from_id, entry_date=when, debit=0.0, credit=amount,
                             source_type="cash_transfer", source_id=to_id,
                             description=(notes or "").strip() or "تحويل صادر")
            self._cash_entry(conn, box_id=to_id, entry_date=when, debit=amount, credit=0.0,
                             source_type="cash_transfer", source_id=from_id,
                             description=(notes or "").strip() or "تحويل وارد")
        event_bus.publish(event_bus.CASHBOX_CHANGED, {"action": "transfer", "box_id": from_id, "to_id": to_id})

    def box_balance(self, box_id: int) -> float:
        with self.db.connect() as conn:
            return float(conn.execute(
                "SELECT COALESCE(SUM(debit-credit),0) FROM ledger_entries "
                "WHERE account_code='CASH' AND cashbox_id=?", (int(box_id),)
            ).fetchone()[0])

    def reconcile(self, box_id: int, counted: float, *, when: str | None = None,
                  post_adjustment: bool = True) -> dict:
        """Compare a box's ledger balance to the counted cash and (optionally)
        post the variance so the ledger matches the physical count."""
        box_id = int(box_id)
        counted = money.quantized(float(counted or 0))
        entry_date = when or date.today().isoformat()
        with self.db.transaction() as conn:
            book = float(conn.execute(
                "SELECT COALESCE(SUM(debit-credit),0) FROM ledger_entries "
                "WHERE account_code='CASH' AND cashbox_id=?", (box_id,)
            ).fetchone()[0])
            variance = counted - book
            if post_adjustment and abs(variance) > EPSILON:
                if variance > 0:
                    self._cash_entry(conn, box_id=box_id, entry_date=entry_date, debit=variance, credit=0.0,
                                     source_type="cashbox_close", source_id=box_id, description="فائض جرد — صندوق")
                    conn.execute(
                        "INSERT INTO ledger_entries(entry_date,account_code,debit,credit,source_type,source_id,description)"
                        " VALUES(?,?,?,?,?,?,?)",
                        (entry_date, "CASH_OVERAGE", 0.0, variance, "cashbox_close", box_id, "فائض جرد — صندوق"),
                    )
                else:
                    self._cash_entry(conn, box_id=box_id, entry_date=entry_date, debit=0.0, credit=-variance,
                                     source_type="cashbox_close", source_id=box_id, description="عجز جرد — صندوق")
                    conn.execute(
                        "INSERT INTO ledger_entries(entry_date,account_code,debit,credit,source_type,source_id,description)"
                        " VALUES(?,?,?,?,?,?,?)",
                        (entry_date, "CASH_SHORTAGE", -variance, 0.0, "cashbox_close", box_id, "عجز جرد — صندوق"),
                    )
            event_bus.publish(event_bus.CASHBOX_CHANGED, {"action": "reconcile", "box_id": box_id})
            return {"box_id": box_id, "book": money.quantized(book), "counted": counted,
                    "variance": money.quantized(variance), "date": entry_date}

    def box_types(self) -> list[str]:
        return list(BOX_TYPES)


__all__ = ["CashboxService", "BOX_TYPES", "DEFAULT_BOX_NAME"]
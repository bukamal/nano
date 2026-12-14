from __future__ import annotations

import math

from nano_offline.core.asyncdb import Offloadable, blocking
from nano_offline.core.database import Database
from nano_offline.core import event_bus
from nano_offline.core import money
from nano_offline.core import search_index
from nano_offline.services.accounting_rebuilder import AccountingRebuilder

_UNSET = object()


class PartyRepository(Offloadable):
    def __init__(self, db: Database, table: str):
        if table not in {"customers", "suppliers"}:
            raise ValueError(table)
        self.db = db
        self.table = table

    @property
    def party_type(self) -> str:
        return "customer" if self.table == "customers" else "supplier"

    @blocking
    def list(
        self,
        search: str = "",
        limit: int | None = None,
        offset: int = 0,
        *,
        include_system: bool = False,
    ) -> list[dict]:
        """Parties filtered by substring name, with optional paging.

        System parties (e.g. the restaurant "طلبات مفتوحة" open-orders account)
        are hidden unless ``include_system`` is set -- they exist for
        accounting, not for the user to pick or browse.
        """
        with self.db.connect() as conn:
            query = search.strip()
            fts_table = f"{self.table}_fts"
            use_fts = search_index.is_fts_eligible(conn, fts_table, query)
            hide_system = self.table == "customers" and not include_system
            sql = f"SELECT {self.table}.* FROM {self.table}"
            params: list = []
            if use_fts:
                sql += f" JOIN {fts_table} ON {fts_table}.rowid = {self.table}.id"
            conditions: list[str] = []
            if query:
                if use_fts:
                    conditions.append(f"{fts_table} MATCH ?")
                    params.append(search_index.match_expression(query))
                else:
                    conditions.append("name LIKE ? ESCAPE '\\'")
                    params.append(search_index.like_pattern(query))
            if hide_system:
                conditions.append(f"{self.table}.is_system=0")
            if conditions:
                sql += " WHERE " + " AND ".join(conditions)
            sql += " ORDER BY name"
            if limit is not None:
                sql += " LIMIT ? OFFSET ?"
                params.extend([int(limit), int(offset)])
            try:
                return [dict(r) for r in conn.execute(sql, params).fetchall()]
            except Exception:
                if not use_fts:
                    raise
                # FTS path unavailable at runtime; retry with the LIKE fallback.
                like_conditions: list[str] = []
                like_params: list = []
                if query:
                    like_conditions.append("name LIKE ? ESCAPE '\\'")
                    like_params.append(search_index.like_pattern(query))
                if hide_system:
                    like_conditions.append(f"{self.table}.is_system=0")
                like = f"SELECT {self.table}.* FROM {self.table}"
                if like_conditions:
                    like += " WHERE " + " AND ".join(like_conditions)
                like += " ORDER BY name"
                if limit is not None:
                    like += " LIMIT ? OFFSET ?"
                    like_params.extend([int(limit), int(offset)])
                return [dict(r) for r in conn.execute(like, like_params).fetchall()]

    @blocking
    def count(self, search: str = "", *, include_system: bool = False) -> int:
        """Total parties matching ``search`` (literal name substring)."""
        query = search.strip()
        hide_system = self.table == "customers" and not include_system
        with self.db.connect() as conn:
            if query:
                row = conn.execute(
                    f"SELECT COUNT(*) FROM {self.table} WHERE name LIKE ? ESCAPE '\\'"
                    + (" AND is_system=0" if hide_system else ""),
                    (search_index.like_pattern(query),),
                ).fetchone()
            else:
                row = conn.execute(
                    f"SELECT COUNT(*) FROM {self.table}" + (" WHERE is_system=0" if hide_system else "")
                ).fetchone()
            return int(row[0])

    @blocking
    def get(self, party_id: int) -> dict | None:
        with self.db.connect() as conn:
            row = conn.execute(f"SELECT * FROM {self.table} WHERE id=?", (party_id,)).fetchone()
            return dict(row) if row else None

    @blocking
    def activity_summary(self, party_id: int) -> dict:
        party = self.get(party_id)
        if party is None:
            raise ValueError("الحساب غير موجود")
        id_column = "customer_id" if self.table == "customers" else "supplier_id"
        invoice_type = "sale" if self.table == "customers" else "purchase"
        with self.db.connect() as conn:
            stats = conn.execute(
                f"""SELECT COUNT(*) AS invoice_count, COALESCE(SUM(total),0) AS invoice_total,
                           COALESCE(SUM(paid_amount),0) AS paid_total,
                           COALESCE(SUM(MAX(total-paid_amount,0)),0) AS outstanding_total,
                           MAX(invoice_date) AS last_invoice_date
                    FROM invoices WHERE type=? AND {id_column}=? AND status='posted'""",
                (invoice_type, party_id),
            ).fetchone()
            recent = conn.execute(
                f"""SELECT id,type,invoice_date,reference,total,paid_amount,
                           MAX(total-paid_amount,0) AS remaining_amount
                    FROM invoices WHERE type=? AND {id_column}=? AND status='posted'
                    ORDER BY invoice_date DESC,id DESC LIMIT 8""",
                (invoice_type, party_id),
            ).fetchall()
        result = dict(party)
        result.update(dict(stats))
        result["recent_invoices"] = [dict(r) for r in recent]
        return result

    # ------------------------------------------------------- field validation
    @staticmethod
    def _clean_opening(value) -> float:
        try:
            number = float(value or 0)
        except (TypeError, ValueError):
            raise ValueError("الرصيد الافتتاحي غير صحيح") from None
        if not math.isfinite(number):
            raise ValueError("الرصيد الافتتاحي غير صحيح")
        return money.quantized(number)

    @staticmethod
    def _clean_currency(value) -> str:
        code = str(value or "").strip().upper()
        if code in ("", "SYP", "USD"):
            return code
        raise ValueError("عملة الطرف يجب أن تكون ل.س أو $ أو موروثة")

    @staticmethod
    def _clean_credit_limit(value) -> float:
        try:
            number = float(value or 0)
        except (TypeError, ValueError):
            raise ValueError("سقف الائتمان غير صحيح") from None
        if not math.isfinite(number) or number < 0:
            raise ValueError("سقف الائتمان يجب أن يكون رقمًا غير سالب")
        return money.quantized(number)

    def _opening_snapshot(self, conn) -> tuple[float, str]:
        """The display rate/currency to stamp on an opening balance right now."""
        from nano_offline.core import currency

        rows = {str(r["key"]): str(r["value"]) for r in conn.execute("SELECT key,value FROM settings").fetchall()}
        return currency.get_exchange_rate(rows), currency.get_display_currency(rows)

    @blocking
    def display_balances(self) -> dict[int, float]:
        """Per-party balance in the CURRENT display currency.

        The balance is a *live* USD debt, so it is converted at today's rate and
        therefore revalues when the rate changes. It sums the party's own
        account only (``AR`` for customers, ``AP`` for suppliers) so the
        opening-balance pair -- which is posted with ``party_id`` on both the
        party account and ``OPENING_EQUITY`` -- does not cancel itself. The sign
        follows the stored natural balance (payable positive for suppliers).
        """
        from nano_offline.core import currency

        with self.db.connect() as conn:
            settings = {str(r["key"]): str(r["value"]) for r in conn.execute("SELECT key,value FROM settings").fetchall()}
            code = currency.get_display_currency(settings)
            factor = 1.0 if code == currency.DISPLAY_CURRENCY_USD else currency.get_exchange_rate(settings)
            account = "AR" if self.party_type == "customer" else "AP"
            sign = 1.0 if self.party_type == "customer" else -1.0
            rows = conn.execute(
                "SELECT party_id, SUM(debit-credit) AS net FROM ledger_entries "
                "WHERE party_type=? AND party_id IS NOT NULL AND account_code=? GROUP BY party_id",
                (self.party_type, account),
            ).fetchall()
        return {int(row["party_id"]): float(row["net"] or 0) * factor * sign for row in rows}

    @blocking
    def create(
        self,
        name: str,
        phone: str | None = None,
        address: str | None = None,
        *,
        opening_balance: float = 0,
        opening_balance_date: str | None = None,
        currency: str | None = None,
        credit_limit: float = 0,
        notes: str | None = None,
    ) -> int:
        name = name.strip()
        if not name:
            raise ValueError("الاسم مطلوب")
        opening = self._clean_opening(opening_balance)
        code = self._clean_currency(currency)
        limit = self._clean_credit_limit(credit_limit)
        with self.db.transaction() as conn:
            try:
                snap_rate, snap_code = self._opening_snapshot(conn)
                cur = conn.execute(
                    f"""INSERT INTO {self.table}(
                           name,phone,address,opening_balance,opening_balance_date,currency,credit_limit,notes,
                           opening_exchange_rate,opening_currency_code
                       ) VALUES(?,?,?,?,?,?,?,?,?,?)""",
                    (
                        name, phone or None, address or None, opening,
                        (opening_balance_date or None), code, limit, (notes or None),
                        snap_rate, snap_code,
                    ),
                )
            except Exception as exc:
                if "UNIQUE" in str(exc).upper():
                    raise ValueError("يوجد سجل بنفس الاسم") from exc
                raise
            party_id = int(cur.lastrowid)
            # Opening balance -> balanced OPENING_EQUITY ledger pair + balance.
            AccountingRebuilder.sync_party_opening(conn, self.table, party_id=party_id)
            conn.execute(
                "INSERT INTO audit_log(action,entity_type,entity_id,details) VALUES('create',?,?,?)",
                (self.table[:-1], party_id, name),
            )
        event_bus.publish(event_bus.PARTY_CREATED, {"party_type": self.party_type, "party_id": party_id, "name": name})
        return party_id

    @blocking
    def update(
        self,
        party_id: int,
        name: str,
        phone: str | None = None,
        address: str | None = None,
        *,
        opening_balance=_UNSET,
        opening_balance_date=_UNSET,
        currency=_UNSET,
        credit_limit=_UNSET,
        notes=_UNSET,
    ) -> None:
        name = name.strip()
        if not name:
            raise ValueError("الاسم مطلوب")
        with self.db.transaction() as conn:
            if conn.execute(f"SELECT 1 FROM {self.table} WHERE id=?", (party_id,)).fetchone() is None:
                raise ValueError("الحساب غير موجود")
            fields: dict[str, object] = {
                "name": name,
                "phone": phone or None,
                "address": address or None,
            }
            current = conn.execute(
                f"SELECT opening_balance FROM {self.table} WHERE id=?", (party_id,)
            ).fetchone()
            old_opening = float(current["opening_balance"] or 0) if current is not None else 0.0
            opening_changed = False
            if opening_balance is not _UNSET:
                cleaned = self._clean_opening(opening_balance)
                fields["opening_balance"] = cleaned
                opening_changed = abs(cleaned - old_opening) > 1e-9
            if opening_balance_date is not _UNSET:
                fields["opening_balance_date"] = (opening_balance_date or None)
            if opening_changed:
                # Re-stamp the historical rate only when the balance is actually
                # changed (editing a phone number must not reprice the opening).
                snap_rate, snap_code = self._opening_snapshot(conn)
                fields["opening_exchange_rate"] = snap_rate
                fields["opening_currency_code"] = snap_code
            if currency is not _UNSET:
                fields["currency"] = self._clean_currency(currency)
            if credit_limit is not _UNSET:
                fields["credit_limit"] = self._clean_credit_limit(credit_limit)
            if notes is not _UNSET:
                fields["notes"] = (notes or None)
            assignments = ",".join(f"{column}=?" for column in fields)
            conn.execute(
                f"UPDATE {self.table} SET {assignments},updated_at=CURRENT_TIMESTAMP WHERE id=?",
                [*fields.values(), party_id],
            )
            # Re-derive the opening pair (and the party balance) from the new
            # columns; allowed after activity, the change is audited below.
            AccountingRebuilder.sync_party_opening(conn, self.table, party_id=party_id)
            conn.execute(
                "INSERT INTO audit_log(action,entity_type,entity_id,details) VALUES('update',?,?,?)",
                (self.table[:-1], party_id, name),
            )
        event_bus.publish(event_bus.PARTY_UPDATED, {"party_type": self.party_type, "party_id": party_id, "name": name})

    @blocking
    def delete(self, party_id: int) -> None:
        with self.db.transaction() as conn:
            related = "customer_id" if self.table == "customers" else "supplier_id"
            invoice = conn.execute(f"SELECT 1 FROM invoices WHERE {related}=? LIMIT 1", (party_id,)).fetchone()
            payment = conn.execute(f"SELECT 1 FROM payments WHERE {related}=? LIMIT 1", (party_id,)).fetchone()
            if invoice or payment:
                raise ValueError("لا يمكن الحذف لوجود حركات مالية مرتبطة")
            conn.execute(f"DELETE FROM {self.table} WHERE id=?", (party_id,))
        event_bus.publish(event_bus.PARTY_DELETED, {"party_type": self.party_type, "party_id": party_id})

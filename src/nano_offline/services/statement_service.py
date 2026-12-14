from __future__ import annotations

from nano_offline.core import currency
from nano_offline.core.database import Database


class StatementService:
    def __init__(self, db: Database):
        self.db = db

    def _display_ctx(self, conn):
        settings = {str(r["key"]): str(r["value"]) for r in conn.execute("SELECT key,value FROM settings").fetchall()}
        code = currency.get_display_currency(settings)
        current = currency.get_exchange_rate(settings)

        def rate_of(display_rate) -> float:
            if code == currency.DISPLAY_CURRENCY_USD:
                return 1.0
            try:
                rate = float(display_rate or 0)
            except (TypeError, ValueError):
                rate = 0.0
            return rate if rate > 0 else current

        return code, current, rate_of

    def party_statement(
        self,
        party_type: str,
        party_id: int,
        *,
        date_from: str | None = None,
        date_to: str | None = None,
    ) -> dict:
        table, account, sign = self._party_contract(party_type)
        with self.db.connect() as conn:
            party = conn.execute(f"SELECT * FROM {table} WHERE id=?", (party_id,)).fetchone()
            if party is None:
                raise ValueError("الحساب غير موجود")

            _code, _cur, _rate_of = self._display_ctx(conn)

            before_sql = "SELECT COALESCE(SUM(debit-credit),0) FROM ledger_entries WHERE party_type=? AND party_id=? AND account_code=?"
            params: list[object] = [party_type, party_id, account]
            # Opening balances are a starting balance, never a period movement:
            # always fold them into the opening figure (and exclude them from
            # the rows below) so a statement never shows the opening inside the
            # period's closing total.
            if date_from:
                before_sql += " AND (source_type='opening' OR entry_date<?)"
                params.append(date_from)
            else:
                before_sql += " AND source_type='opening'"
            raw_opening = float(conn.execute(before_sql, params).fetchone()[0])
            opening = raw_opening if sign == 1 else -raw_opening
            # Balances (opening/running) are live USD debts shown at today's
            # rate, so they revalue when the rate changes. Individual movements
            # keep their own historical snapshot below (and in the grid rows).
            current_factor = 1.0 if _code == currency.DISPLAY_CURRENCY_USD else _cur
            opening_disp = opening * current_factor

            # Historical rate/currency for this specific movement -- pulled from
            # whichever source document produced it, so each row can be printed
            # at the rate that actually applied when it happened (invoices and
            # payments/vouchers each carry their own snapshot; see
            # invoice_exchange_rate / payment_exchange_rate).
            sql = """SELECT le.id,le.entry_date,le.account_code,le.debit,le.credit,
                            le.source_type,le.source_id,le.description,le.created_at,le.display_rate,
                            CASE le.source_type
                                WHEN 'invoice' THEN i.invoice_exchange_rate
                                WHEN 'payment' THEN p.payment_exchange_rate
                            END AS movement_exchange_rate,
                            CASE le.source_type
                                WHEN 'invoice' THEN i.invoice_currency_code
                                WHEN 'payment' THEN p.payment_currency_code
                            END AS movement_currency_code,
                            CASE le.source_type
                                WHEN 'invoice' THEN i.invoice_currency_symbol
                                WHEN 'payment' THEN p.payment_currency_symbol
                            END AS movement_currency_symbol
                     FROM ledger_entries le
                     LEFT JOIN invoices i ON le.source_type='invoice' AND i.id=le.source_id
                     LEFT JOIN payments p ON le.source_type='payment' AND p.id=le.source_id
                     WHERE le.party_type=? AND le.party_id=? AND le.account_code=?
                       AND le.source_type<>'opening'"""
            row_params: list[object] = [party_type, party_id, account]
            if date_from:
                sql += " AND le.entry_date>=?"
                row_params.append(date_from)
            if date_to:
                sql += " AND le.entry_date<=?"
                row_params.append(date_to)
            sql += " ORDER BY le.entry_date,le.id"
            ledger_rows = conn.execute(sql, row_params).fetchall()

            running = opening
            rows: list[dict] = []
            debit_total = 0.0
            credit_total = 0.0
            debit_disp = 0.0
            credit_disp = 0.0
            for raw in ledger_rows:
                row = dict(raw)
                debit = float(row["debit"] or 0)
                credit = float(row["credit"] or 0)
                factor = _rate_of(row.get("display_rate"))
                movement = (debit - credit) if sign == 1 else (credit - debit)
                running += movement
                debit_total += debit
                credit_total += credit
                debit_disp += debit * factor
                credit_disp += credit * factor
                row["movement"] = movement
                row["balance"] = running
                row["source_label"] = self._source_label(row["source_type"])
                rows.append(row)

            invoice_type = "sale" if party_type == "customer" else "purchase"
            column = "customer_id" if party_type == "customer" else "supplier_id"
            open_invoices = [
                dict(r)
                for r in conn.execute(
                    f"""SELECT id,invoice_date,reference,total,paid_amount,(total-paid_amount) AS remaining_amount
                        FROM invoices
                        WHERE type=? AND {column}=? AND total-paid_amount>1e-9
                        ORDER BY invoice_date,id""",
                    (invoice_type, party_id),
                ).fetchall()
            ]

            current_balance = float(party["balance"] or 0)
            return {
                "party": dict(party),
                "party_type": party_type,
                "opening_balance": opening,
                "rows": rows,
                "debit_total": debit_total,
                "credit_total": credit_total,
                "closing_balance": running,
                "opening_balance_display": opening_disp,
                "debit_total_display": debit_disp,
                "credit_total_display": credit_disp,
                "closing_balance_display": running * current_factor,
                "current_balance": current_balance,
                "open_invoices": open_invoices,
                "credit_balance": abs(current_balance) if current_balance < 0 else 0.0,
            }

    def parties_summary(self, party_type: str) -> list[dict]:
        table, _, _ = self._party_contract(party_type)
        invoice_type = "sale" if party_type == "customer" else "purchase"
        column = "customer_id" if party_type == "customer" else "supplier_id"
        with self.db.connect() as conn:
            rows = conn.execute(
                f"""SELECT p.*,
                           (SELECT COUNT(*) FROM invoices i WHERE i.type=? AND i.{column}=p.id) AS invoice_count,
                           (SELECT COUNT(*) FROM invoices i WHERE i.type=? AND i.{column}=p.id AND i.total-i.paid_amount>1e-9) AS open_invoice_count
                    FROM {table} p
                    ORDER BY ABS(p.balance) DESC,p.name""",
                (invoice_type, invoice_type),
            ).fetchall()
            return [dict(r) for r in rows]

    @staticmethod
    def _party_contract(party_type: str) -> tuple[str, str, int]:
        if party_type == "customer":
            return "customers", "AR", 1
        if party_type == "supplier":
            # Supplier business balance is liability: credit increases it.
            return "suppliers", "AP", -1
        raise ValueError("نوع الحساب غير صحيح")

    @staticmethod
    def _source_label(source_type: str) -> str:
        return {
            "invoice": "فاتورة",
            "payment": "دفعة",
            "expense": "مصروف",
            "day_close": "تسوية",
            "opening": "رصيد افتتاحي",
        }.get(str(source_type), str(source_type))

    # General-ledger account registry: every account_code the rebuilder and
    # services post into, with its Arabic label and normal-balance nature
    # (which side a positive balance sits on). Unknown future codes fall
    # back to a debit nature and their raw code as label -- trial_balance()
    # and account_statement() never crash on them.
    ACCOUNT_LABELS: dict[str, tuple[str, str]] = {
        "CASH": ("الصندوق", "debit"),
        "AR": ("العملاء", "debit"),
        "AP": ("الموردون", "credit"),
        "SALES": ("المبيعات", "credit"),
        "PURCHASES": ("المشتريات", "debit"),
        "COGS": ("تكلفة البضاعة", "debit"),
        "INVENTORY": ("المخزون", "debit"),
        "EXPENSE": ("المصروفات", "debit"),
        "OPENING_EQUITY": ("رأس المال / حقوق الملكية الافتتاحية", "credit"),
        # Cash-count variance accounts: a day close that posts an adjustment
        # books the surplus as other income and the shortfall as other expense
        # so every posting stays two-sided (see CashDayCloseService.close_day).
        "CASH_OVERAGE": ("فائض جرد الصندوق", "credit"),
        "CASH_SHORTAGE": ("عجز جرد الصندوق", "debit"),
    }

    @classmethod
    def account_info(cls, code: str) -> tuple[str, str]:
        return cls.ACCOUNT_LABELS.get(str(code), (str(code), "debit"))

    def trial_balance(self) -> dict:
        """Trial balance over all ledger postings.

        One row per known account (zero rows included, as a real trial
        balance lists every account), each with its debit/credit totals and
        its balance on the account's normal side, plus grand totals and a
        balanced flag. A posted day-close adjustment is booked two-sided
        (CASH against CASH_OVERAGE / CASH_SHORTAGE), so it keeps the trial
        balance balanced instead of showing as a difference.
        """
        with self.db.connect() as conn:
            _code, _cur, _rate_of = self._display_ctx(conn)
            _led = "1.0" if _code == currency.DISPLAY_CURRENCY_USD else f"COALESCE(display_rate, {_cur})"
            sums = {
                str(r["account_code"]): (float(r["d"] or 0), float(r["c"] or 0))
                for r in conn.execute(
                    "SELECT account_code, COALESCE(SUM(debit),0) AS d, COALESCE(SUM(credit),0) AS c"
                    " FROM ledger_entries GROUP BY account_code"
                ).fetchall()
            }
            sums_disp = {
                str(r["account_code"]): (float(r["d"] or 0), float(r["c"] or 0))
                for r in conn.execute(
                    f"SELECT account_code, COALESCE(SUM(debit*{_led}),0) AS d, COALESCE(SUM(credit*{_led}),0) AS c"
                    " FROM ledger_entries GROUP BY account_code"
                ).fetchall()
            }
            known = [r["account_code"] for r in conn.execute(
                "SELECT DISTINCT account_code FROM ledger_entries"
            ).fetchall()]
            codes = list(self.ACCOUNT_LABELS) + [c for c in known if c not in self.ACCOUNT_LABELS]
            accounts = []
            total_debit = 0.0
            total_credit = 0.0
            for code in codes:
                d, c = sums.get(str(code), (0.0, 0.0))
                label, nature = self.account_info(code)
                balance = (d - c) if nature == "debit" else (c - d)
                accounts.append({
                    "code": code, "label": label, "nature": nature,
                    "debit": d, "credit": c, "balance": balance,
                })
                total_debit += d
                total_credit += c
            total_debit_disp = sum(v[0] for v in sums_disp.values())
            total_credit_disp = sum(v[1] for v in sums_disp.values())
            return {
                "accounts": accounts,
                "total_debit": total_debit,
                "total_credit": total_credit,
                "difference": total_debit - total_credit,
                "balanced": abs(total_debit - total_credit) <= 1e-6,
                "total_debit_display": total_debit_disp,
                "total_credit_display": total_credit_disp,
                "difference_display": total_debit_disp - total_credit_disp,
            }

    def account_statement(
        self,
        account_code: str,
        *,
        date_from: str | None = None,
        date_to: str | None = None,
    ) -> dict:
        """Chronological statement for one GL account, same shape as
        party_statement: opening balance, ordered movements with running
        balances, debit/credit totals, and source labels -- except party
        names are resolved per row (a CASH or SALES movement usually has
        no party at all)."""
        code = str(account_code)
        _, nature = self.account_info(code)
        sign = 1 if nature == "debit" else -1

        def _signed(debit: float, credit: float) -> float:
            return (debit - credit) if sign == 1 else (credit - debit)

        with self.db.connect() as conn:
            _code, _cur, _rate_of = self._display_ctx(conn)
            params: list[object] = [code]
            before_sql = "SELECT COALESCE(SUM(debit-credit),0) FROM ledger_entries WHERE account_code=?"
            if date_from:
                before_sql += " AND entry_date<?"
                params.append(date_from)
            else:
                before_sql += " AND 1=0"
            raw_opening = float(conn.execute(before_sql, params).fetchone()[0])
            opening = raw_opening if sign == 1 else -raw_opening
            _factor = "1.0" if _code == currency.DISPLAY_CURRENCY_USD else f"COALESCE(display_rate, {_cur})"
            raw_opening_disp = float(conn.execute(
                before_sql.replace("COALESCE(SUM(debit-credit),0)", f"COALESCE(SUM((debit-credit)*{_factor}),0)"), params
            ).fetchone()[0])
            opening_disp = raw_opening_disp if sign == 1 else -raw_opening_disp
            sql = """SELECT le.id,le.entry_date,le.account_code,le.debit,le.credit,
                            le.source_type,le.source_id,le.description,le.created_at,le.display_rate,
                            le.party_type,le.party_id,
                            COALESCE(c.name, s.name) AS party_name
                     FROM ledger_entries le
                     LEFT JOIN customers c ON le.party_type='customer' AND c.id=le.party_id
                     LEFT JOIN suppliers s ON le.party_type='supplier' AND s.id=le.party_id
                     WHERE le.account_code=?"""
            row_params: list[object] = [code]
            if date_from:
                sql += " AND le.entry_date>=?"
                row_params.append(date_from)
            if date_to:
                sql += " AND le.entry_date<=?"
                row_params.append(date_to)
            sql += " ORDER BY le.entry_date,le.id"
            running = opening
            rows: list[dict] = []
            debit_total = 0.0
            credit_total = 0.0
            debit_disp = 0.0
            credit_disp = 0.0
            for raw in conn.execute(sql, row_params).fetchall():
                row = dict(raw)
                debit = float(row["debit"] or 0)
                credit = float(row["credit"] or 0)
                factor = _rate_of(row.get("display_rate"))
                movement = _signed(debit, credit)
                running += movement
                debit_total += debit
                credit_total += credit
                debit_disp += debit * factor
                credit_disp += credit * factor
                row["movement"] = movement
                row["balance"] = running
                row["source_label"] = self._source_label(row["source_type"])
                rows.append(row)
            return {
                "code": code,
                "label": self.account_info(code)[0],
                "nature": nature,
                "opening_balance": opening,
                "rows": rows,
                "debit_total": debit_total,
                "credit_total": credit_total,
                "closing_balance": running,
                "opening_balance_display": opening_disp,
                "debit_total_display": debit_disp,
                "credit_total_display": credit_disp,
                "closing_balance_display": opening_disp + (_signed(debit_disp, credit_disp)),
            }

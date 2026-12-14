from __future__ import annotations

import json
from datetime import date, timedelta

from nano_offline.core import currency, invoice_settings
from nano_offline.services.accounting_rebuilder import OPENING_BALANCE_MARKER
from nano_offline.core.asyncdb import Offloadable, blocking
from nano_offline.core.database import Database

EPSILON = 1e-9


class ReportingService(Offloadable):
    """Read-only local reports derived from source documents and rebuilt ledger state."""

    def __init__(self, db: Database):
        self.db = db

    @staticmethod
    def _normalize_dates(date_from: str | None, date_to: str | None) -> tuple[str | None, str | None]:
        start = (date_from or "").strip() or None
        end = (date_to or "").strip() or None
        for value in (start, end):
            if value:
                try:
                    date.fromisoformat(value)
                except ValueError as exc:
                    raise ValueError("التاريخ يجب أن يكون بصيغة YYYY-MM-DD") from exc
        if start and end and start > end:
            raise ValueError("تاريخ البداية يجب ألا يكون بعد تاريخ النهاية")
        return start, end

    @staticmethod
    def _date_clause(column: str, date_from: str | None, date_to: str | None) -> tuple[str, list[object]]:
        clauses: list[str] = []
        params: list[object] = []
        if date_from:
            clauses.append(f"{column}>=?")
            params.append(date_from)
        if date_to:
            clauses.append(f"{column}<=?")
            params.append(date_to)
        return (" AND ".join(clauses) if clauses else "1=1"), params

    @blocking
    def income_statement(self, *, date_from: str | None = None, date_to: str | None = None) -> dict:
        date_from, date_to = self._normalize_dates(date_from, date_to)
        clause, params = self._date_clause("i.invoice_date", date_from, date_to)
        opening_clause, opening_params = self._date_clause("i.invoice_date", None, date_to)
        e_clause, e_params = self._date_clause("e.expense_date", date_from, date_to)
        with self.db.connect() as conn:
            _settings = {str(r["key"]): str(r["value"]) for r in conn.execute("SELECT key,value FROM settings").fetchall()}
            _code = currency.get_display_currency(_settings)
            _cur = currency.get_exchange_rate(_settings)
            _inv = "1.0" if _code == currency.DISPLAY_CURRENCY_USD else f"COALESCE(i.invoice_exchange_rate, {_cur})"
            sales = float(conn.execute(
                f"SELECT COALESCE(SUM(i.total),0) FROM invoices i WHERE i.type='sale' AND {clause}", params
            ).fetchone()[0])
            opening_inventory = float(conn.execute(
                f"SELECT COALESCE(SUM(i.total),0) FROM invoices i WHERE i.type='purchase' "
                f"AND i.notes LIKE ? AND {opening_clause}",
                [f"%{OPENING_BALANCE_MARKER}%", *opening_params],
            ).fetchone()[0])
            purchases = float(conn.execute(
                f"SELECT COALESCE(SUM(i.total),0) FROM invoices i WHERE i.type='purchase' "
                f"AND COALESCE(i.notes,'') NOT LIKE ? AND {clause}",
                [f"%{OPENING_BALANCE_MARKER}%", *params],
            ).fetchone()[0])
            cogs = float(conn.execute(
                f"""SELECT COALESCE(SUM(il.cost_amount),0)
                    FROM invoice_lines il JOIN invoices i ON i.id=il.invoice_id
                    WHERE i.type='sale' AND {clause}""", params
            ).fetchone()[0])
            expenses = float(conn.execute(
                f"SELECT COALESCE(SUM(e.amount),0) FROM expenses e WHERE {e_clause}", e_params
            ).fetchone()[0])
            expense_rows = [dict(r) for r in conn.execute(
                f"""SELECT COALESCE(ec.name,e.category,'بلا تصنيف') AS category,
                           SUM(e.amount) AS amount, COUNT(*) AS count
                    FROM expenses e LEFT JOIN expense_categories ec ON ec.id=e.category_id
                    WHERE {e_clause}
                    GROUP BY COALESCE(ec.name,e.category,'بلا تصنيف')
                    ORDER BY amount DESC,category""", e_params
            ).fetchall()]
            # Historical display totals (each document at the rate it happened).
            sales_disp = float(conn.execute(
                f"SELECT COALESCE(SUM(i.total*{_inv}),0) FROM invoices i WHERE i.type='sale' AND {clause}", params
            ).fetchone()[0])
            purchases_disp = float(conn.execute(
                f"SELECT COALESCE(SUM(i.total*{_inv}),0) FROM invoices i WHERE i.type='purchase' "
                f"AND COALESCE(i.notes,'') NOT LIKE ? AND {clause}",
                [f"%{OPENING_BALANCE_MARKER}%", *params],
            ).fetchone()[0])
            opening_inventory_disp = float(conn.execute(
                f"SELECT COALESCE(SUM(i.total*{_inv}),0) FROM invoices i WHERE i.type='purchase' "
                f"AND i.notes LIKE ? AND {opening_clause}",
                [f"%{OPENING_BALANCE_MARKER}%", *opening_params],
            ).fetchone()[0])
            cogs_disp = float(conn.execute(
                f"SELECT COALESCE(SUM(il.cost_amount*{_inv}),0) FROM invoice_lines il JOIN invoices i ON i.id=il.invoice_id "
                f"WHERE i.type='sale' AND {clause}", params
            ).fetchone()[0])
            _ef = "1.0" if _code == currency.DISPLAY_CURRENCY_USD else f"COALESCE(e.expense_exchange_rate, {_cur})"
            expenses_disp = float(conn.execute(
                f"SELECT COALESCE(SUM(e.amount*{_ef}),0) FROM expenses e WHERE {e_clause}", e_params
            ).fetchone()[0])

            gross_profit = sales - cogs
            net_profit = gross_profit - expenses
            return {
                "date_from": date_from,
                "date_to": date_to,
                "sales": sales,
                "purchases": purchases,
                "opening_inventory": opening_inventory,
                "cogs": cogs,
                "gross_profit": gross_profit,
                "gross_margin_percent": (gross_profit / sales * 100.0) if sales > EPSILON else 0.0,
                "expenses": expenses,
                "net_profit": net_profit,
                "net_margin_percent": (net_profit / sales * 100.0) if sales > EPSILON else 0.0,
                "markup_percent": (gross_profit / cogs * 100.0) if cogs > EPSILON else 0.0,
                "expense_breakdown": expense_rows,
                "sales_display": sales_disp,
                "purchases_display": purchases_disp,
                "opening_inventory_display": opening_inventory_disp,
                "cogs_display": cogs_disp,
                "expenses_display": expenses_disp,
                "gross_profit_display": sales_disp - cogs_disp,
                "net_profit_display": sales_disp - cogs_disp - expenses_disp,
            }

    #: Ledger account -> (section, normal-balance side) for the balance sheet.
    #: Anything unlisted is ignored (the trial balance still exposes it).
    _BS_CLASSES: dict[str, tuple[str, str]] = {
        "CASH": ("asset", "debit"),
        "AR": ("asset", "debit"),
        "INVENTORY": ("asset", "debit"),
        "AP": ("liability", "credit"),
        "OPENING_EQUITY": ("equity", "credit"),
        "SALES": ("income", "credit"),
        "CASH_OVERAGE": ("income", "credit"),
        "PURCHASES": ("expense", "debit"),
        "COGS": ("expense", "debit"),
        "EXPENSE": ("expense", "debit"),
        "CASH_SHORTAGE": ("expense", "debit"),
    }
    _BS_LABELS: dict[str, str] = {
        "CASH": "الصندوق والنقدية",
        "AR": "الذمم المدينة (العملاء)",
        "INVENTORY": "المخزون",
        "AP": "الذمم الدائنة (الموردون)",
        "OPENING_EQUITY": "رأس المال / حقوق الملكية الافتتاحية",
        "SALES": "المبيعات",
        "CASH_OVERAGE": "فائض جرد الصندوق",
        "PURCHASES": "المشتريات",
        "COGS": "تكلفة البضاعة المباعة",
        "EXPENSE": "المصروفات",
        "CASH_SHORTAGE": "عجز جرد الصندوق",
    }

    @blocking
    def balance_sheet(self, *, as_of: str | None = None) -> dict:
        """Statement of financial position, classified from the general ledger.

        Assets / Liabilities / Equity (opening equity + current-period result)
        with a balancing check. The period result is (income − expenses) from
        the ledger's temporary accounts, so the sheet always reconciles with
        the posted entries (Assets = Liabilities + Equity)."""
        as_of = (as_of or "").strip() or None
        clause = ""
        params: list[object] = []
        if as_of:
            clause = " WHERE entry_date<=?"
            params.append(as_of)
        with self.db.connect() as conn:
            _settings = {str(r["key"]): str(r["value"]) for r in conn.execute("SELECT key,value FROM settings").fetchall()}
            _code = currency.get_display_currency(_settings)
            _cur = currency.get_exchange_rate(_settings)
            _factor = "1.0" if _code == currency.DISPLAY_CURRENCY_USD else f"COALESCE(display_rate, {_cur})"
            sums = {
                str(r["account_code"]): (float(r["d"] or 0), float(r["c"] or 0))
                for r in conn.execute(
                    "SELECT account_code, COALESCE(SUM(debit),0) AS d, COALESCE(SUM(credit),0) AS c"
                    " FROM ledger_entries" + clause + " GROUP BY account_code",
                    params,
                ).fetchall()
            }
            sums_disp = {
                str(r["account_code"]): (float(r["d"] or 0), float(r["c"] or 0))
                for r in conn.execute(
                    f"SELECT account_code, COALESCE(SUM(debit*{_factor}),0) AS d, COALESCE(SUM(credit*{_factor}),0) AS c"
                    " FROM ledger_entries" + clause + " GROUP BY account_code",
                    params,
                ).fetchall()
            }

        def amount(code: str) -> float:
            debit, credit = sums.get(code, (0.0, 0.0))
            nature = self._BS_CLASSES[code][1]
            return (debit - credit) if nature == "debit" else (credit - debit)

        def amount_disp(code: str) -> float:
            debit, credit = sums_disp.get(code, (0.0, 0.0))
            nature = self._BS_CLASSES[code][1]
            return (debit - credit) if nature == "debit" else (credit - debit)

        def rows(section: str) -> list[dict]:
            return [
                {"code": code, "label": self._BS_LABELS.get(code, code), "amount": amount(code)}
                for code, (sec, _nature) in self._BS_CLASSES.items()
                if sec == section
            ]

        assets = rows("asset")
        liabilities = rows("liability")
        income = rows("income")
        expenses = rows("expense")
        assets_total = sum(r["amount"] for r in assets)
        liabilities_total = sum(r["amount"] for r in liabilities)
        income_total = sum(r["amount"] for r in income)
        expenses_total = sum(r["amount"] for r in expenses)
        period_result = income_total - expenses_total
        equity = rows("equity")
        equity.append({"code": "_RESULT", "label": "نتيجة الفترة", "amount": period_result})
        equity_total = sum(r["amount"] for r in equity)
        total_liabilities_equity = liabilities_total + equity_total
        return {
            "as_of": as_of or date.today().isoformat(),
            "assets": assets,
            "assets_total": assets_total,
            "liabilities": liabilities,
            "liabilities_total": liabilities_total,
            "equity": equity,
            "equity_total": equity_total,
            "income_total": income_total,
            "expenses_total": expenses_total,
            "period_result": period_result,
            "total_liabilities_equity": total_liabilities_equity,
            "balanced": abs(assets_total - total_liabilities_equity) <= EPSILON,
            "assets_total_display": sum(amount_disp(r["code"]) for r in assets),
            "liabilities_total_display": sum(amount_disp(r["code"]) for r in liabilities),
            "equity_total_display": sum(amount_disp(r["code"]) for r in equity if r["code"] != "_RESULT")
            + (sum(amount_disp(r["code"]) for r in income) - sum(amount_disp(r["code"]) for r in expenses)),
            "period_result_display": sum(amount_disp(r["code"]) for r in income) - sum(amount_disp(r["code"]) for r in expenses),
        }

    @blocking
    def profit_trend(self, *, date_from: str | None = None, date_to: str | None = None) -> list[dict]:
        """Monthly sales, COGS, expenses and profit, excluding opening stock."""
        date_from, date_to = self._normalize_dates(date_from, date_to)
        invoice_clause, invoice_params = self._date_clause("i.invoice_date", date_from, date_to)
        expense_clause, expense_params = self._date_clause("e.expense_date", date_from, date_to)
        with self.db.connect() as conn:
            # COGS per invoice comes from one grouped join instead of a
            # correlated subquery per invoice (which re-scanned invoice_lines
            # for every one of hundreds of thousands of sales).
            sales_rows = conn.execute(
                f"""SELECT substr(i.invoice_date,1,7) AS month,
                           SUM(CASE WHEN i.type='sale' THEN i.total ELSE 0 END) AS sales,
                           SUM(CASE WHEN i.type='sale' THEN COALESCE(il_cost.cogs,0) ELSE 0 END) AS cogs
                    FROM invoices i
                    LEFT JOIN (
                        SELECT invoice_id, SUM(cost_amount) AS cogs
                        FROM invoice_lines GROUP BY invoice_id
                    ) il_cost ON il_cost.invoice_id = i.id
                    WHERE {invoice_clause}
                    GROUP BY substr(i.invoice_date,1,7)""",
                invoice_params,
            ).fetchall()
            expense_rows = conn.execute(
                f"""SELECT substr(e.expense_date,1,7) AS month, SUM(e.amount) AS expenses
                    FROM expenses e WHERE {expense_clause}
                    GROUP BY substr(e.expense_date,1,7)""",
                expense_params,
            ).fetchall()
        totals: dict[str, dict[str, float]] = {}
        for row in sales_rows:
            totals[str(row["month"])] = {
                "sales": float(row["sales"] or 0),
                "cogs": float(row["cogs"] or 0),
                "expenses": 0.0,
            }
        for row in expense_rows:
            totals.setdefault(str(row["month"]), {"sales": 0.0, "cogs": 0.0, "expenses": 0.0})
            totals[str(row["month"])]["expenses"] = float(row["expenses"] or 0)
        result = []
        for month, values in sorted(totals.items()):
            gross = values["sales"] - values["cogs"]
            result.append({
                "month": month,
                **values,
                "gross_profit": gross,
                "net_profit": gross - values["expenses"],
            })
        return result

    @blocking
    def period_comparison(self, *, date_from: str, date_to: str) -> dict:
        """Compare a bounded period with the immediately preceding equal-length period."""
        start, end = self._normalize_dates(date_from, date_to)
        if start is None or end is None:
            raise ValueError("للمقارنة حدد تاريخ بداية ونهاية")
        start_date, end_date = date.fromisoformat(start), date.fromisoformat(end)
        days = (end_date - start_date).days + 1
        previous_end = start_date - timedelta(days=1)
        previous_start = previous_end - timedelta(days=days - 1)
        current = self.income_statement(date_from=start, date_to=end)
        previous = self.income_statement(
            date_from=previous_start.isoformat(), date_to=previous_end.isoformat()
        )
        metrics = ("sales", "gross_profit", "gross_margin_percent", "expenses", "net_profit", "net_margin_percent")
        changes = {}
        for key in metrics:
            before, now = float(previous[key]), float(current[key])
            changes[key] = {
                "previous": before,
                "current": now,
                "difference": now - before,
                "change_percent": ((now - before) / abs(before) * 100.0) if abs(before) > EPSILON else None,
            }
        return {
            "date_from": start,
            "date_to": end,
            "previous_from": previous_start.isoformat(),
            "previous_to": previous_end.isoformat(),
            "metrics": changes,
        }

    @blocking
    def invoice_profitability(
        self, *, date_from: str | None = None, date_to: str | None = None, limit: int | None = None
    ) -> list[dict]:
        date_from, date_to = self._normalize_dates(date_from, date_to)
        clause, params = self._date_clause("i.invoice_date", date_from, date_to)
        with self.db.connect() as conn:
            rows = conn.execute(
                f"""SELECT i.id,i.invoice_date,i.reference,i.total,i.paid_amount,
                           COALESCE(c.name,'نقدي') AS customer_name,
                           COALESCE(SUM(il.cost_amount),0) AS cogs
                    FROM invoices i
                    LEFT JOIN customers c ON c.id=i.customer_id
                    LEFT JOIN invoice_lines il ON il.invoice_id=i.id
                    WHERE i.type='sale' AND {clause}
                    GROUP BY i.id
                    ORDER BY i.invoice_date DESC,i.id DESC"""
                + (" LIMIT ?" if limit is not None and int(limit) > 0 else ""),
                (*params, int(limit)) if limit is not None and int(limit) > 0 else params,
            ).fetchall()
            result: list[dict] = []
            for raw in rows:
                row = dict(raw)
                total = float(row["total"] or 0)
                cogs = float(row["cogs"] or 0)
                profit = total - cogs
                row["gross_profit"] = profit
                row["margin_percent"] = (profit / total * 100.0) if total > EPSILON else 0.0
                row["markup_percent"] = (profit / cogs * 100.0) if cogs > EPSILON else 0.0
                row["remaining_amount"] = max(0.0, total - float(row["paid_amount"] or 0))
                result.append(row)
            return result

    @blocking
    def item_profitability(self, *, date_from: str | None = None, date_to: str | None = None) -> list[dict]:
        date_from, date_to = self._normalize_dates(date_from, date_to)
        clause, params = self._date_clause("i.invoice_date", date_from, date_to)
        with self.db.connect() as conn:
            rows = conn.execute(
                f"""SELECT COALESCE(it.id,0) AS item_id,
                           COALESCE(it.name,il.description) AS item_name,
                           COALESCE(it.item_type,'خدمة') AS item_type,
                           COALESCE(u.name,'') AS base_unit_name,
                           SUM(il.quantity_in_base) AS quantity_in_base,
                           SUM(il.total) AS revenue,
                           SUM(il.cost_amount) AS cogs,
                           COUNT(DISTINCT i.id) AS invoice_count
                    FROM invoice_lines il
                    JOIN invoices i ON i.id=il.invoice_id
                    LEFT JOIN items it ON it.id=il.item_id
                    LEFT JOIN units u ON u.id=it.base_unit_id
                    WHERE i.type='sale' AND {clause}
                    GROUP BY COALESCE(it.id,0),COALESCE(it.name,il.description),COALESCE(it.item_type,'خدمة'),COALESCE(u.name,'')
                    ORDER BY revenue DESC,item_name""",
                params,
            ).fetchall()
            result: list[dict] = []
            for raw in rows:
                row = dict(raw)
                revenue = float(row["revenue"] or 0)
                cogs = float(row["cogs"] or 0)
                profit = revenue - cogs
                row["gross_profit"] = profit
                row["margin_percent"] = (profit / revenue * 100.0) if revenue > EPSILON else 0.0
                row["markup_percent"] = (profit / cogs * 100.0) if cogs > EPSILON else 0.0
                result.append(row)
            return result

    @blocking
    def top_selling_items(
        self,
        *,
        date_from: str | None = None,
        date_to: str | None = None,
        limit: int = 10,
        order_by: str = "revenue",
    ) -> list[dict]:
        rows = self.item_profitability(date_from=date_from, date_to=date_to)
        key = "quantity_in_base" if order_by == "quantity" else "revenue"
        rows.sort(key=lambda row: float(row.get(key) or 0), reverse=True)
        return rows[: max(1, int(limit))]

    @blocking
    def inventory_report(
        self,
        *,
        date_from: str | None = None,
        date_to: str | None = None,
        limit: int | None = None,
        offset: int = 0,
    ) -> list[dict]:
        """Inventory movement and valuation by item for a period.

        Opening inventory is a timeless baseline. Historical value is
        deterministic because inventory_movements.value_delta stores purchase
        value and sale COGS. Aggregated in two grouped queries (not one query
        per item) so it stays fast with thousands of materials.
        """
        date_from, date_to = self._normalize_dates(date_from, date_to)
        with self.db.connect() as conn:
            page_sql = (
                """SELECT i.id,i.name,i.opening_quantity,i.opening_unit_cost,i.quantity,i.average_cost,
                          COALESCE(u.name,'') AS unit_name
                   FROM items i LEFT JOIN units u ON u.id=i.base_unit_id
                   WHERE i.item_type='مخزون' ORDER BY i.name"""
            )
            page_params: list[object] = []
            if limit is not None and int(limit) > 0:
                page_sql += " LIMIT ? OFFSET ?"
                page_params.extend([int(limit), max(0, int(offset))])
            items = conn.execute(page_sql, page_params).fetchall()
            page_ids = [int(r["id"]) for r in items]
            item_filter = ""
            item_filter_params: list[object] = []
            if limit is not None and int(limit) > 0 and page_ids:
                placeholders = ",".join("?" for _ in page_ids)
                item_filter = f" AND item_id IN ({placeholders})"
                item_filter_params = list(page_ids)

            before_map: dict[int, tuple[float, float]] = {}
            if date_from:
                for r in conn.execute(
                    "SELECT item_id, COALESCE(SUM(quantity_delta),0) AS q, "
                    "COALESCE(SUM(value_delta),0) AS v FROM inventory_movements "
                    "WHERE invoice_id IS NOT NULL AND movement_date<?" + item_filter +
                    " GROUP BY item_id",
                    [date_from, *item_filter_params],
                ).fetchall():
                    before_map[int(r["item_id"])] = (float(r["q"] or 0), float(r["v"] or 0))

            period_map: dict[int, dict] = {}
            where = ["invoice_id IS NOT NULL"]
            params: list[object] = list(item_filter_params)
            if item_filter:
                where.append(item_filter.strip()[len("AND "):])
            if date_from:
                where.append("movement_date>=?")
                params.append(date_from)
            if date_to:
                where.append("movement_date<=?")
                params.append(date_to)
            for r in conn.execute(
                f"""SELECT item_id,
                           COALESCE(SUM(CASE WHEN quantity_delta>0 THEN quantity_delta ELSE 0 END),0) AS in_qty,
                           COALESCE(SUM(CASE WHEN quantity_delta<0 THEN -quantity_delta ELSE 0 END),0) AS out_qty,
                           COALESCE(SUM(CASE WHEN value_delta>0 THEN value_delta ELSE 0 END),0) AS in_value,
                           COALESCE(SUM(CASE WHEN value_delta<0 THEN -value_delta ELSE 0 END),0) AS out_value,
                           COALESCE(SUM(quantity_delta),0) AS net_qty,
                           COALESCE(SUM(value_delta),0) AS net_value
                    FROM inventory_movements WHERE {' AND '.join(where)}
                    GROUP BY item_id""",
                params,
            ).fetchall():
                period_map[int(r["item_id"])] = dict(r)

            result: list[dict] = []
            for raw in items:
                item = dict(raw)
                iid = int(item["id"])
                opening_qty = float(item["opening_quantity"] or 0)
                opening_value = opening_qty * float(item["opening_unit_cost"] or 0)
                if date_from and iid in before_map:
                    opening_qty += before_map[iid][0]
                    opening_value += before_map[iid][1]
                stats = period_map.get(iid, {})
                closing_qty = opening_qty + float(stats.get("net_qty") or 0)
                closing_value = opening_value + float(stats.get("net_value") or 0)
                if abs(closing_qty) <= EPSILON:
                    closing_qty = 0.0
                    closing_value = 0.0
                result.append({
                    **item,
                    "opening_quantity_period": opening_qty,
                    "opening_value": opening_value,
                    "purchases_quantity": float(stats.get("in_qty") or 0),
                    "sales_quantity": float(stats.get("out_qty") or 0),
                    "purchases_value": float(stats.get("in_value") or 0),
                    "cogs_value": float(stats.get("out_value") or 0),
                    "closing_quantity": closing_qty,
                    "closing_value": closing_value,
                    "closing_unit_cost": (closing_value / closing_qty) if closing_qty > EPSILON else 0.0,
                })
            return result

    @blocking
    def inventory_valuation(self, *, as_of: str | None = None) -> dict:
        """Aggregate inventory quantity/value at ``as_of`` in one SQL pass.

        The report grid only needs a page of per-item rows; valuation totals
        must still cover every item, so they are computed here without
        building a Python row per material.
        """
        _, as_of = self._normalize_dates(None, as_of)
        where = ["invoice_id IS NOT NULL"]
        params: list[object] = []
        if as_of:
            where.append("movement_date<=?")
            params.append(as_of)
        with self.db.connect() as conn:
            rows = conn.execute(
                f"""SELECT i.opening_quantity, i.opening_unit_cost,
                           COALESCE(m.net_qty,0) AS net_qty,
                           COALESCE(m.net_value,0) AS net_value
                    FROM items i
                    LEFT JOIN (
                        SELECT item_id, SUM(quantity_delta) AS net_qty,
                               SUM(value_delta) AS net_value
                        FROM inventory_movements WHERE {' AND '.join(where)}
                        GROUP BY item_id
                    ) m ON m.item_id = i.id
                    WHERE i.item_type='مخزون'""",
                params,
            ).fetchall()
        total_quantity = 0.0
        total_value = 0.0
        count = 0
        for r in rows:
            opening_qty = float(r["opening_quantity"] or 0)
            opening_value = opening_qty * float(r["opening_unit_cost"] or 0)
            closing_qty = opening_qty + float(r["net_qty"] or 0)
            closing_value = opening_value + float(r["net_value"] or 0)
            if abs(closing_qty) <= EPSILON:
                closing_qty = 0.0
                closing_value = 0.0
            total_quantity += closing_qty
            total_value += closing_value
            count += 1
        return {
            "as_of": as_of,
            "rows": [],
            "total_quantity": total_quantity,
            "total_value": total_value,
            "item_count": count,
        }

    @blocking
    def party_balances(self, party_type: str, *, as_of: str | None = None) -> dict:
        _, as_of = self._normalize_dates(None, as_of)
        if party_type == "customer":
            table, account, sign, invoice_type, column = "customers", "AR", 1, "sale", "customer_id"
        elif party_type == "supplier":
            table, account, sign, invoice_type, column = "suppliers", "AP", -1, "purchase", "supplier_id"
        else:
            raise ValueError("نوع الحساب غير صحيح")
        with self.db.connect() as conn:
            parties = conn.execute(f"SELECT id,name,phone,address FROM {table} ORDER BY name").fetchall()
            # One grouped ledger query + one grouped invoice-count query instead
            # of two lookups per party (which turned into a full scan of the
            # ledger for every customer/supplier).
            # Current balances are already maintained on the party row, so a
            # live report reads them directly. Only a historical (as-of) report
            # has to re-aggregate the ledger.
            today = date.today().isoformat()
            fast_balance = as_of is None or as_of >= today
            if fast_balance:
                ledger_map = {
                    int(r["id"]): float(r["balance"] or 0)
                    for r in conn.execute(f"SELECT id, balance FROM {table}").fetchall()
                }
            else:
                ledger_where = "party_type=? AND account_code=? AND entry_date<=?"
                ledger_map = {
                    int(r["party_id"]): float(r["bal"] or 0)
                    for r in conn.execute(
                        f"SELECT party_id, COALESCE(SUM(debit-credit),0) AS bal "
                        f"FROM ledger_entries WHERE {ledger_where} GROUP BY party_id",
                        (party_type, account, as_of),
                    ).fetchall()
                }
            inv_where = f"type=? AND {column} IS NOT NULL"
            inv_params: list[object] = [invoice_type]
            if as_of:
                inv_where += " AND invoice_date<=?"
                inv_params.append(as_of)
            invoice_map = {
                int(r["pid"]): int(r["cnt"])
                for r in conn.execute(
                    f"SELECT {column} AS pid, COUNT(*) AS cnt FROM invoices "
                    f"WHERE {inv_where} GROUP BY {column}",
                    inv_params,
                ).fetchall()
            }
            result: list[dict] = []
            positive = 0.0
            credits = 0.0
            for p in parties:
                raw_balance = ledger_map.get(int(p["id"]), 0.0)
                # Stored balances are already natural; the ledger sum needs the
                # supplier sign flip.
                balance = raw_balance if (fast_balance or sign == 1) else -raw_balance
                if balance > EPSILON:
                    positive += balance
                elif balance < -EPSILON:
                    credits += -balance
                result.append({**dict(p), "balance": balance, "invoice_count": invoice_map.get(int(p["id"]), 0)})
            result.sort(key=lambda r: abs(float(r["balance"])), reverse=True)
            return {
                "party_type": party_type,
                "as_of": as_of,
                "rows": result,
                "positive_total": positive,
                "credit_total": credits,
                "net_total": positive - credits,
            }

    @blocking
    def outstanding_invoices(self, party_type: str, *, as_of: str | None = None, limit: int | None = None) -> list[dict]:
        _, as_of = self._normalize_dates(None, as_of)
        if party_type == "customer":
            invoice_type, column, party_table = "sale", "customer_id", "customers"
        elif party_type == "supplier":
            invoice_type, column, party_table = "purchase", "supplier_id", "suppliers"
        else:
            raise ValueError("نوع الحساب غير صحيح")
        with self.db.connect() as conn:
            # Paid-per-invoice comes from one grouped allocation join (a
            # correlated subquery per invoice re-scanned allocations for every
            # one of hundreds of thousands of invoices), and the
            # still-outstanding filter is pushed into SQL so only real rows
            # travel back.
            # Correlated per-invoice (index-backed) so an ORDER BY + LIMIT can
            # stop early instead of materializing a grouped allocation table
            # for every invoice in the database.
            sql = f"""SELECT i.id,i.invoice_date,i.reference,i.total,i.print_options,
                              i.invoice_exchange_rate,
                              i.{column} AS party_id,p.name AS party_name,
                              COALESCE((SELECT SUM(pa.amount)
                                        FROM payment_allocations pa
                                        JOIN payments pay ON pay.id=pa.payment_id
                                        WHERE pa.invoice_id=i.id {{pay_date_filter}}),0) AS paid_as_of
                       FROM invoices i
                       JOIN {party_table} p ON p.id=i.{column}
                       WHERE i.type=? {{invoice_date_filter}}
                       ORDER BY i.invoice_date,i.id"""
            pay_filter = ""
            invoice_filter = ""
            params: list[object] = []
            if as_of:
                pay_filter = "AND pay.payment_date<=?"
                invoice_filter = "AND i.invoice_date<=?"
                params = [as_of, invoice_type, as_of]
            else:
                params = [invoice_type]
            wanted = int(limit) if limit is not None and int(limit) > 0 else None
            fetch_cap = min(20000, wanted * 6) if wanted else None
            if fetch_cap:
                sql += " LIMIT ?"
                params.append(fetch_cap)
            rows = conn.execute(
                sql.format(pay_date_filter=pay_filter, invoice_date_filter=invoice_filter), params
            ).fetchall()
            result = []
            aged_as_of = date.fromisoformat(as_of or date.today().isoformat())
            for raw in rows:
                row = dict(raw)
                remaining = float(row["total"] or 0) - float(row["paid_as_of"] or 0)
                if remaining <= EPSILON:
                    continue
                row["remaining_amount"] = remaining
                row["age_days"] = max(
                    0,
                    (aged_as_of - date.fromisoformat(str(row["invoice_date"])[:10])).days,
                )
                row["age_bucket"] = (
                    "0-30" if row["age_days"] <= 30 else
                    "31-60" if row["age_days"] <= 60 else
                    "61-90" if row["age_days"] <= 90 else "90+"
                )
                result.append(row)
                if wanted and len(result) >= wanted:
                    break
            return result

    @blocking
    def aging_summary(self, party_type: str, *, as_of: str | None = None, rows: list[dict] | None = None) -> dict:
        """Outstanding invoice aging by invoice age (not contractual due date)."""
        if rows is None:
            rows = self.outstanding_invoices(party_type, as_of=as_of)
        buckets = {"0-30": 0.0, "31-60": 0.0, "61-90": 0.0, "90+": 0.0}
        dbuckets = {"0-30": 0.0, "31-60": 0.0, "61-90": 0.0, "90+": 0.0}
        with self.db.connect() as conn:
            _settings = {str(r["key"]): str(r["value"]) for r in conn.execute("SELECT key,value FROM settings").fetchall()}
        _code = currency.get_display_currency(_settings)
        _cur = currency.get_exchange_rate(_settings)
        # Aging buckets sum open-invoice *remaining* amounts -- a live USD debt
        # shown at today's rate, so the buckets revalue with the rate and match
        # the live "remaining" column in the aging grid.
        _factor = 1.0 if _code == currency.DISPLAY_CURRENCY_USD else _cur
        parties: dict[int, dict] = {}
        for row in rows:
            bucket = str(row["age_bucket"])
            amount = float(row["remaining_amount"])
            buckets[bucket] += amount
            dbuckets[bucket] += amount * _factor
            party_id = int(row["party_id"])
            party = parties.setdefault(party_id, {
                "party_id": party_id,
                "party_name": row["party_name"],
                "balance": 0.0,
                "oldest_days": 0,
            })
            party["balance"] += amount
            party["oldest_days"] = max(party["oldest_days"], int(row["age_days"]))
        return {
            "party_type": party_type,
            "as_of": as_of or date.today().isoformat(),
            "basis": "invoice_date",
            "buckets": buckets,
            "total": sum(buckets.values()),
            "buckets_display": dbuckets,
            "total_display": sum(dbuckets.values()),
            "parties": sorted(parties.values(), key=lambda row: row["balance"], reverse=True),
            "invoices": rows,
        }

    @blocking
    def cash_outlook(self, *, as_of: str | None = None, lookback_days: int = 30) -> dict:
        """Scenario projection from recent average daily cash movement, not scheduled dues."""
        end = date.fromisoformat(as_of) if as_of else date.today()
        lookback_days = max(7, min(int(lookback_days), 365))
        start = end - timedelta(days=lookback_days - 1)
        with self.db.connect() as conn:
            rows = conn.execute(
                """SELECT COALESCE(SUM(debit),0) AS receipts, COALESCE(SUM(credit),0) AS payments
                   FROM ledger_entries WHERE account_code='CASH' AND entry_date>=? AND entry_date<=?""",
                (start.isoformat(), end.isoformat()),
            ).fetchone()
            balance = float(conn.execute(
                "SELECT COALESCE(SUM(debit-credit),0) FROM ledger_entries "
                "WHERE account_code='CASH' AND entry_date<=?",
                (end.isoformat(),),
            ).fetchone()[0])
        receipts = float(rows["receipts"] or 0)
        payments = float(rows["payments"] or 0)
        daily_net = (receipts - payments) / lookback_days
        return {
            "as_of": end.isoformat(),
            "lookback_days": lookback_days,
            "current_balance": balance,
            "average_daily_receipts": receipts / lookback_days,
            "average_daily_payments": payments / lookback_days,
            "average_daily_net": daily_net,
            "scenario_only": True,
            "projections": [
                {"days": days, "balance": balance + daily_net * days}
                for days in (7, 30, 90)
            ],
        }

    @blocking
    def collection_priorities(self, *, as_of: str | None = None) -> dict:
        """Rank unpaid customer invoices by actual configured due date.

        Legacy invoices without a due-date snapshot use the current default
        due-days setting. If no due-date policy is configured, age is shown
        but the invoice is not represented as contractually overdue.
        """
        end = date.fromisoformat(as_of) if as_of else date.today()
        rows = self.outstanding_invoices("customer", as_of=end.isoformat())
        with self.db.connect() as conn:
            setting = conn.execute(
                "SELECT value FROM settings WHERE key='invoice_default_due_days'"
            ).fetchone()
            try:
                default_days = max(0, int(setting["value"])) if setting else 0
            except (TypeError, ValueError):
                default_days = 0
            _settings = {str(r["key"]): str(r["value"]) for r in conn.execute("SELECT key,value FROM settings").fetchall()}
        _code = currency.get_display_currency(_settings)
        _cur = currency.get_exchange_rate(_settings)

        def _rate(_row) -> float:
            # Outstanding/commitment totals are live USD debts (receivables /
            # payables still owed), so they are shown at today's rate and
            # revalue with the rate.
            return 1.0 if _code == currency.DISPLAY_CURRENCY_USD else _cur

        for row in rows:
            try:
                snapshot = json.loads(row.get("print_options") or "{}")
                due_days = max(0, int(snapshot.get("due_days", default_days)))
            except (TypeError, ValueError, json.JSONDecodeError):
                due_days = default_days
            due = invoice_settings.due_date_from_days(row.get("invoice_date"), due_days)
            row["due_date"] = due.isoformat() if due else None
            row["days_overdue"] = max(0, (end - due).days) if due else 0
            row["days_until_due"] = (due - end).days if due else None
            row["due_status"] = (
                "overdue" if due and due < end else
                "due_today" if due and due == end else
                "upcoming" if due else "no_due_date"
            )
        priorities = sorted(
            rows,
            key=lambda row: (
                {"overdue": 0, "due_today": 1, "upcoming": 2, "no_due_date": 3}[row["due_status"]],
                row["due_date"] or "9999-12-31",
                -float(row["remaining_amount"]),
            ),
        )
        return {
            "as_of": end.isoformat(),
            "basis": "configured_due_date",
            "default_due_days": default_days,
            "total_outstanding": sum(float(row["remaining_amount"]) for row in rows),
            "overdue_total": sum(
                float(row["remaining_amount"]) for row in rows if row["due_status"] == "overdue"
            ),
            "total_outstanding_display": sum(float(row["remaining_amount"]) * _rate(row) for row in rows),
            "overdue_total_display": sum(
                float(row["remaining_amount"]) * _rate(row) for row in rows if row["due_status"] == "overdue"
            ),
            "invoices": priorities,
        }

    @blocking
    def expense_anomalies(self, *, as_of: str | None = None, months: int = 3) -> dict:
        """Compare month-to-date spend with a day-normalized recent baseline."""
        end = date.fromisoformat(as_of) if as_of else date.today()
        months = max(2, min(int(months), 12))
        month_start = end.replace(day=1)
        baseline_month_index = month_start.year * 12 + month_start.month - 1 - months
        baseline_year, baseline_month_zero = divmod(baseline_month_index, 12)
        baseline_start = date(baseline_year, baseline_month_zero + 1, 1)
        with self.db.connect() as conn:
            current_rows = conn.execute(
                """SELECT COALESCE(ec.name,e.category,'بلا تصنيف') AS category,
                          SUM(e.amount) AS amount
                   FROM expenses e LEFT JOIN expense_categories ec ON ec.id=e.category_id
                   WHERE e.expense_date>=? AND e.expense_date<=?
                   GROUP BY COALESCE(ec.name,e.category,'بلا تصنيف')""",
                (month_start.isoformat(), end.isoformat()),
            ).fetchall()
            history = conn.execute(
                """SELECT substr(e.expense_date,1,7) AS month,
                          COALESCE(ec.name,e.category,'بلا تصنيف') AS category,
                          SUM(e.amount) AS amount
                   FROM expenses e LEFT JOIN expense_categories ec ON ec.id=e.category_id
                   WHERE e.expense_date>=? AND e.expense_date<?
                   GROUP BY substr(e.expense_date,1,7),COALESCE(ec.name,e.category,'بلا تصنيف')""",
                (baseline_start.isoformat(), month_start.isoformat()),
            ).fetchall()

        current = {str(row["category"]): float(row["amount"] or 0) for row in current_rows}
        history_by_category: dict[str, list[float]] = {}
        for row in history:
            category, _month = str(row["category"]), str(row["month"])
            history_by_category.setdefault(category, []).append(float(row["amount"] or 0))

        elapsed_days = end.day
        baseline_months = months
        anomalies = []
        for category in set(current) | set(history_by_category):
            current_amount = current.get(category, 0.0)
            monthly_history = history_by_category.get(category, [])
            if not monthly_history:
                continue
            avg_full_month = sum(monthly_history) / baseline_months if monthly_history else 0.0
            expected_to_date = avg_full_month * elapsed_days / 30.0
            difference = current_amount - expected_to_date
            ratio = current_amount / expected_to_date if expected_to_date > 1e-9 else (float("inf") if current_amount > 0 else 0.0)
            if difference >= max(10.0, expected_to_date * 0.5) and ratio >= 1.5:
                anomalies.append({
                    "category": category,
                    "current_month_to_date": current_amount,
                    "expected_to_date": expected_to_date,
                    "difference": difference,
                    "increase_percent": (ratio - 1) * 100 if ratio != float("inf") else None,
                    "baseline_months": baseline_months,
                })
        anomalies.sort(key=lambda row: row["difference"], reverse=True)
        return {
            "as_of": end.isoformat(),
            "elapsed_days": elapsed_days,
            "baseline_months": baseline_months,
            "anomalies": anomalies,
        }

    @blocking
    def cash_commitments(self, *, as_of: str | None = None) -> dict:
        """Summarize dated open invoices; this is not a full cash-flow forecast."""
        end = date.fromisoformat(as_of) if as_of else date.today()
        with self.db.connect() as conn:
            default_row = conn.execute(
                "SELECT value FROM settings WHERE key='invoice_default_due_days'"
            ).fetchone()
            try:
                default_days = max(0, int(default_row["value"])) if default_row else 0
            except (TypeError, ValueError):
                default_days = 0
            invoice_rows = conn.execute(
                """SELECT i.id,i.type,i.invoice_date,i.total,i.paid_amount,i.print_options,
                          i.invoice_exchange_rate,
                          COALESCE(c.name,s.name,'') AS party_name
                   FROM invoices i
                   LEFT JOIN customers c ON i.type='sale' AND c.id=i.customer_id
                   LEFT JOIN suppliers s ON i.type='purchase' AND s.id=i.supplier_id
                   WHERE i.invoice_date<=? AND i.total-i.paid_amount>1e-9
                     AND COALESCE(i.notes,'') NOT LIKE ?
                   ORDER BY i.invoice_date,i.id""",
                (end.isoformat(), f"%{OPENING_BALANCE_MARKER}%"),
            ).fetchall()
            cash = float(conn.execute(
                "SELECT COALESCE(SUM(debit-credit),0) FROM ledger_entries "
                "WHERE account_code='CASH' AND entry_date<=?",
                (end.isoformat(),),
            ).fetchone()[0] or 0)
            _settings = {str(r["key"]): str(r["value"]) for r in conn.execute("SELECT key,value FROM settings").fetchall()}
            _code = currency.get_display_currency(_settings)
            _cur = currency.get_exchange_rate(_settings)
            _led = "1.0" if _code == currency.DISPLAY_CURRENCY_USD else f"COALESCE(display_rate, {_cur})"
            cash_disp = float(conn.execute(
                f"SELECT COALESCE(SUM((debit-credit)*{_led}),0) FROM ledger_entries "
                "WHERE account_code='CASH' AND entry_date<=?",
                (end.isoformat(),),
            ).fetchone()[0] or 0)

        def _rate(_row) -> float:
            # Outstanding/commitment totals are live USD debts (receivables /
            # payables still owed), so they are shown at today's rate and
            # revalue with the rate.
            return 1.0 if _code == currency.DISPLAY_CURRENCY_USD else _cur

        buckets = {
            "overdue_receivables": 0.0, "overdue_payables": 0.0,
            "next_7_receivables": 0.0, "next_7_payables": 0.0,
            "next_30_receivables": 0.0, "next_30_payables": 0.0,
            "undated_receivables": 0.0, "undated_payables": 0.0,
        }
        dbuckets = dict(buckets)
        due_rows: list[dict] = []
        excluded_undated = 0
        for raw in invoice_rows:
            row = dict(raw)
            try:
                snapshot = json.loads(row.get("print_options") or "{}")
                due_days = max(0, int(snapshot.get("due_days", default_days)))
            except (TypeError, ValueError, json.JSONDecodeError):
                due_days = default_days
            due = invoice_settings.due_date_from_days(row["invoice_date"], due_days)
            remaining = max(0.0, float(row["total"] or 0) - float(row["paid_amount"] or 0))
            remaining_disp = remaining * _rate(row)
            if due is None:
                excluded_undated += 1
                _uside = "undated_receivables" if row["type"] == "sale" else "undated_payables"
                buckets[_uside] += remaining
                dbuckets[_uside] += remaining_disp
                continue
            delta = (due - end).days
            side = "receivables" if row["type"] == "sale" else "payables"
            if delta < 0:
                buckets[f"overdue_{side}"] += remaining
                dbuckets[f"overdue_{side}"] += remaining_disp
            elif delta <= 7:
                buckets[f"next_7_{side}"] += remaining
                dbuckets[f"next_7_{side}"] += remaining_disp
            elif delta <= 30:
                buckets[f"next_30_{side}"] += remaining
                dbuckets[f"next_30_{side}"] += remaining_disp
            due_rows.append({
                "invoice_id": int(row["id"]),
                "invoice_type": str(row["type"]),
                "party_name": str(row["party_name"]),
                "due_date": due.isoformat(),
                "days_until_due": delta,
                "remaining_amount": remaining,
            })
        due_rows.sort(key=lambda row: (row["due_date"], row["invoice_type"], row["invoice_id"]))
        return {
            "as_of": end.isoformat(),
            "book_cash": cash,
            "book_cash_display": cash_disp,
            "due_days_policy": default_days,
            "undated_invoice_count": excluded_undated,
            "buckets": buckets,
            "net_overdue": buckets["overdue_receivables"] - buckets["overdue_payables"],
            "net_next_7_days": buckets["next_7_receivables"] - buckets["next_7_payables"],
            "net_next_30_days": (
                buckets["next_7_receivables"] + buckets["next_30_receivables"]
                - buckets["next_7_payables"] - buckets["next_30_payables"]
            ),
            "net_next_7_days_display": dbuckets["next_7_receivables"] - dbuckets["next_7_payables"],
            "net_next_30_days_display": (
                dbuckets["next_7_receivables"] + dbuckets["next_30_receivables"]
                - dbuckets["next_7_payables"] - dbuckets["next_30_payables"]
            ),
            "scenario_only": True,
            "rows": due_rows,
        }

    @blocking
    def cash_movement(
        self,
        *,
        date_from: str | None = None,
        date_to: str | None = None,
        limit: int | None = None,
        offset: int = 0,
        cashbox_id: int | None = None,
    ) -> dict:
        date_from, date_to = self._normalize_dates(date_from, date_to)
        clause, params = self._date_clause("entry_date", date_from, date_to)
        box_clause = " AND cashbox_id=?" if cashbox_id is not None else ""
        box_params: list[object] = [int(cashbox_id)] if cashbox_id is not None else []
        with self.db.connect() as conn:
            opening = 0.0
            if date_from:
                opening = float(conn.execute(
                    f"SELECT COALESCE(SUM(debit-credit),0) FROM ledger_entries WHERE account_code='CASH'{box_clause} AND entry_date<?",
                    [*box_params, date_from],
                ).fetchone()[0])
            # Totals come from SQL aggregates, so the KPI row stays correct
            # even when only a page of movements is fetched for display.
            # Internal transfers move cash between boxes; counting both legs as
            # receipts/payments made the home movement inflate every time a
            # transfer was reversed. Exclude them from the receipt/payment KPI
            # (the closing balance below still includes their net effect).
            totals = conn.execute(
                f"""SELECT
                        COALESCE(SUM(CASE WHEN source_type<>'cash_transfer' THEN debit ELSE 0 END),0) AS receipts,
                        COALESCE(SUM(CASE WHEN source_type<>'cash_transfer' THEN credit ELSE 0 END),0) AS payments,
                        COALESCE(SUM(debit-credit),0) AS period_net,
                        COUNT(*) AS cnt
                    FROM ledger_entries WHERE account_code='CASH'{box_clause} AND {clause}""",
                [*box_params, *params],
            ).fetchone()
            receipts = float(totals["receipts"] or 0)
            payments = float(totals["payments"] or 0)
            period_net = float(totals["period_net"] or 0)
            count = int(totals["cnt"] or 0)

            page_sql = (
                f"""SELECT id,entry_date,debit,credit,source_type,source_id,description
                    FROM ledger_entries
                    WHERE account_code='CASH'{box_clause} AND {clause}
                    ORDER BY entry_date,id"""
            )
            page_params = [*box_params, *params]
            if limit is not None and int(limit) > 0:
                page_sql += " LIMIT ? OFFSET ?"
                page_params.extend([int(limit), max(0, int(offset))])
            rows = [dict(r) for r in conn.execute(page_sql, page_params).fetchall()]

            # Running balance starts from the opening balance plus every cash
            # entry before the first *displayed* row (so a paged view still
            # shows the right per-row balance).
            running = opening
            if rows and (limit is not None and int(limit) > 0 or offset):
                first = rows[0]
                running += float(conn.execute(
                    f"""SELECT COALESCE(SUM(debit-credit),0) FROM ledger_entries
                        WHERE account_code='CASH'{box_clause} AND {clause}
                          AND (entry_date < ? OR (entry_date = ? AND id < ?))""",
                    [*box_params, *params, first["entry_date"], first["entry_date"], int(first["id"])],
                ).fetchone()[0] or 0.0)
            for row in rows:
                running += float(row["debit"] or 0) - float(row["credit"] or 0)
                row["balance"] = running
            return {
                "date_from": date_from,
                "date_to": date_to,
                "opening_balance": opening,
                "receipts": receipts,
                "payments": payments,
                "net_movement": receipts - payments,
                "closing_balance": opening + period_net,
                "count": count,
                "rows": rows,
            }

    def cash_movement_display(
        self,
        *,
        date_from: str | None = None,
        date_to: str | None = None,
        cashbox_id: int | None = None,
    ) -> dict:
        """Receipts/payments/net in the CURRENT display currency, each cash
        movement converted at the rate it was recorded with (not today's).

        Changing the global exchange rate therefore does not revalue past cash
        movements. Movements without their own snapshot (transfers, day-close
        variances, legacy rows) fall back to the current rate.
        """
        from nano_offline.core import currency

        date_from, date_to = self._normalize_dates(date_from, date_to)
        clause, params = self._date_clause("le.entry_date", date_from, date_to)
        box_clause = " AND le.cashbox_id=?" if cashbox_id is not None else ""
        box_params: list[object] = [int(cashbox_id)] if cashbox_id is not None else []
        with self.db.connect() as conn:
            settings = {
                str(r["key"]): str(r["value"])
                for r in conn.execute("SELECT key,value FROM settings").fetchall()
            }
            code = currency.get_display_currency(settings)
            current_rate = currency.get_exchange_rate(settings)
            rows = conn.execute(
                f"""SELECT le.source_type, le.debit, le.credit,
                           p.payment_exchange_rate AS pay_rate,
                           cb.opening_exchange_rate AS open_rate
                    FROM ledger_entries le
                    LEFT JOIN payments p ON le.source_type='payment' AND p.id=le.source_id
                    LEFT JOIN cashboxes cb ON le.source_type='cashbox_open' AND cb.id=le.source_id
                    WHERE le.account_code='CASH'{box_clause} AND {clause}""",
                [*box_params, *params],
            ).fetchall()
        receipts = payments = net = 0.0
        for r in rows:
            usd_debit = float(r["debit"] or 0)
            usd_credit = float(r["credit"] or 0)
            rate = r["pay_rate"] or r["open_rate"]
            try:
                rate = float(rate)
            except (TypeError, ValueError):
                rate = 0.0
            if rate <= 0:
                rate = current_rate
            factor = rate if code == currency.DISPLAY_CURRENCY_SYP else 1.0
            if r["source_type"] != "cash_transfer":
                receipts += usd_debit * factor
                payments += usd_credit * factor
            net += (usd_debit - usd_credit) * factor
        return {
            "receipts": receipts,
            "payments": payments,
            "net_movement": net,
            "currency": code,
        }

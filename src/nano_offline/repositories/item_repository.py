from __future__ import annotations

import json
import math
import sqlite3
import time

from nano_offline.core.asyncdb import Offloadable, blocking
from nano_offline.core.database import Database
from nano_offline.core import bom
from nano_offline.core import event_bus
from nano_offline.core import money
from nano_offline.core import search_index
from nano_offline.repositories.inventory_adjustment import record_inventory_adjustment

_ITEM_LIST_SQL = """
SELECT i.*, c.name AS category_name, u.name AS unit_name, u.abbreviation AS unit_abbreviation,
    (
        EXISTS(SELECT 1 FROM invoice_lines WHERE item_id = i.id)
        OR EXISTS(SELECT 1 FROM inventory_movements WHERE item_id = i.id)
    ) AS has_activity
FROM items i
LEFT JOIN categories c ON c.id=i.category_id
LEFT JOIN units u ON u.id=i.base_unit_id
"""

#: Sentinel for "argument not provided" (so an omitted section_id on update
#: leaves the assignment untouched instead of clearing it).
_UNSET = object()


class ItemRepository(Offloadable):
    def __init__(self, db: Database):
        self.db = db

    #: Screen filter modes shared by :meth:`list`/:meth:`count`/:meth:`summary`
    #: so the whole Materials list is answered by one indexed SQL query per
    #: refresh instead of pulling every row and filtering it in Python.
    _FILTER_MODES = frozenset(
        {"all", "stock", "composite", "service", "low", "no_barcode", "has_barcode", "no_price", "no_movement", "restock"}
    )

    #: Sort keys the grid/screen can request -> SQL expression (alias ``i``).
    _SORT_EXPRS = {
        "name": "i.name",
        "category_name": "COALESCE(c.name, '')",
        "unit_name": "COALESCE(u.name, '')",
        "item_type": "i.item_type",
        "quantity": "COALESCE(i.quantity, 0)",
        "purchase_price": "COALESCE(i.purchase_price, 0)",
        "selling_price": "COALESCE(i.selling_price, 0)",
    }

    def _is_fts(self, conn: sqlite3.Connection, search: str) -> bool:
        return bool(search) and search_index.is_fts_eligible(conn, "items_fts", search)

    def _where_clauses(
        self, search: str, use_fts: bool, mode: str, low_stock: float, ids
    ) -> tuple[str, list]:
        """WHERE fragment + params for the Materials screen (alias ``i``)."""
        parts: list[str] = []
        params: list = []
        if search:
            if use_fts:
                parts.append("items_fts MATCH ?")
                params.append(search_index.match_expression(search))
            else:
                # Literal-substring LIKE (escaped % and _, matching FTS semantics).
                parts.append("(i.name LIKE ? ESCAPE '\\' OR i.barcode LIKE ? ESCAPE '\\')")
                params.extend(
                    [search_index.like_pattern(search), search_index.like_pattern(search)]
                )
        mode = (mode or "all").strip().lower()
        if mode not in self._FILTER_MODES:
            mode = "all"
        stock = "(i.item_type = 'مخزون' AND COALESCE(i.is_composite, 0) = 0)"
        if mode == "stock":
            parts.append(stock)
        elif mode == "composite":
            parts.append("(i.item_type = 'مخزون' AND COALESCE(i.is_composite, 0) = 1)")
        elif mode == "service":
            parts.append("i.item_type = 'خدمة'")
        elif mode == "low":
            parts.append(stock)
            parts.append("COALESCE(i.quantity, 0) < ?")
            params.append(float(low_stock))
        elif mode == "no_barcode":
            parts.append("COALESCE(TRIM(i.barcode), '') = ''")
        elif mode == "has_barcode":
            parts.append("COALESCE(TRIM(i.barcode), '') != ''")
        elif mode == "no_price":
            parts.append(stock)
            parts.append("COALESCE(i.selling_price, 0) <= 0")
        elif mode == "no_movement":
            parts.append(stock)
            parts.append("COALESCE(i.quantity, 0) > 0")
            parts.append(
                "NOT EXISTS(SELECT 1 FROM inventory_movements im WHERE im.item_id = i.id "
                "AND im.movement_type = 'sale' AND im.movement_date >= date('now', ?))"
            )
            params.append("-30 day")
        elif mode == "restock":
            id_list = [int(x) for x in (ids or [])]
            if not id_list:
                parts.append("1 = 0")
            else:
                placeholders = ",".join("?" for _ in id_list)
                parts.append(f"i.id IN ({placeholders})")
                params.extend(id_list)
        return (" AND ".join(parts), params)

    def _order_clause(self, order_by: str, descending: bool) -> str:
        key = (order_by or "name").strip()
        if key == "price_desc":
            return "COALESCE(i.selling_price, 0) DESC, i.name"
        if key == "price_asc":
            return "COALESCE(i.selling_price, 0) ASC, i.name"
        if key == "qty_asc":
            # Services have no meaningful quantity -- push them to the end.
            return "(i.item_type != 'مخزون') ASC, COALESCE(i.quantity, 0) ASC, i.name"
        expr = self._SORT_EXPRS.get(key, "i.name")
        direction = "DESC" if descending else "ASC"
        if key == "name":
            return f"i.name {direction}"
        return f"{expr} {direction}, i.name"

    def _list_sql(
        self, search: str, use_fts: bool, mode: str, low_stock: float, order_by: str,
        descending: bool, ids, limit: int | None, offset: int,
    ) -> tuple[str, list]:
        sql = _ITEM_LIST_SQL
        params: list = []
        if use_fts:
            # FTS5 trigram index answering the same substring semantics
            # (name OR barcode) from an index instead of a full scan.
            sql += " JOIN items_fts ON items_fts.rowid = i.id"
        where, wparams = self._where_clauses(search, use_fts, mode, low_stock, ids)
        if where:
            sql += " WHERE " + where
            params.extend(wparams)
        sql += " ORDER BY " + self._order_clause(order_by, descending)
        if limit is not None:
            sql += " LIMIT ? OFFSET ?"
            params.extend([int(limit), int(offset)])
        return sql, params

    @blocking
    def list(
        self,
        search: str = "",
        limit: int | None = None,
        offset: int = 0,
        *,
        mode: str = "all",
        low_stock: float = 5.0,
        order_by: str = "name",
        descending: bool = False,
        ids=None,
    ) -> list[dict]:
        """List items, optionally searched/filtered/sorted and paged in SQL.

        ``limit``/``offset`` are optional so existing callers that need the
        full set (stats, exports, pickers) keep working unchanged -- but any
        screen rendering this as a scrollable list should pass a ``limit``
        (e.g. 50) and page with ``offset`` instead of pulling every row and
        building a widget for each one. ``mode``/``low_stock``/``order_by``
        push the Materials screen's chip filters and header sort into the
        query so every keystroke is one bounded, indexed query.
        """
        search = search.strip()
        with self.db.connect() as conn:
            use_fts = self._is_fts(conn, search)
            try:
                sql, params = self._list_sql(
                    search, use_fts, mode, low_stock, order_by, descending, ids, limit, offset
                )
                return [dict(r) for r in conn.execute(sql, params).fetchall()]
            except sqlite3.OperationalError:
                # Index vanished or cannot be queried (e.g. tokenizer missing on
                # this build). Fall back to the always-available LIKE path.
                sql, params = self._list_sql(
                    search, False, mode, low_stock, order_by, descending, ids, limit, offset
                )
                return [dict(r) for r in conn.execute(sql, params).fetchall()]

    def list_ids(
        self,
        search: str = "",
        *,
        mode: str = "all",
        low_stock: float = 5.0,
        ids=None,
    ) -> list[int]:
        """Every matching id as an int list, without materialising rows.

        Lets a "select all" act on the whole filtered set (tens of thousands of
        items) without loading or building a widget per row.
        """
        search = search.strip()
        mode = (mode or "all").strip().lower()
        if mode not in self._FILTER_MODES:
            mode = "all"
        with self.db.connect() as conn:
            use_fts = self._is_fts(conn, search)

            def _run(fts: bool) -> list[int]:
                sql = "SELECT i.id FROM items i"
                if fts:
                    sql += " JOIN items_fts ON items_fts.rowid = i.id"
                where, params = self._where_clauses(search, fts, mode, low_stock, ids)
                if where:
                    sql += " WHERE " + where
                sql += " ORDER BY i.name"
                return [int(r[0]) for r in conn.execute(sql, params).fetchall()]

            try:
                return _run(use_fts)
            except sqlite3.OperationalError:
                return _run(False)

    def list_by_ids(self, ids) -> list[dict]:
        """Full rows for a set of ids (chunked), used by bulk print/confirm."""
        out: list[dict] = []
        with self.db.connect() as conn:
            for chunk in self._id_chunks(ids):
                sql, params = self._list_sql("", False, "restock", 5.0, "name", False, chunk, None, 0)
                out.extend(dict(r) for r in conn.execute(sql, params).fetchall())
        return out

    @staticmethod
    def _id_chunks(ids, size: int = 800):
        values = [int(i) for i in ids]
        for start in range(0, len(values), size):
            yield values[start:start + size]

    def bulk_set_category(self, ids, category_id: int | None) -> int:
        """Move every given item to ``category_id`` in one transaction."""
        updated = 0
        with self.db.transaction() as conn:
            for chunk in self._id_chunks(ids):
                placeholders = ",".join("?" for _ in chunk)
                cur = conn.execute(
                    "UPDATE items SET category_id=?, updated_at=CURRENT_TIMESTAMP "
                    f"WHERE id IN ({placeholders})",
                    [category_id, *chunk],
                )
                updated += cur.rowcount
        return updated

    def bulk_scale_selling_price(self, ids, percent: float, *, up: bool = True) -> int:
        """Scale ``selling_price`` by ±percent for every item, in one transaction."""
        factor = 1 + (float(percent) if up else -float(percent)) / 100.0
        updated = 0
        with self.db.transaction() as conn:
            for chunk in self._id_chunks(ids):
                placeholders = ",".join("?" for _ in chunk)
                cur = conn.execute(
                    f"UPDATE items SET selling_price=ROUND(MAX(0.0, COALESCE(selling_price, 0) * ?), {money.MONEY_DECIMALS}), "
                    f"updated_at=CURRENT_TIMESTAMP WHERE id IN ({placeholders})",
                    [factor, *chunk],
                )
                updated += cur.rowcount
        return updated

    def _count_sql(
        self, search: str, use_fts: bool, mode: str, low_stock: float, ids
    ) -> tuple[str, list]:
        sql = "SELECT COUNT(*) FROM items i"
        if use_fts:
            sql += " JOIN items_fts ON items_fts.rowid = i.id"
        where, params = self._where_clauses(search, use_fts, mode, low_stock, ids)
        if where:
            sql += " WHERE " + where
        return sql, params

    @blocking
    def count(self, search: str = "", *, mode: str = "all", low_stock: float = 5.0, ids=None) -> int:
        """Total items matching ``search`` + chip filter, without paging."""
        search = search.strip()
        with self.db.connect() as conn:
            use_fts = self._is_fts(conn, search)
            try:
                sql, params = self._count_sql(search, use_fts, mode, low_stock, ids)
                return int(conn.execute(sql, params).fetchone()[0])
            except sqlite3.OperationalError:
                sql, params = self._count_sql(search, False, mode, low_stock, ids)
                return int(conn.execute(sql, params).fetchone()[0])

    @blocking
    def summary(self, search: str = "", *, mode: str = "all", low_stock: float = 5.0, ids=None) -> dict:
        """Aggregate stats for the Materials KPIs/footer in one query.

        Returns ``count``, ``total_quantity`` (stock, non-composite),
        ``inventory_value`` (qty x average cost), ``low_count`` and
        ``service_count`` over the matching set -- so the screen never has to
        load every row just to sum a few columns.
        """
        search = search.strip()
        with self.db.connect() as conn:
            use_fts = self._is_fts(conn, search)
            try:
                return self._summary_impl(conn, search, use_fts, mode, low_stock, ids)
            except sqlite3.OperationalError:
                return self._summary_impl(conn, search, False, mode, low_stock, ids)

    def _summary_impl(
        self, conn: sqlite3.Connection, search: str, use_fts: bool, mode: str,
        low_stock: float, ids,
    ) -> dict:
        stock = "(i.item_type = 'مخزون' AND COALESCE(i.is_composite, 0) = 0)"
        sql = (
            "SELECT COUNT(*) AS count, "
            f"COALESCE(SUM(CASE WHEN {stock} THEN i.quantity ELSE 0 END), 0) AS total_quantity, "
            f"COALESCE(SUM(CASE WHEN {stock} THEN i.quantity * COALESCE(i.average_cost, 0) ELSE 0 END), 0) AS inventory_value, "
            f"COALESCE(SUM(CASE WHEN {stock} AND COALESCE(i.quantity, 0) < ? THEN 1 ELSE 0 END), 0) AS low_count, "
            "COALESCE(SUM(CASE WHEN i.item_type = 'خدمة' THEN 1 ELSE 0 END), 0) AS service_count "
            "FROM items i"
        )
        params: list = [float(low_stock)]
        if use_fts:
            sql += " JOIN items_fts ON items_fts.rowid = i.id"
        where, wparams = self._where_clauses(search, use_fts, mode, low_stock, ids)
        if where:
            sql += " WHERE " + where
            params.extend(wparams)
        row = conn.execute(sql, params).fetchone()
        return {
            "count": int(row["count"]),
            "total_quantity": float(row["total_quantity"]),
            "inventory_value": float(row["inventory_value"]),
            "low_count": int(row["low_count"]),
            "service_count": int(row["service_count"]),
        }

    @blocking
    def get(self, item_id: int) -> dict | None:
        with self.db.connect() as conn:
            row = conn.execute(
                """SELECT i.*, c.name AS category_name, u.name AS unit_name, u.abbreviation AS unit_abbreviation
                   FROM items i
                   LEFT JOIN categories c ON c.id=i.category_id
                   LEFT JOIN units u ON u.id=i.base_unit_id
                   WHERE i.id=?""",
                (item_id,),
            ).fetchone()
            return dict(row) if row else None

    @blocking
    @blocking
    def count_opening_candidates(self, search: str = "") -> int:
        """Items eligible for an «أول المدة» invoice: stock, non-composite,
        quantity zero, and never used in any invoice line."""
        sql = (
            "SELECT COUNT(*) FROM items i "
            "WHERE i.item_type='مخزون' AND COALESCE(i.is_composite,0)=0 "
            "AND ABS(i.quantity) <= 1e-9 "
            "AND NOT EXISTS (SELECT 1 FROM invoice_lines il WHERE il.item_id=i.id)"
        )
        params: list[object] = []
        text = (search or "").strip()
        if text:
            sql += " AND (i.name LIKE ? OR i.barcode = ?)"
            params += [f"%{text}%", text]
        with self.db.connect() as conn:
            return int(conn.execute(sql, params).fetchone()[0])

    @blocking
    def list_opening_candidates(self, search: str = "", limit: int = 100, offset: int = 0) -> list[dict]:
        sql = (
            "SELECT i.id,i.name,i.barcode,i.purchase_price,i.base_unit_id,"
            "u.name AS unit_name,u.abbreviation AS unit_abbreviation "
            "FROM items i LEFT JOIN units u ON u.id=i.base_unit_id "
            "WHERE i.item_type='مخزون' AND COALESCE(i.is_composite,0)=0 "
            "AND ABS(i.quantity) <= 1e-9 "
            "AND NOT EXISTS (SELECT 1 FROM invoice_lines il WHERE il.item_id=i.id)"
        )
        params: list[object] = []
        text = (search or "").strip()
        if text:
            sql += " AND (i.name LIKE ? OR i.barcode = ?)"
            params += [f"%{text}%", text]
        sql += " ORDER BY i.name LIMIT ? OFFSET ?"
        params += [int(limit), int(offset)]
        with self.db.connect() as conn:
            return [dict(r) for r in conn.execute(sql, params).fetchall()]

    @blocking
    def set_opening_stock(self, item_id: int, quantity: float, unit_cost: float) -> None:
        """Seed an item's opening stock baseline (before conversion to an
        «أول المدة» invoice). Only allowed for zero-stock, never-invoiced items."""
        qty = float(quantity or 0)
        cost = float(unit_cost or 0)
        if qty <= 0:
            raise ValueError("الكمية يجب أن تكون أكبر من صفر")
        if cost < 0:
            raise ValueError("سعر الشراء غير صحيح")
        with self.db.transaction() as conn:
            item = conn.execute(
                "SELECT id,name,item_type,is_composite,quantity FROM items WHERE id=?",
                (int(item_id),),
            ).fetchone()
            if item is None:
                raise ValueError("المادة غير موجودة")
            if str(item["item_type"]) != "مخزون" or int(item["is_composite"] or 0):
                raise ValueError("أول المدة للمواد المخزنية غير التجميعية فقط")
            if conn.execute("SELECT 1 FROM invoice_lines WHERE item_id=? LIMIT 1", (int(item_id),)).fetchone():
                raise ValueError("المادة لها فواتير سابقة — لا يمكن احتسابها أول المدة")
            if abs(float(item["quantity"] or 0)) > 1e-9:
                raise ValueError("كمية المادة ليست صفرًا")
            cost = money.quantized(cost)
            conn.execute(
                "UPDATE items SET opening_quantity=?, opening_unit_cost=?, quantity=?, "
                "average_cost=?, updated_at=CURRENT_TIMESTAMP WHERE id=?",
                (qty, cost, qty, cost, int(item_id)),
            )
            conn.execute(
                "INSERT INTO audit_log(action,entity_type,entity_id,details) VALUES('update','item',?,?)",
                (int(item_id), f"opening_stock:{qty}:{cost}"),
            )

    def pos_catalog(self, limit_best_sellers: int = 12) -> list[dict]:
        """Items for the POS grid, ordered A-Z.

        Deliberately *does not* aggregate sold quantities: grouping hundreds of
        thousands of invoice lines took ~22s on a large database and froze the
        POS screen. Best sellers are computed separately (and cached) by
        :meth:`best_sellers`, so opening POS is a single cheap join.
        """
        sql = """
        SELECT i.*, c.name AS category_name, u.abbreviation AS unit_abbreviation,
               COALESCE(i.section_id, c.section_id) AS section_id,
               0 AS sold_qty
        FROM items i
        LEFT JOIN categories c ON c.id = i.category_id
        LEFT JOIN units u ON u.id = i.base_unit_id
        ORDER BY i.name
        """
        with self.db.connect() as conn:
            return [dict(r) for r in conn.execute(sql).fetchall()]

    # ---- best sellers (cached, never on the POS open path) ----------------
    _BEST_SELLERS_KEY = "cache.best_sellers"

    def _read_best_sellers_cache(self) -> dict | None:
        try:
            with self.db.connect() as conn:
                row = conn.execute(
                    "SELECT value FROM settings WHERE key=?", (self._BEST_SELLERS_KEY,)
                ).fetchone()
            if not row or not row[0]:
                return None
            data = json.loads(str(row[0]))
            return data if isinstance(data, dict) else None
        except Exception:
            return None

    def _write_best_sellers_cache(self, items: list[dict]) -> None:
        try:
            with self.db.transaction() as conn:
                conn.execute(
                    "INSERT INTO settings(key,value) VALUES(?,?) "
                    "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                    (self._BEST_SELLERS_KEY, json.dumps(
                        {"computed_at": time.time(), "items": items}, ensure_ascii=False)),
                )
        except Exception:
            pass

    def best_sellers_stale(self, max_age_seconds: float = 6 * 3600) -> bool:
        cached = self._read_best_sellers_cache()
        if not cached:
            return True
        try:
            return (time.time() - float(cached.get("computed_at") or 0)) > max_age_seconds
        except (TypeError, ValueError):
            return True

    def best_sellers(self, limit: int = 12) -> list[dict]:
        """Cached best-selling items (may be empty until first computed)."""
        cached = self._read_best_sellers_cache() or {}
        entries = cached.get("items") or []
        out: list[dict] = []
        ids = [int(e.get("id")) for e in entries if e.get("id") is not None][: max(0, int(limit))]
        if not ids:
            return []
        placeholders = ",".join("?" for _ in ids)
        qty_by_id = {int(e["id"]): float(e.get("qty") or 0) for e in entries if e.get("id") is not None}
        with self.db.connect() as conn:
            rows = {
                int(r["id"]): dict(r)
                for r in conn.execute(
                    f"SELECT i.*, c.name AS category_name, u.abbreviation AS unit_abbreviation "
                    f"FROM items i LEFT JOIN categories c ON c.id=i.category_id "
                    f"LEFT JOIN units u ON u.id=i.base_unit_id WHERE i.id IN ({placeholders})",
                    ids,
                ).fetchall()
            }
        for item_id in ids:
            row = rows.get(item_id)
            if row is not None:
                row["sold_qty"] = qty_by_id.get(item_id, 0.0)
                out.append(row)
        return out

    @blocking
    def refresh_best_sellers(self, limit: int = 12) -> list[dict]:
        """Recompute the best sellers once and cache them (slow query)."""
        sql = """
        SELECT il.item_id, SUM(il.quantity_in_base) AS q
        FROM invoice_lines il
        JOIN invoices inv ON inv.id = il.invoice_id
        WHERE inv.type='sale'
        GROUP BY il.item_id
        ORDER BY q DESC
        LIMIT ?
        """
        try:
            with self.db.connect() as conn:
                entries = [
                    {"id": int(r["item_id"]), "qty": float(r["q"] or 0)}
                    for r in conn.execute(sql, (max(1, int(limit)),)).fetchall()
                ]
            self._write_best_sellers_cache(entries)
        except Exception:
            entries = []
        return self.best_sellers(limit)

    @blocking
    def purchased_by_party(self, party_type: str, party_id: int, limit: int = 20) -> list[dict]:
        """Items a given customer/supplier has previously transacted, most-frequent first.

        Powers the "مشترياته السابقة" quick filter on the invoice editor --
        derived live from posted invoice lines, same approach as
        ``pos_catalog``'s best-seller ranking, so it never drifts from
        actual history.
        """
        id_column = "customer_id" if party_type == "sale" else "supplier_id"
        sql = f"""
        SELECT i.*, c.name AS category_name, u.abbreviation AS unit_abbreviation,
               COUNT(*) AS times_bought, MAX(inv.invoice_date) AS last_bought
        FROM invoice_lines il
        JOIN invoices inv ON inv.id = il.invoice_id
        JOIN items i ON i.id = il.item_id
        LEFT JOIN categories c ON c.id = i.category_id
        LEFT JOIN units u ON u.id = i.base_unit_id
        WHERE inv.type = ? AND inv.{id_column} = ? AND inv.status = 'posted'
        GROUP BY i.id
        ORDER BY times_bought DESC, last_bought DESC
        LIMIT ?
        """
        with self.db.connect() as conn:
            rows = conn.execute(sql, (party_type, party_id, int(limit))).fetchall()
            return [dict(r) for r in rows]

    @blocking
    def find_by_barcode(self, barcode: str) -> dict | None:
        """Resolve ``barcode`` against an item's primary code (``items.barcode``)
        or any of its secondary codes (``item_barcodes`` -- e.g. a carton
        code alongside the piece code). Either way returns the same item
        row, plus ``matched_unit_id``/``matched_label`` when the match came
        from a secondary code registered against a specific selling unit,
        so a caller (POS) can add the right unit/quantity instead of
        always assuming the base unit.
        """
        code = (barcode or "").strip()
        if not code:
            return None
        with self.db.connect() as conn:
            base_sel = (
                """SELECT i.*, c.name AS category_name, u.name AS unit_name, u.abbreviation AS unit_abbreviation
                   FROM items i
                   LEFT JOIN categories c ON c.id=i.category_id
                   LEFT JOIN units u ON u.id=i.base_unit_id"""
            )
            # Exact match first, then a case-insensitive fallback: many scanners
            # upper/lower-case a Code128 token, and the stored text may differ in
            # case. (SQLite UPPER folds ASCII only, which is exactly the range
            # these codes use.)
            row = conn.execute(base_sel + " WHERE i.barcode=?", (code,)).fetchone()
            if row is None:
                row = conn.execute(base_sel + " WHERE UPPER(i.barcode)=UPPER(?)", (code,)).fetchone()
            if row is not None:
                result = dict(row)
                result["matched_unit_id"] = None
                result["matched_label"] = None
                return result
            alt_sel = (
                """SELECT i.*, c.name AS category_name, u.name AS unit_name, u.abbreviation AS unit_abbreviation,
                          ib.unit_id AS matched_unit_id, ib.label AS matched_label
                   FROM item_barcodes ib
                   JOIN items i ON i.id=ib.item_id
                   LEFT JOIN categories c ON c.id=i.category_id
                   LEFT JOIN units u ON u.id=i.base_unit_id"""
            )
            alt = conn.execute(alt_sel + " WHERE ib.barcode=?", (code,)).fetchone()
            if alt is None:
                alt = conn.execute(alt_sel + " WHERE UPPER(ib.barcode)=UPPER(?)", (code,)).fetchone()
            return dict(alt) if alt else None

    def build_item_card(self, **kwargs) -> str:
        """Signed QR payload for one item (see core.item_card_signing)."""
        from nano_offline.core.item_card_signing import build_item_card

        return build_item_card(self.db, **kwargs)

    def verify_item_card(self, payload: str) -> tuple[str, dict | None, str]:
        """Verify a scanned item-card payload against this device's secret."""
        from nano_offline.core.item_card_signing import verify_item_card

        return verify_item_card(self.db, payload)

    def quiet_item_ids(self, days: int = 30) -> set[int]:
        """Stock item ids with no sale movement in the last ``days`` days."""
        try:
            window = f"-{max(1, int(days))} day"
        except (TypeError, ValueError):
            window = "-30 day"
        with self.db.connect() as conn:
            rows = conn.execute(
                """
                SELECT it.id
                FROM items it
                WHERE it.item_type='مخزون'
                  AND it.is_composite=0
                  AND NOT EXISTS (
                    SELECT 1 FROM inventory_movements im
                    WHERE im.item_id=it.id
                      AND im.movement_type='sale'
                      AND im.movement_date >= date('now', ?)
                  )
                """,
                (window,),
            ).fetchall()
        return {int(r[0]) for r in rows}

    @blocking
    def list_barcodes(self, item_id: int) -> list[dict]:
        """Secondary codes registered for an item (primary code lives on
        the item row itself and is not included here)."""
        with self.db.connect() as conn:
            rows = conn.execute(
                """SELECT ib.*, u.name AS unit_name
                   FROM item_barcodes ib
                   LEFT JOIN units u ON u.id=ib.unit_id
                   WHERE ib.item_id=? ORDER BY ib.id""",
                (item_id,),
            ).fetchall()
            return [dict(r) for r in rows]

    @blocking
    def add_barcode(self, item_id: int, barcode: str, *, unit_id: int | None = None, label: str | None = None) -> int:
        code = (barcode or "").strip()
        if not code:
            raise ValueError("الباركود مطلوب")
        with self.db.transaction() as conn:
            self._check_barcode_free(conn, code)
            try:
                cur = conn.execute(
                    "INSERT INTO item_barcodes(item_id,barcode,unit_id,label) VALUES(?,?,?,?)",
                    (item_id, code, unit_id, (label or "").strip() or None),
                )
            except sqlite3.IntegrityError as exc:
                raise ValueError("هذا الباركود مسجّل بالفعل لهذه المادة") from exc
            return int(cur.lastrowid)

    @blocking
    def remove_barcode(self, barcode_row_id: int) -> None:
        with self.db.transaction() as conn:
            conn.execute("DELETE FROM item_barcodes WHERE id=?", (barcode_row_id,))

    @blocking
    def set_barcode(self, item_id: int, barcode: str | None) -> None:
        """Set (or clear, with an empty value) an item's *primary* barcode.

        Lightweight on purpose: the barcode-assignment sheet edits this one
        field for many rows in a row, so it must not pay for the full-record
        ``update()`` (units, composite checks, opening-cost maths).
        """
        code = (barcode or "").strip() or None
        with self.db.transaction() as conn:
            row = conn.execute("SELECT id FROM items WHERE id=?", (item_id,)).fetchone()
            if row is None:
                raise ValueError("المادة غير موجودة")
            if code is not None:
                self._check_barcode_free(conn, code, exclude_item_id=item_id)
            try:
                conn.execute(
                    "UPDATE items SET barcode=?, updated_at=CURRENT_TIMESTAMP WHERE id=?",
                    (code, item_id),
                )
            except sqlite3.IntegrityError as exc:
                if "barcode" in str(exc):
                    raise ValueError("هذا الباركود مستخدم بالفعل لمادة أخرى") from exc
                raise

    @blocking
    def find_similar_barcodes(self, code: str, *, exclude_item_id: int | None = None) -> list[str]:
        """Item names whose primary or secondary barcode is a likely
        typo/scan-glitch away from ``code`` (see
        ``core.barcode_quality.find_similar``). Advisory only -- callers
        decide whether to warn and let the user proceed.
        """
        code = (code or "").strip()
        if not code:
            return []
        from nano_offline.core.barcode_quality import find_similar

        with self.db.connect() as conn:
            candidates: list[tuple[str, str]] = []
            for row in conn.execute("SELECT barcode, name, id FROM items WHERE barcode IS NOT NULL AND TRIM(barcode)<>''"):
                if exclude_item_id is not None and int(row["id"]) == int(exclude_item_id):
                    continue
                candidates.append((row["barcode"], row["name"]))
            for row in conn.execute(
                """SELECT ib.barcode, i.name, i.id
                   FROM item_barcodes ib JOIN items i ON i.id=ib.item_id"""
            ):
                if exclude_item_id is not None and int(row["id"]) == int(exclude_item_id):
                    continue
                candidates.append((row["barcode"], row["name"]))
        return find_similar(code, candidates)

    @blocking
    def find_similar_names(self, name: str, *, exclude_item_id: int | None = None) -> list[str]:
        """Existing item names that look like a likely duplicate of
        ``name`` -- an exact match once case/whitespace is normalized, or
        a close textual match (e.g. a typo, extra space, or singular vs.
        plural spelling). Advisory only, same pattern as
        ``find_similar_barcodes``: callers warn and let the user proceed,
        since two genuinely different products can share a very similar
        name (e.g. two sizes/colors entered as separate items).
        """
        import difflib

        normalized = " ".join((name or "").strip().split()).casefold()
        if not normalized:
            return []
        matches: list[str] = []
        with self.db.connect() as conn:
            for row in conn.execute("SELECT id, name FROM items"):
                if exclude_item_id is not None and int(row["id"]) == int(exclude_item_id):
                    continue
                other_raw = row["name"] or ""
                other = " ".join(other_raw.strip().split()).casefold()
                if not other:
                    continue
                if other == normalized or difflib.SequenceMatcher(None, normalized, other).ratio() >= 0.84:
                    matches.append(other_raw)
        return matches

    @staticmethod
    def _check_barcode_free(
        conn,
        code: str,
        *,
        exclude_item_id: int | None = None,
        exclude_barcode_row_id: int | None = None,
    ) -> None:
        """Raise if ``code`` already exists as any primary or secondary barcode.

        A barcode is globally unique: it may belong to exactly one item *and*
        exactly one unit. ``exclude_item_id`` only forgives the item's own
        PRIMARY code (so re-setting the same primary is a no-op), while
        ``exclude_barcode_row_id`` forgives one specific secondary row. Any
        other clash -- including the same code on a *different unit of the same
        item* -- is rejected.
        """
        clash = None
        if exclude_item_id is None:
            clash = conn.execute("SELECT 1 FROM items WHERE barcode=?", (code,)).fetchone()
        else:
            clash = conn.execute("SELECT 1 FROM items WHERE barcode=? AND id<>?", (code, exclude_item_id)).fetchone()
        if clash is None:
            if exclude_barcode_row_id is None:
                clash = conn.execute("SELECT 1 FROM item_barcodes WHERE barcode=?", (code,)).fetchone()
            else:
                clash = conn.execute("SELECT 1 FROM item_barcodes WHERE barcode=? AND id<>?", (code, exclude_barcode_row_id)).fetchone()
        if clash is not None:
            raise ValueError("هذا الباركود مستخدم بالفعل لمادة أخرى")

    @blocking
    def units(self, item_id: int) -> list[dict]:
        """Return allowed invoice units with authoritative conversion factors."""
        with self.db.connect() as conn:
            item = conn.execute("SELECT base_unit_id FROM items WHERE id=?", (item_id,)).fetchone()
            if item is None:
                return []
            result: list[dict] = []
            base_id = item["base_unit_id"]
            if base_id is not None:
                u = conn.execute("SELECT * FROM units WHERE id=?", (base_id,)).fetchone()
                if u:
                    d = dict(u)
                    d["conversion_factor"] = 1.0
                    d["is_base"] = True
                    result.append(d)
            rows = conn.execute(
                """SELECT u.*, iu.conversion_factor, iu.selling_price, iu.purchase_price
                   FROM item_units iu JOIN units u ON u.id=iu.unit_id
                   WHERE iu.item_id=? ORDER BY u.name""",
                (item_id,),
            ).fetchall()
            seen = {int(x["id"]) for x in result}
            for row in rows:
                if int(row["id"]) in seen:
                    continue
                d = dict(row)
                d["is_base"] = False
                result.append(d)
            return result

    @blocking
    def components(self, item_id: int) -> list[dict]:
        """Direct components of a composite item (one recipe level)."""
        with self.db.connect() as conn:
            rows = conn.execute(
                """SELECT ic.*, it.name AS component_name, it.item_type AS component_type,
                          it.is_composite AS component_is_composite,
                          u.name AS unit_name, u.abbreviation AS unit_abbreviation
                   FROM item_components ic
                   JOIN items it ON it.id=ic.component_item_id
                   LEFT JOIN units u ON u.id=ic.unit_id
                   WHERE ic.item_id=? ORDER BY ic.id""",
                (item_id,),
            ).fetchall()
            return [dict(r) for r in rows]

    def composite_unit_costs(self) -> dict[int, float]:
        """Unit cost (per one base unit) of every composite item, derived from
        the moving-average cost of its exploded leaf components."""
        with self.db.connect() as conn:
            costs = {
                int(r["id"]): float(r["average_cost"] or 0)
                for r in conn.execute("SELECT id,average_cost FROM items").fetchall()
            }
            comp_ids = [
                int(r["id"])
                for r in conn.execute(
                    "SELECT id FROM items WHERE COALESCE(is_composite,0)=1"
                ).fetchall()
            ]
            out: dict[int, float] = {}
            for cid in comp_ids:
                try:
                    out[cid] = bom.composite_cost(conn, cid, costs, 1.0)
                except Exception:
                    out[cid] = 0.0
            return out

    def _replace_components(self, conn, item_id: int, components: list[dict]) -> None:
        conn.execute("DELETE FROM item_components WHERE item_id=?", (item_id,))
        normalized: list[dict] = []
        seen: set[int] = set()
        for raw in components:
            component_id = int(raw.get("component_item_id") or raw.get("item_id") or 0)
            if component_id <= 0:
                raise ValueError("اختر مكوّنًا صالحًا للمادة التجميعية")
            if component_id == int(item_id):
                raise ValueError("لا يمكن أن تكون المادة مكوّنًا لنفسها")
            if component_id in seen:
                raise ValueError("لا يمكن تكرار المكوّن نفسه في الوصفة")
            seen.add(component_id)
            component = conn.execute(
                "SELECT item_type,name FROM items WHERE id=?", (component_id,)
            ).fetchone()
            if component is None:
                raise ValueError("أحد مكوّنات الوصفة غير موجود")
            if str(component["item_type"]) != "مخزون":
                raise ValueError(f"المكوّن «{component['name']}» يجب أن يكون مادة مخزون لا خدمة")
            try:
                quantity = float(raw.get("quantity") or 0)
                factor = float(raw.get("conversion_factor") or 1)
            except (TypeError, ValueError) as exc:
                raise ValueError("كمية أحد مكوّنات الوصفة غير صحيحة") from exc
            if not math.isfinite(quantity) or quantity <= 0:
                raise ValueError("كمية أحد مكوّنات الوصفة يجب أن تكون أكبر من صفر")
            if not math.isfinite(factor) or factor <= 0:
                raise ValueError("معامل تحويل مكوّن الوصفة غير صحيح")
            unit_id = raw.get("unit_id")
            normalized.append(
                {
                    "component_item_id": component_id,
                    "quantity": quantity,
                    "unit_id": int(unit_id) if unit_id not in (None, "") else None,
                    "conversion_factor": factor,
                }
            )
        if not normalized:
            raise ValueError("أضف مكوّنًا واحدًا على الأقل للمادة التجميعية")
        for row in normalized:
            conn.execute(
                """INSERT INTO item_components(item_id,component_item_id,quantity,unit_id,conversion_factor)
                   VALUES(?,?,?,?,?)""",
                (
                    item_id,
                    row["component_item_id"],
                    row["quantity"],
                    row["unit_id"],
                    row["conversion_factor"],
                ),
            )
        # Reject cycles that the just-inserted edges may have introduced
        # (multi-level recipes are allowed, self-references are not).
        bom.assert_acyclic(conn, int(item_id))

    @blocking
    def activity_summary(self, item_id: int) -> dict:
        """Return sales/purchase and stock metrics for an item."""
        with self.db.connect() as conn:
            row = conn.execute(
                """SELECT i.id, i.name, i.item_type, i.quantity, i.average_cost, i.purchase_price, i.selling_price,
                          COALESCE(SUM(CASE WHEN inv.type='sale' THEN il.quantity_in_base ELSE 0 END),0) AS sold_qty,
                          COALESCE(SUM(CASE WHEN inv.type='purchase' THEN il.quantity_in_base ELSE 0 END),0) AS purchased_qty,
                          COUNT(DISTINCT CASE WHEN inv.type='sale' THEN inv.id END) AS sale_count,
                          COUNT(DISTINCT CASE WHEN inv.type='purchase' THEN inv.id END) AS purchase_count,
                          (SELECT COUNT(*) FROM invoice_lines all_lines WHERE all_lines.item_id=i.id) AS invoice_line_count,
                          (SELECT COUNT(*) FROM inventory_movements other_moves
                           WHERE other_moves.item_id=i.id AND other_moves.movement_type!='adjustment')
                            AS non_adjustment_movement_count,
                          (SELECT COUNT(*) FROM stocktake_lines sl WHERE sl.item_id=i.id) AS stocktake_line_count,
                          MAX(CASE WHEN inv.type='sale' THEN inv.invoice_date END) AS last_sale_date,
                          MAX(CASE WHEN inv.type='purchase' THEN inv.invoice_date END) AS last_purchase_date
                   FROM items i
                   LEFT JOIN invoice_lines il ON il.item_id=i.id
                   LEFT JOIN invoices inv ON inv.id=il.invoice_id AND inv.status='posted'
                   WHERE i.id=?
                   GROUP BY i.id""",
                (item_id,),
            ).fetchone()
            if row is None:
                raise ValueError("المادة غير موجودة")
            result = dict(row)
            qty = float(result.get("quantity") or 0)
            avg = float(result.get("average_cost") or 0)
            sell = float(result.get("selling_price") or 0)
            result["inventory_cost_value"] = qty * avg
            result["inventory_sale_value"] = qty * sell
            return result

    @blocking
    def movements(self, item_id: int, limit: int = 30) -> list[dict]:
        with self.db.connect() as conn:
            rows = conn.execute(
                """SELECT m.*, inv.type AS invoice_type, inv.reference AS invoice_reference
                   FROM inventory_movements m
                   LEFT JOIN invoices inv ON inv.id=m.invoice_id
                   WHERE m.item_id=?
                   ORDER BY m.movement_date DESC, m.id DESC
                   LIMIT ?""",
                (item_id, int(limit)),
            ).fetchall()
            return [dict(r) for r in rows]

    @blocking
    def create(
        self,
        *,
        name: str,
        category_id: int | None = None,
        item_type: str = "مخزون",
        purchase_price: float = 0,
        selling_price: float = 0,
        quantity: float = 0,
        base_unit_id: int | None = None,
        item_units: list[dict] | None = None,
        barcode: str | None = None,
        is_composite: bool = False,
        components: list[dict] | None = None,
        section_id: int | None = None,
    ) -> int:
        name = name.strip()
        if not name:
            raise ValueError("اسم المادة مطلوب")
        if item_type not in {"مخزون", "خدمة"}:
            raise ValueError("نوع المادة غير صحيح")
        composite = bool(is_composite)
        if composite and item_type != "مخزون":
            raise ValueError("المادة التجميعية يجب أن تكون من نوع مخزون")
        if composite and not components:
            raise ValueError("أضف مكوّنات المادة التجميعية")
        initial_qty = 0.0 if (item_type == "خدمة" or composite) else float(quantity or 0)
        avg = money.quantized(purchase_price or 0)
        selling = money.quantized(selling_price or 0)
        if initial_qty < 0 or avg < 0 or selling < 0:
            raise ValueError("القيم المالية أو الكمية غير صحيحة")
        code = (barcode or "").strip() or None
        with self.db.transaction() as conn:
            if code is not None:
                self._check_barcode_free(conn, code, exclude_item_id=None)
            try:
                cur = conn.execute(
                    """INSERT INTO items(
                           name,category_id,item_type,purchase_price,selling_price,quantity,average_cost,
                           opening_quantity,opening_unit_cost,base_unit_id,barcode,is_composite,section_id
                       ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        name, category_id, item_type, avg, selling,
                        initial_qty, 0.0 if composite else avg,
                        initial_qty, (0.0 if composite else avg) if initial_qty else 0.0,
                        base_unit_id, code, 1 if composite else 0,
                        int(section_id) if section_id else None,
                    ),
                )
            except sqlite3.IntegrityError as exc:
                if "barcode" in str(exc):
                    raise ValueError("هذا الباركود مستخدم بالفعل لمادة أخرى") from exc
                raise
            item_id = int(cur.lastrowid)
            self._replace_units(conn, item_id, base_unit_id, item_units or [])
            if composite:
                self._replace_components(conn, item_id, components or [])
            elif initial_qty:
                conn.execute(
                    """INSERT INTO inventory_movements(item_id,movement_type,quantity_delta,unit_cost,value_delta,movement_date)
                       VALUES(?,?,?,?,?,date('now'))""",
                    (item_id, "adjustment", initial_qty, avg, money.quantized(initial_qty * avg)),
                )
            conn.execute(
                "INSERT INTO audit_log(action,entity_type,entity_id,details) VALUES('create','item',?,?)",
                (item_id, name),
            )
        event_bus.publish(event_bus.ITEM_CREATED, {"item_id": item_id, "name": name})
        return item_id

    @blocking
    def update(
        self,
        item_id: int,
        *,
        name: str,
        category_id: int | None = None,
        item_type: str = "مخزون",
        purchase_price: float = 0,
        selling_price: float = 0,
        base_unit_id: int | None = None,
        item_units: list[dict] | None = None,
        barcode: str | None = None,
        quantity: float | None = None,
        is_composite: bool | None = None,
        components: list[dict] | None = None,
        section_id: int | None | object = _UNSET,
    ) -> None:
        name = name.strip()
        if not name:
            raise ValueError("اسم المادة مطلوب")
        if item_type not in {"مخزون", "خدمة"}:
            raise ValueError("نوع المادة غير صحيح")
        requested_quantity = None
        if quantity is not None:
            try:
                requested_quantity = float(quantity)
            except (TypeError, ValueError) as exc:
                raise ValueError("الكمية غير صحيحة") from exc
            if not math.isfinite(requested_quantity) or requested_quantity < 0:
                raise ValueError("الكمية يجب أن تكون رقمًا صالحًا غير سالب")
            if item_type == "خدمة" and requested_quantity > 1e-9:
                raise ValueError("لا يمكن تحديد كمية لمادة من نوع خدمة")
        code = (barcode or "").strip() or None
        with self.db.transaction() as conn:
            old = conn.execute("SELECT * FROM items WHERE id=?", (item_id,)).fetchone()
            if old is None:
                raise ValueError("المادة غير موجودة")
            old_composite = bool(old["is_composite"])
            composite = old_composite if is_composite is None else bool(is_composite)
            if composite and item_type != "مخزون":
                raise ValueError("المادة التجميعية يجب أن تكون من نوع مخزون")
            before = self._snapshot(conn, item_id)
            used = conn.execute(
                "SELECT 1 FROM invoice_lines WHERE item_id=? LIMIT 1", (item_id,)
            ).fetchone()
            if old["item_type"] != item_type and used:
                raise ValueError("لا يمكن تغيير نوع المادة بعد استخدامها في فاتورة")
            if composite and not old_composite:
                # Turning a plain item into a composite: it must have no
                # document history and no stock, otherwise its old movements
                # would silently keep moving stock the new recipe now owns.
                if used:
                    raise ValueError("لا يمكن تحويل مادة مستخدمة في فواتير إلى مادة تجميعية")
                if abs(float(old["quantity"] or 0)) > 1e-9 or abs(float(old["opening_quantity"] or 0)) > 1e-9:
                    raise ValueError("لا يمكن تحويل مادة لها رصيد إلى مادة تجميعية — صفّر رصيدها أولًا")
                conn.execute(
                    "DELETE FROM inventory_movements WHERE item_id=? AND invoice_id IS NULL", (item_id,)
                )
            if code is not None:
                self._check_barcode_free(conn, code, exclude_item_id=item_id)
            try:
                conn.execute(
                    """UPDATE items SET name=?,category_id=?,item_type=?,purchase_price=?,selling_price=?,base_unit_id=?,barcode=?,is_composite=?,updated_at=CURRENT_TIMESTAMP
                       WHERE id=?""",
                    (
                        name, category_id, item_type,
                        money.quantized(purchase_price or 0), money.quantized(selling_price or 0),
                        base_unit_id, code, 1 if composite else 0, item_id,
                    ),
                )
            except sqlite3.IntegrityError as exc:
                if "barcode" in str(exc):
                    raise ValueError("هذا الباركود مستخدم بالفعل لمادة أخرى") from exc
                raise
            self._replace_units(conn, item_id, base_unit_id, item_units or [])
            if section_id is not _UNSET:
                conn.execute(
                    "UPDATE items SET section_id=? WHERE id=?",
                    (int(section_id) if section_id else None, item_id),
                )

            if composite:
                if components is not None:
                    self._replace_components(conn, item_id, components)
                elif not old_composite:
                    raise ValueError("أضف مكوّنات المادة التجميعية")
                # A composite never holds stock of its own.
                conn.execute(
                    "UPDATE items SET quantity=0,average_cost=0,opening_quantity=0,opening_unit_cost=0 WHERE id=?",
                    (item_id,),
                )
            else:
                if old_composite:
                    conn.execute("DELETE FROM item_components WHERE item_id=?", (item_id,))
                has_purchases = conn.execute(
                    "SELECT 1 FROM invoice_lines il JOIN invoices inv ON inv.id=il.invoice_id "
                    "WHERE il.item_id=? AND inv.type='purchase' LIMIT 1",
                    (item_id,),
                ).fetchone()

                # Keep the opening-cost baseline (which rebuild_inventory uses to
                # value the opening stock) in sync with a manually edited purchase
                # price, otherwise the next rebuild would revert purchase_price /
                # average_cost to the ORIGINAL opening cost. Real purchase
                # invoices remain authoritative (their weighted average wins).
                opening_qty = float(old["opening_quantity"] or 0)
                if not has_purchases and opening_qty > 0:
                    new_cost = money.quantized(purchase_price or 0)
                    conn.execute(
                        "UPDATE items SET opening_unit_cost=?,average_cost=? WHERE id=?",
                        (new_cost, new_cost, item_id),
                    )
                if requested_quantity is not None and item_type == "مخزون":
                    old_quantity = float(old["quantity"] or 0)
                    diff = requested_quantity - old_quantity
                    if abs(diff) >= 1e-9:
                        average_cost = float(old["average_cost"] or 0)
                        unit_cost = (
                            average_cost
                            if has_purchases and average_cost > 0
                            else money.quantized(purchase_price or 0)
                        )
                        record_inventory_adjustment(conn, item_id, diff, unit_cost)
                        if abs(old_quantity) < 1e-9 and requested_quantity > 1e-9:
                            conn.execute(
                                "UPDATE items SET average_cost=? WHERE id=?",
                                (unit_cost, item_id),
                            )
            conn.execute(
                "INSERT INTO audit_log(action,entity_type,entity_id,details) VALUES('update','item',?,?)",
                (item_id, name),
            )
            after = self._snapshot(conn, item_id)
        event_bus.publish(event_bus.ITEM_UPDATED, {"item_id": item_id, "name": name, "before": before, "after": after})

    @staticmethod
    def _snapshot(conn, item_id: int) -> dict | None:
        """A serialisable image of an item + its sub-units/barcodes (undo/redo)."""
        row = conn.execute("SELECT * FROM items WHERE id=?", (item_id,)).fetchone()
        if row is None:
            return None
        units = [
            {
                "unit_id": int(u["unit_id"]),
                "conversion_factor": float(u["conversion_factor"] or 1),
                "purchase_price": u["purchase_price"],
                "selling_price": u["selling_price"],
            }
            for u in conn.execute(
                "SELECT * FROM item_units WHERE item_id=? ORDER BY id", (item_id,)
            ).fetchall()
        ]
        barcodes = [
            {"barcode": b["barcode"], "unit_id": b["unit_id"]}
            for b in conn.execute(
                "SELECT barcode,unit_id FROM item_barcodes WHERE item_id=? ORDER BY id", (item_id,)
            ).fetchall()
        ]
        components = [
            {
                "component_item_id": int(c["component_item_id"]),
                "quantity": float(c["quantity"] or 0),
                "unit_id": c["unit_id"],
                "conversion_factor": float(c["conversion_factor"] or 1),
            }
            for c in conn.execute(
                "SELECT component_item_id,quantity,unit_id,conversion_factor "
                "FROM item_components WHERE item_id=? ORDER BY id",
                (item_id,),
            ).fetchall()
        ]
        movements = [
            {
                "movement_type": movement["movement_type"],
                "quantity_delta": float(movement["quantity_delta"]),
                "unit_cost": float(movement["unit_cost"] or 0),
                "value_delta": float(movement["value_delta"] or 0),
                "movement_date": movement["movement_date"],
                "invoice_id": movement["invoice_id"],
            }
            for movement in conn.execute(
                """SELECT movement_type,quantity_delta,unit_cost,value_delta,movement_date,invoice_id
                   FROM inventory_movements WHERE item_id=? ORDER BY id""",
                (item_id,),
            ).fetchall()
        ]
        return {
            "name": row["name"],
            "category_id": row["category_id"],
            "item_type": row["item_type"],
            "purchase_price": float(row["purchase_price"] or 0),
            "selling_price": float(row["selling_price"] or 0),
            "base_unit_id": row["base_unit_id"],
            "barcode": row["barcode"],
            "quantity": float(row["quantity"] or 0),
            "is_composite": int(row["is_composite"] or 0),
            "section_id": row["section_id"],
            "units": units,
            "barcodes": barcodes,
            "components": components,
            "movements": movements,
        }

    @blocking
    def delete(self, item_id: int) -> None:
        # Invoice and stocktake history must remain attached to its item.
        # Adjustment-only history can be discarded with an explicitly
        # deleted item once its current and opening balances are both zero.
        with self.db.transaction() as conn:
            item = conn.execute(
                "SELECT quantity,opening_quantity FROM items WHERE id=?",
                (item_id,),
            ).fetchone()
            if item is None:
                raise ValueError("المادة غير موجودة")
            invoiced = conn.execute("SELECT 1 FROM invoice_lines WHERE item_id=? LIMIT 1", (item_id,)).fetchone()
            movement_counts = conn.execute(
                """SELECT COUNT(*) AS total,
                          SUM(CASE WHEN movement_type!='adjustment' THEN 1 ELSE 0 END) AS other
                   FROM inventory_movements WHERE item_id=?""",
                (item_id,),
            ).fetchone()
            stocktake = conn.execute(
                "SELECT 1 FROM stocktake_lines WHERE item_id=? LIMIT 1", (item_id,)
            ).fetchone()
            has_movements = int(movement_counts["total"] or 0) > 0
            adjustment_only_delete = (
                has_movements
                and abs(float(item["quantity"] or 0)) < 1e-9
                and abs(float(item["opening_quantity"] or 0)) < 1e-9
                and int(movement_counts["other"] or 0) == 0
                and not stocktake
            )
            if invoiced or stocktake or (has_movements and not adjustment_only_delete):
                raise ValueError("لا يمكن حذف المادة لوجود حركات مخزون أو فواتير مرتبطة بها")
            before = self._snapshot(conn, item_id)
            if adjustment_only_delete:
                conn.execute(
                    "DELETE FROM inventory_movements WHERE item_id=? AND movement_type='adjustment'",
                    (item_id,),
                )
            conn.execute("DELETE FROM items WHERE id=?", (item_id,))
            conn.execute(
                "INSERT INTO audit_log(action,entity_type,entity_id,details) VALUES('delete','item',?,NULL)",
                (item_id,),
            )
        event_bus.publish(event_bus.ITEM_DELETED, {"item_id": item_id, "before": before})

    @blocking
    def delete_opening_balance(self, item_id: int) -> dict:
        """Remove an item's opening stock entry (mistake undo).

        Adding a stock item with an opening quantity writes one
        ``inventory_movements`` row of type ``adjustment`` (invoice_id NULL)
        plus the ``items.opening_quantity``/``opening_unit_cost`` baseline,
        which ``AccountingRebuilder.rebuild_inventory`` replays on every
        rebuild. This clears that baseline entirely so a rebuild reproduces
        empty stock, and deletes the matching opening adjustment row.

        Deliberately narrow, like :meth:`delete`: allowed only while the item
        has never appeared on any invoice and its only inventory history is
        that single opening adjustment. Once real documents exist the opening
        baseline is load-bearing history, so it must be corrected through a
        stocktake instead of removed underneath it.
        """
        with self.db.transaction() as conn:
            item = conn.execute(
                "SELECT id,item_type,is_composite,opening_quantity,opening_unit_cost FROM items WHERE id=?",
                (item_id,),
            ).fetchone()
            if item is None:
                raise ValueError("المادة غير موجودة")
            if str(item["item_type"]) != "مخزون" or int(item["is_composite"] or 0):
                raise ValueError("الرصيد الافتتاحي يُطبَّق على مواد المخزون فقط")
            invoiced = conn.execute(
                "SELECT 1 FROM invoice_lines WHERE item_id=? LIMIT 1", (item_id,)
            ).fetchone()
            if invoiced:
                raise ValueError("لا يمكن حذف الرصيد الافتتاحي بعد استخدام المادة في فاتورة")
            adjustments = conn.execute(
                "SELECT COUNT(*) AS c FROM inventory_movements WHERE item_id=? AND invoice_id IS NULL",
                (item_id,),
            ).fetchone()["c"]
            if int(adjustments or 0) > 1:
                raise ValueError("يوجد أكثر من تسوية مخزون لهذه المادة — صحّح الرصيد عبر الجرد")

            opening_qty = float(item["opening_quantity"] or 0)
            opening_cost = float(item["opening_unit_cost"] or 0)
            conn.execute(
                "DELETE FROM inventory_movements WHERE item_id=? AND invoice_id IS NULL",
                (item_id,),
            )
            conn.execute(
                "UPDATE items SET quantity=0,opening_quantity=0,average_cost=0,opening_unit_cost=0,"
                "updated_at=CURRENT_TIMESTAMP WHERE id=?",
                (item_id,),
            )
            conn.execute(
                "INSERT INTO audit_log(action,entity_type,entity_id,details) VALUES('opening_delete','item',?,?)",
                (item_id, f"qty={opening_qty} cost={opening_cost}"),
            )
            return {"removed_quantity": opening_qty, "removed_unit_cost": opening_cost}

    @staticmethod
    def _replace_units(conn, item_id: int, base_unit_id: int | None, item_units: list[dict]) -> None:
        conn.execute("DELETE FROM item_units WHERE item_id=?", (item_id,))
        seen: set[int] = set()
        for raw in item_units:
            unit_id = int(raw["unit_id"])
            factor = float(raw.get("conversion_factor", 1))
            if factor <= 0:
                raise ValueError("معامل تحويل الوحدة يجب أن يكون أكبر من صفر")
            if base_unit_id is not None and int(base_unit_id) == unit_id:
                continue
            if unit_id in seen:
                continue
            seen.add(unit_id)
            sp_raw = raw.get("selling_price")
            sp_val = money.quantized(sp_raw) if sp_raw not in (None, "") else None
            if sp_val is not None and sp_val < 0:
                raise ValueError("سعر بيع الوحدة الفرعية لا يمكن أن يكون سالبًا")
            pp_raw = raw.get("purchase_price")
            pp_val = money.quantized(pp_raw) if pp_raw not in (None, "") else None
            if pp_val is not None and pp_val < 0:
                raise ValueError("سعر شراء الوحدة الفرعية لا يمكن أن يكون سالبًا")
            conn.execute(
                "INSERT INTO item_units(item_id,unit_id,conversion_factor,selling_price,purchase_price) VALUES(?,?,?,?,?)",
                (item_id, unit_id, factor, sp_val, pp_val),
            )

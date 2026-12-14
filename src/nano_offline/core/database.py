from __future__ import annotations

import contextlib
import sqlite3
import threading
from pathlib import Path
from typing import Iterator

from nano_offline.core import branding
from nano_offline.core import default_brand
from nano_offline.core import search_index

# PHASE10 wave2 (B4): expense receipt photo columns (receipt_image/receipt_name) live in the expenses table schema + migration.
SCHEMA_VERSION = 28  # cashboxes: multiple cash boxes + cashbox_id tagging

SCHEMA_SQL = r"""
CREATE TABLE IF NOT EXISTS schema_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

-- Print stations / departments (kitchen, bar, ...). Each section routes its
-- items' station tickets to one network ESC/POS printer. Kept in the DB so
-- the routing definition travels with backups; see SectionPrintService.
CREATE TABLE IF NOT EXISTS sections (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL COLLATE NOCASE UNIQUE,
    kind TEXT NOT NULL DEFAULT 'kitchen' CHECK(kind IN ('kitchen','receipt')),
    -- 'network' = raw ESC/POS over TCP (printer_host/port); 'system' = an
    -- OS-installed printer printed by name (printer_name), e.g. a network
    -- printer the user added in Windows (schema 25).
    printer_type TEXT NOT NULL DEFAULT 'network' CHECK(printer_type IN ('network','system')),
    printer_name TEXT,
    printer_host TEXT,
    printer_port INTEGER NOT NULL DEFAULT 9100,
    paper_width_mm INTEGER NOT NULL DEFAULT 80 CHECK(paper_width_mm IN (58,80)),
    copies INTEGER NOT NULL DEFAULT 1 CHECK(copies > 0),
    encoding TEXT NOT NULL DEFAULT 'cp1256',
    -- When this section's printer keeps failing, its tickets are re-sent to
    -- this fallback section's printer instead (schema 21).
    fallback_section_id INTEGER REFERENCES sections(id) ON DELETE SET NULL,
    active INTEGER NOT NULL DEFAULT 1 CHECK(active IN (0,1)),
    sort_order INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

-- Restaurant dining tables (optionally grouped by area/floor). Purely a
-- labelling aid: an open order stores the table name in its reference so the
-- tables/kitchen boards can display it.
CREATE TABLE IF NOT EXISTS restaurant_tables (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL COLLATE NOCASE UNIQUE,
    area TEXT,
    sort_order INTEGER NOT NULL DEFAULT 0,
    active INTEGER NOT NULL DEFAULT 1 CHECK(active IN (0,1)),
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS customers (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL COLLATE NOCASE UNIQUE,
    phone TEXT,
    address TEXT,
    balance REAL NOT NULL DEFAULT 0,
    -- Party opening balance: signed natural balance (customer positive =
    -- receivable / debit; supplier positive = payable / credit). Posted as a
    -- balanced OPENING_EQUITY ledger pair, never as a fake sale/purchase.
    opening_balance REAL NOT NULL DEFAULT 0,
    opening_balance_date TEXT,
    -- Snapshot of the display rate/currency captured when the opening balance
    -- was set, so reopening/printing keeps its historical value.
    opening_exchange_rate REAL,
    opening_currency_code TEXT,
    -- Preferred dealing currency: '' = inherit the global display currency.
    currency TEXT NOT NULL DEFAULT '',
    credit_limit REAL NOT NULL DEFAULT 0,
    notes TEXT,
    -- 1 for internal accounts (e.g. the restaurant open-orders ledger) that
    -- must never appear in the customer list / pickers (schema 24).
    is_system INTEGER NOT NULL DEFAULT 0 CHECK(is_system IN (0,1)),
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS suppliers (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL COLLATE NOCASE UNIQUE,
    phone TEXT,
    address TEXT,
    balance REAL NOT NULL DEFAULT 0,
    opening_balance REAL NOT NULL DEFAULT 0,
    opening_balance_date TEXT,
    opening_exchange_rate REAL,
    opening_currency_code TEXT,
    currency TEXT NOT NULL DEFAULT '',
    credit_limit REAL NOT NULL DEFAULT 0,
    notes TEXT,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS categories (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL COLLATE NOCASE UNIQUE,
    -- Default print station for items in this category (items.section_id wins).
    section_id INTEGER REFERENCES sections(id) ON DELETE SET NULL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS units (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL COLLATE NOCASE UNIQUE,
    abbreviation TEXT,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL COLLATE NOCASE UNIQUE,
    category_id INTEGER REFERENCES categories(id) ON DELETE RESTRICT,
    -- Optional per-item print station override (else the category's section).
    section_id INTEGER REFERENCES sections(id) ON DELETE SET NULL,
    item_type TEXT NOT NULL DEFAULT 'مخزون' CHECK(item_type IN ('مخزون','خدمة')),
    purchase_price REAL NOT NULL DEFAULT 0 CHECK(purchase_price >= 0),
    selling_price REAL NOT NULL DEFAULT 0 CHECK(selling_price >= 0),
    quantity REAL NOT NULL DEFAULT 0,
    average_cost REAL NOT NULL DEFAULT 0,
    opening_quantity REAL NOT NULL DEFAULT 0,
    opening_unit_cost REAL NOT NULL DEFAULT 0,
    base_unit_id INTEGER REFERENCES units(id) ON DELETE RESTRICT,
    barcode TEXT,
    -- Composite/assembly item: a sellable material built from other stock
    -- items (see item_components). It never holds stock of its own -- selling
    -- one explodes into its leaf components and consumes those from stock.
    is_composite INTEGER NOT NULL DEFAULT 0 CHECK(is_composite IN (0,1)),
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

-- Partial unique index: many items legitimately have no barcode at all, and
-- SQLite already treats every NULL as distinct under UNIQUE -- but an empty
-- string is not NULL, so the WHERE clause excludes '' too, letting several
-- barcode-less items coexist without a bogus uniqueness clash.
CREATE UNIQUE INDEX IF NOT EXISTS idx_items_barcode
    ON items(barcode) WHERE barcode IS NOT NULL AND TRIM(barcode) <> '';

-- Secondary barcodes for the same item -- e.g. a separate code printed on
-- the carton/pack vs the single piece, or an old code the manufacturer
-- retired and replaced (kept here so stock printed with the old label can
-- still be scanned). items.barcode remains the item's *primary* code and
-- is unaffected by this table; each row here is an additional alias that
-- resolves to the same item. unit_id lets a specific packaging barcode
-- (e.g. "carton") map to a specific selling unit so scanning it can add
-- the right quantity, not just identify the item.
CREATE TABLE IF NOT EXISTS item_barcodes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    item_id INTEGER NOT NULL REFERENCES items(id) ON DELETE CASCADE,
    barcode TEXT NOT NULL,
    unit_id INTEGER REFERENCES units(id) ON DELETE SET NULL,
    label TEXT,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

-- Global uniqueness spans this table AND items.barcode together (enforced
-- in ItemRepository, since SQLite can't express a UNIQUE constraint across
-- two different tables) -- a code can only ever mean one item, whether it
-- is that item's primary or a secondary code.
CREATE UNIQUE INDEX IF NOT EXISTS idx_item_barcodes_barcode ON item_barcodes(barcode);
CREATE INDEX IF NOT EXISTS idx_item_barcodes_item ON item_barcodes(item_id);

CREATE TABLE IF NOT EXISTS item_units (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    item_id INTEGER NOT NULL REFERENCES items(id) ON DELETE CASCADE,
    unit_id INTEGER NOT NULL REFERENCES units(id) ON DELETE RESTRICT,
    conversion_factor REAL NOT NULL DEFAULT 1 CHECK(conversion_factor > 0),
    -- Optional per-unit selling price override (USD, same unit as items.selling_price).
    -- When NULL, the unit prices as base selling_price x conversion_factor.
    selling_price REAL,
    -- Optional per-unit purchase price override (USD, same unit as items.purchase_price).
    -- When NULL, purchase invoices price the unit as base purchase_price x conversion_factor.
    purchase_price REAL,
    UNIQUE(item_id, unit_id)
);

-- Recipe (bill of materials) for a composite item: the stock materials that
-- go into one base unit of `item_id`. `quantity` is expressed in the
-- component's `unit_id` (default its base unit) and `conversion_factor` maps
-- it to the component's base units. Components may themselves be composite
-- (multi-level assembles) -- cycles are rejected in ItemRepository via
-- core.bom.assert_acyclic. A composite never carries its own stock; selling
-- it consumes these leaves (AccountingRebuilder.rebuild_inventory).
CREATE TABLE IF NOT EXISTS item_components (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    item_id INTEGER NOT NULL REFERENCES items(id) ON DELETE CASCADE,
    component_item_id INTEGER NOT NULL REFERENCES items(id) ON DELETE RESTRICT,
    quantity REAL NOT NULL CHECK(quantity > 0),
    unit_id INTEGER REFERENCES units(id) ON DELETE RESTRICT,
    conversion_factor REAL NOT NULL DEFAULT 1 CHECK(conversion_factor > 0),
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(item_id, component_item_id),
    CHECK(item_id <> component_item_id)
);
CREATE INDEX IF NOT EXISTS idx_item_components_item ON item_components(item_id);
CREATE INDEX IF NOT EXISTS idx_item_components_component ON item_components(component_item_id);

CREATE TABLE IF NOT EXISTS invoices (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    type TEXT NOT NULL CHECK(type IN ('sale','purchase')),
    customer_id INTEGER REFERENCES customers(id) ON DELETE RESTRICT,
    supplier_id INTEGER REFERENCES suppliers(id) ON DELETE RESTRICT,
    invoice_date TEXT NOT NULL,
    reference TEXT,
    notes TEXT,
    total REAL NOT NULL DEFAULT 0 CHECK(total >= 0),
    initial_paid_amount REAL NOT NULL DEFAULT 0 CHECK(initial_paid_amount >= 0),
    paid_amount REAL NOT NULL DEFAULT 0 CHECK(paid_amount >= 0),
    -- Snapshot of whether this sale was allowed to oversell stock. Kept on
    -- the invoice so a later admin change cannot make an old oversold sale
    -- fail the next inventory rebuild.
    allow_negative_stock INTEGER NOT NULL DEFAULT 0 CHECK(allow_negative_stock IN (0,1)),
    status TEXT NOT NULL DEFAULT 'posted',
    -- Snapshot of the *display* currency in effect the moment the invoice was
    -- created (see core/currency.py). Printed documents must keep showing the
    -- rate that was actually used to compute the invoice's amounts, even if
    -- the admin changes today's rate later -- otherwise an old SYP invoice
    -- would silently reprice itself against a rate that never applied to it.
    invoice_exchange_rate REAL,
    invoice_currency_code TEXT,
    invoice_currency_symbol TEXT,
    -- JSON snapshot of the print choices in force when the invoice was
    -- created (show flags, footer, due-days policy, business type). Reprints
    -- keep the original look even after the admin changes those settings.
    -- NULL means a legacy row and falls back to the live settings.
    print_options TEXT,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CHECK((type='sale' AND supplier_id IS NULL) OR (type='purchase' AND customer_id IS NULL))
);

CREATE TABLE IF NOT EXISTS invoice_lines (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    invoice_id INTEGER NOT NULL REFERENCES invoices(id) ON DELETE CASCADE,
    item_id INTEGER REFERENCES items(id) ON DELETE RESTRICT,
    description TEXT NOT NULL,
    unit_id INTEGER REFERENCES units(id) ON DELETE RESTRICT,
    conversion_factor REAL NOT NULL DEFAULT 1 CHECK(conversion_factor > 0),
    quantity REAL NOT NULL CHECK(quantity > 0),
    quantity_in_base REAL NOT NULL CHECK(quantity_in_base > 0),
    unit_price REAL NOT NULL CHECK(unit_price >= 0),
    total REAL NOT NULL CHECK(total >= 0),
    unit_cost REAL NOT NULL DEFAULT 0,
    cost_amount REAL NOT NULL DEFAULT 0,
    -- When this line's station ticket has been sent to its section printer
    -- (schema 20). Lets "send new items to kitchen" print only what was added
    -- since the order was last sent, instead of reprinting the whole ticket.
    printed_at TEXT,
    -- When the kitchen marked this line ready (schema 22). A newer send
    -- (printed_at) than ready (kitchen_ready_at) means it is cooking again.
    kitchen_ready_at TEXT
);

-- Frozen snapshot of a composite sale line's exploded leaf components, taken
-- at sale time so a later edit to the composite's recipe can never rewrite
-- historical stock/COGS. `base_qty` is the total component base units consumed
-- by the whole line (recipe qty x sold composite qty). The rebuild recomputes
-- each component's cost from its moving average at this line's position.
CREATE TABLE IF NOT EXISTS invoice_line_components (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    invoice_line_id INTEGER NOT NULL REFERENCES invoice_lines(id) ON DELETE CASCADE,
    component_item_id INTEGER NOT NULL REFERENCES items(id) ON DELETE RESTRICT,
    base_qty REAL NOT NULL CHECK(base_qty > 0),
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_ilc_line ON invoice_line_components(invoice_line_id);
CREATE INDEX IF NOT EXISTS idx_ilc_component ON invoice_line_components(component_item_id);

-- Durable print queue for network ESC/POS station tickets. Payload is stored
-- pre-rendered so a retry after an app restart sends exactly what was
-- prepared even if templates/settings changed since. `dedupe_key` prevents
-- reprinting the same invoice/section twice on retries or re-saves.
CREATE TABLE IF NOT EXISTS print_jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    invoice_id INTEGER NOT NULL REFERENCES invoices(id) ON DELETE CASCADE,
    section_id INTEGER REFERENCES sections(id) ON DELETE SET NULL,
    printer_host TEXT NOT NULL,
    printer_port INTEGER NOT NULL DEFAULT 9100,
    payload BLOB NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending','sent','failed')),
    attempts INTEGER NOT NULL DEFAULT 0,
    error TEXT,
    dedupe_key TEXT NOT NULL UNIQUE,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    sent_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_print_jobs_status ON print_jobs(status, id);

CREATE TABLE IF NOT EXISTS payments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    invoice_id INTEGER REFERENCES invoices(id) ON DELETE SET NULL,
    customer_id INTEGER REFERENCES customers(id) ON DELETE RESTRICT,
    supplier_id INTEGER REFERENCES suppliers(id) ON DELETE RESTRICT,
    direction TEXT NOT NULL CHECK(direction IN ('in','out')),
    amount REAL NOT NULL CHECK(amount > 0),
    payment_date TEXT NOT NULL,
    reference TEXT,
    notes TEXT,
    source_type TEXT NOT NULL DEFAULT 'legacy',
    source_id INTEGER,
    -- Same historical-snapshot idea as invoices.invoice_exchange_rate: the
    -- rate/currency in force the moment this cash movement happened, so a
    -- customer/supplier statement can show each line at the rate it actually
    -- occurred at instead of retroactively repricing old movements at
    -- today's rate.
    payment_exchange_rate REAL,
    payment_currency_code TEXT,
    payment_currency_symbol TEXT,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CHECK(NOT (customer_id IS NOT NULL AND supplier_id IS NOT NULL))
);

CREATE TABLE IF NOT EXISTS payment_allocations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    payment_id INTEGER NOT NULL REFERENCES payments(id) ON DELETE CASCADE,
    invoice_id INTEGER NOT NULL REFERENCES invoices(id) ON DELETE CASCADE,
    amount REAL NOT NULL CHECK(amount > 0),
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(payment_id, invoice_id)
);

CREATE TABLE IF NOT EXISTS vouchers (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    voucher_type TEXT NOT NULL CHECK(voucher_type IN ('receipt','payment')),
    customer_id INTEGER REFERENCES customers(id) ON DELETE RESTRICT,
    supplier_id INTEGER REFERENCES suppliers(id) ON DELETE RESTRICT,
    voucher_date TEXT NOT NULL,
    amount REAL NOT NULL CHECK(amount > 0),
    reference TEXT,
    notes TEXT,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CHECK((voucher_type='receipt' AND customer_id IS NOT NULL AND supplier_id IS NULL)
       OR (voucher_type='payment' AND supplier_id IS NOT NULL AND customer_id IS NULL))
);

CREATE TABLE IF NOT EXISTS inventory_movements (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    item_id INTEGER NOT NULL REFERENCES items(id) ON DELETE RESTRICT,
    invoice_id INTEGER REFERENCES invoices(id) ON DELETE SET NULL,
    movement_type TEXT NOT NULL CHECK(movement_type IN ('purchase','sale','adjustment')),
    quantity_delta REAL NOT NULL,
    unit_cost REAL NOT NULL DEFAULT 0,
    value_delta REAL NOT NULL DEFAULT 0,
    movement_date TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS ledger_entries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    entry_date TEXT NOT NULL,
    account_code TEXT NOT NULL,
    party_type TEXT CHECK(party_type IN ('customer','supplier') OR party_type IS NULL),
    party_id INTEGER,
    debit REAL NOT NULL DEFAULT 0 CHECK(debit >= 0),
    credit REAL NOT NULL DEFAULT 0 CHECK(credit >= 0),
    source_type TEXT NOT NULL,
    source_id INTEGER,
    description TEXT,
    -- Historical display rate (SYP per USD) captured when this posting was
    -- made, so every ledger-derived total can be shown in SYP at the rate it
    -- actually happened instead of today's rate. NULL = legacy/fallback.
    display_rate REAL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CHECK(NOT (debit > 0 AND credit > 0))
);

CREATE TABLE IF NOT EXISTS expense_categories (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL COLLATE NOCASE UNIQUE,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS expenses (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    expense_date TEXT NOT NULL,
    category TEXT,
    category_id INTEGER REFERENCES expense_categories(id) ON DELETE SET NULL,
    description TEXT NOT NULL,
    amount REAL NOT NULL CHECK(amount > 0),
    expense_exchange_rate REAL,
    expense_currency_code TEXT,
    reference TEXT,
    notes TEXT,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    receipt_image BLOB,  -- PHASE10 wave2 (B4): expense receipt photo (in-row, travels with backups)
    receipt_name TEXT
);

CREATE TABLE IF NOT EXISTS cashboxes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL COLLATE NOCASE,
    box_type TEXT NOT NULL DEFAULT 'نقدي',
    location TEXT,
    responsible TEXT,
    code TEXT,
    -- Opening-balance rate snapshot (the balance itself is a ledger posting).
    opening_exchange_rate REAL,
    opening_currency_code TEXT,
    is_default INTEGER NOT NULL DEFAULT 0 CHECK(is_default IN (0,1)),
    is_active INTEGER NOT NULL DEFAULT 1 CHECK(is_active IN (0,1)),
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    username TEXT NOT NULL COLLATE NOCASE UNIQUE,
    full_name TEXT NOT NULL,
    password_hash TEXT NOT NULL,
    password_salt TEXT NOT NULL,
    role TEXT NOT NULL,
    is_active INTEGER NOT NULL DEFAULT 1 CHECK(is_active IN (0,1)),
    failed_attempts INTEGER NOT NULL DEFAULT 0,
    locked_until TEXT,
    last_login_at TEXT,
    quick_auth_type TEXT,
    quick_auth_hash TEXT,
    quick_auth_salt TEXT,
    quick_auth_key_id TEXT,
    remember_token_hash TEXT,
    -- Per-user overrides on top of the role preset: {"grant":[],"revoke":[]}.
    -- NULL/empty means "inherit the role exactly" (all legacy accounts).
    permissions_json TEXT,
    must_change_password INTEGER NOT NULL DEFAULT 0 CHECK(must_change_password IN (0,1)),
    password_changed_at TEXT,
    last_seen_at TEXT,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS audit_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    action TEXT NOT NULL,
    entity_type TEXT NOT NULL,
    entity_id INTEGER,
    details TEXT,
    user_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
    username TEXT,
    -- Tamper-evident chain (phase 10): row_hash hashes this row's canonical
    -- payload plus prev_hash (the previous row's row_hash). Computed by the
    -- trg_audit_chain AFTER INSERT trigger, so every write path is covered.
    -- Rows written before this migration keep NULL hashes and act as the
    -- sealed chain root (see core/audit_chain.py).
    prev_hash TEXT,
    row_hash TEXT,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS license_state (
    id INTEGER PRIMARY KEY CHECK(id = 1),
    license_key TEXT,
    signed_token TEXT,
    device_id TEXT,
    activated_at TEXT,
    last_verified_at TEXT,
    expires_at TEXT
);

-- Smart notifications (schema 11): a log of alerts the rules engine in
-- NotificationService has already surfaced, kept only for dedupe/read-state.
-- The truth of *whether something is still true* (an invoice still unpaid,
-- an item still low) is always recomputed live from the real tables above --
-- this table never becomes a second source of truth for accounting/stock
-- data. `dedupe_key` normally embeds the day (e.g. 'low_stock:2026-08-29')
-- so a still-unresolved condition naturally re-surfaces once per day instead
-- of spamming, without needing a separate scheduler table. Per-rule
-- configuration (enabled/thresholds/quiet hours) intentionally lives in the
-- existing open-ended `settings` table instead of new columns/tables here --
-- same reasoning SettingsRepository already documents for branding fields.
CREATE TABLE IF NOT EXISTS notification_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    dedupe_key TEXT NOT NULL UNIQUE,
    rule_key TEXT NOT NULL,
    severity TEXT NOT NULL DEFAULT 'info' CHECK(severity IN ('info','warning','urgent')),
    title TEXT NOT NULL,
    body TEXT NOT NULL,
    entity_type TEXT,
    entity_id INTEGER,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    read_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_notification_log_created ON notification_log(created_at DESC);
CREATE INDEX IF NOT EXISTS idx_notification_log_unread ON notification_log(read_at) WHERE read_at IS NULL;

-- External notification delivery log (PHASE11 / schema 15): one row per
-- (dedupe_key, channel) so the external dispatch layer (see
-- services/external_notifications.py) never double-sends an alert the
-- internal engine already surfaced, and failures stay inspectable instead
-- of silent. Mirrors notification_log's dedupe convention.
CREATE TABLE IF NOT EXISTS notification_delivery_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    dedupe_key TEXT NOT NULL,
    channel TEXT NOT NULL,
    rule_key TEXT NOT NULL,
    severity TEXT NOT NULL DEFAULT 'info',
    title TEXT NOT NULL,
    body TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'failed' CHECK(status IN ('sent','failed')),
    attempts INTEGER NOT NULL DEFAULT 0,
    error TEXT,
    sent_at TEXT,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(dedupe_key, channel)
);

CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

-- Continuous-scan stocktake: a session is a walk-the-shelves counting run.
-- Lines accumulate locally (one row per item, counted_qty grows with every
-- scan) and nothing touches `inventory_movements`/`items` until the session
-- is explicitly committed -- see StocktakeService.commit for the write path.
CREATE TABLE IF NOT EXISTS stocktake_sessions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    status TEXT NOT NULL DEFAULT 'open' CHECK(status IN ('open','committed','discarded')),
    started_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    committed_at TEXT,
    notes TEXT
);

CREATE TABLE IF NOT EXISTS stocktake_lines (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id INTEGER NOT NULL REFERENCES stocktake_sessions(id) ON DELETE CASCADE,
    item_id INTEGER NOT NULL REFERENCES items(id) ON DELETE RESTRICT,
    counted_qty REAL NOT NULL DEFAULT 0,
    system_qty_snapshot REAL NOT NULL,
    scan_count INTEGER NOT NULL DEFAULT 0,
    last_scanned_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(session_id, item_id)
);

CREATE INDEX IF NOT EXISTS idx_stocktake_lines_session ON stocktake_lines(session_id);

CREATE INDEX IF NOT EXISTS idx_invoices_date ON invoices(invoice_date);
CREATE INDEX IF NOT EXISTS idx_invoices_customer ON invoices(customer_id);
CREATE INDEX IF NOT EXISTS idx_invoices_supplier ON invoices(supplier_id);
-- Per-type party grouping (outstanding balances / invoice counts).
CREATE INDEX IF NOT EXISTS idx_invoices_type_customer ON invoices(type, customer_id);
CREATE INDEX IF NOT EXISTS idx_invoices_type_supplier ON invoices(type, supplier_id);
CREATE INDEX IF NOT EXISTS idx_invoice_lines_invoice ON invoice_lines(invoice_id);
-- Without this, ItemRepository.list()'s per-row "has_activity" check
-- (EXISTS(SELECT 1 FROM invoice_lines WHERE item_id=...)) full-scans
-- invoice_lines once for EVERY item on screen -- items x invoice_lines
-- comparisons, which is the single biggest cause of the app slowing down
-- as sales history grows. This index turns each check into an instant
-- lookup instead.
CREATE INDEX IF NOT EXISTS idx_invoice_lines_item ON invoice_lines(item_id);
CREATE INDEX IF NOT EXISTS idx_items_category ON items(category_id);
-- The category/unit definitions screen shows a per-definition item count and
-- the unit picker filters by these columns. Without these indexes each
-- per-unit COUNT(*) full-scans items / item_units (x number of units).
CREATE INDEX IF NOT EXISTS idx_items_base_unit ON items(base_unit_id);
CREATE INDEX IF NOT EXISTS idx_item_units_unit ON item_units(unit_id);
CREATE INDEX IF NOT EXISTS idx_payments_invoice ON payments(invoice_id);
CREATE INDEX IF NOT EXISTS idx_payments_customer ON payments(customer_id, payment_date);
CREATE INDEX IF NOT EXISTS idx_payments_supplier ON payments(supplier_id, payment_date);
CREATE INDEX IF NOT EXISTS idx_payments_source ON payments(source_type, source_id);
CREATE INDEX IF NOT EXISTS idx_allocations_invoice ON payment_allocations(invoice_id);
CREATE INDEX IF NOT EXISTS idx_allocations_payment ON payment_allocations(payment_id);
CREATE INDEX IF NOT EXISTS idx_vouchers_date ON vouchers(voucher_date);
CREATE INDEX IF NOT EXISTS idx_inventory_item_date ON inventory_movements(item_id, movement_date);
CREATE INDEX IF NOT EXISTS idx_ledger_party ON ledger_entries(party_type, party_id, entry_date);
-- Reporting/statement lookups filter a party's balance by account code as
-- well, and cash/report scans run by account+date.
CREATE INDEX IF NOT EXISTS idx_ledger_party_account ON ledger_entries(party_type, party_id, account_code);
CREATE INDEX IF NOT EXISTS idx_ledger_account_date ON ledger_entries(account_code, entry_date);
-- Inventory movement reports aggregate per item over a date range.
CREATE INDEX IF NOT EXISTS idx_inventory_item_invoice ON inventory_movements(item_id, invoice_id, movement_date);
CREATE INDEX IF NOT EXISTS idx_expenses_date ON expenses(expense_date);
CREATE INDEX IF NOT EXISTS idx_users_username ON users(username);
CREATE INDEX IF NOT EXISTS idx_audit_created ON audit_log(created_at);
CREATE INDEX IF NOT EXISTS idx_audit_user ON audit_log(user_id, created_at);

-- Phase 10: single combined AFTER INSERT trigger that BOTH stamps the
-- acting user (legacy behavior of trg_audit_attach_actor) AND computes the
-- tamper-evident chain hashes, using NEW.* + COALESCE so the hash always
-- covers the FINAL stored values regardless of trigger firing order (SQLite
-- does not guarantee AFTER-trigger order, so splitting the two steps across
-- two triggers hashed the row before the actor was stamped and broke the
-- chain). nano_chain_hash is registered on every connection in
-- Database.connect() and delegates to core/audit_chain.compute_row_hash.
CREATE TRIGGER IF NOT EXISTS trg_audit_chain
AFTER INSERT ON audit_log
BEGIN
    UPDATE audit_log
       SET user_id = COALESCE(NEW.user_id, qeid_actor_id()),
           username = COALESCE(NEW.username, qeid_actor_username()),
           prev_hash = (SELECT row_hash FROM audit_log WHERE id < NEW.id ORDER BY id DESC LIMIT 1),
           row_hash = nano_chain_hash(
               NEW.action,
               NEW.entity_type,
               NEW.entity_id,
               NEW.details,
               COALESCE(NEW.user_id, qeid_actor_id()),
               COALESCE(NEW.username, qeid_actor_username()),
               NEW.created_at,
               (SELECT row_hash FROM audit_log WHERE id < NEW.id ORDER BY id DESC LIMIT 1)
           )
     WHERE id=NEW.id;
END;

-- Legacy actor-stamping trigger is folded into trg_audit_chain above.
DROP TRIGGER IF EXISTS trg_audit_attach_actor;
"""


def _nano_chain_hash(action, entity_type, entity_id, details, user_id, username, created_at, prev_hash) -> str:
    """SQLite-callable wrapper (registered on every connection) that computes
    the tamper-evident audit row hash -- delegating to audit_chain so the
    trigger and the verifier can never drift apart in how they hash."""
    from nano_offline.core import audit_chain

    return audit_chain.compute_row_hash(
        action=action,
        entity_type=entity_type,
        entity_id=entity_id,
        details=details,
        user_id=user_id,
        username=username,
        created_at=created_at,
        prev_hash=prev_hash,
    )


class ClosingConnection(sqlite3.Connection):
    """A connection that releases its file handle when its ``with`` block ends.

    ``with sqlite3.connect(...) as conn`` does NOT close -- it only commits --
    so every ``with db.connect()`` site in this codebase used to keep the
    database file locked until refcounting happened to reclaim the object.
    Invisible on Linux (unlink works on open files), fatal on Windows the
    moment file surgery follows (``WinError 32`` in test teardown and in
    backup restore). Subclassing keeps ``isinstance``/``backup()``/pragmas
    identical; the only change is deterministic close on context exit.
    """


    def __exit__(self, *exc: object) -> bool:
        try:
            return super().__exit__(*exc)  # type: ignore[arg-type]
        finally:
            self.close()


class Database:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # The audit trigger stamps the "acting user" through these SQLite
        # functions. Stored per-thread (not on the instance) so a LAN API
        # server handling several clients concurrently can never attribute one
        # user's write to another: each server worker sets its own actor.
        self._actor = threading.local()
        # Set by initialize(): the search-index tokenizer when FTS5/trigram is
        # available and the index is live; None means "use the LIKE fallback".
        # Repositories read it when choosing a search path.
        self.fts_tokenizer: str | None = None

    def connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=5.0, factory=ClosingConnection)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA synchronous = NORMAL")
        conn.execute("PRAGMA busy_timeout = 5000")
        # Perf: give SQLite a bigger page cache (~20MB, negative = KB) and do
        # sorting/temp tables in RAM instead of on disk -- both cheap on a
        # phone and noticeably faster once tables have thousands of rows.
        conn.execute("PRAGMA cache_size = -20000")
        conn.execute("PRAGMA temp_store = MEMORY")
        conn.create_function("qeid_actor_id", 0, lambda: getattr(self._actor, "user_id", None))
        conn.create_function("qeid_actor_username", 0, lambda: getattr(self._actor, "username", None))
        conn.create_function("nano_chain_hash", 8, _nano_chain_hash)
        return conn

    def initialize(self) -> None:
        with self.connect() as conn:
            # Existing databases need column migrations before the full schema
            # can safely create indexes that reference phase-3 columns.
            self._pre_schema_migrate(conn)
            conn.executescript(SCHEMA_SQL)
            self._migrate(conn)
            self._migrate_cashboxes(conn)
            self._ensure_ledger_display_rate(conn)
            self.fts_tokenizer = search_index.ensure(conn)
            conn.execute(
                "INSERT INTO schema_meta(key,value) VALUES('schema_version',?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (str(SCHEMA_VERSION),),
            )
            conn.execute("INSERT OR IGNORE INTO settings(key,value) VALUES('currency','USD')")
            conn.execute(
                "INSERT OR IGNORE INTO settings(key,value) VALUES('exchange_rate_syp_per_usd','13500')"
            )
            conn.execute(
                "INSERT OR IGNORE INTO settings(key,value) VALUES('display_currency_symbol','ل.س')"
            )
            conn.execute(
                "INSERT OR IGNORE INTO settings(key,value) VALUES('display_currency_symbol_usd','$')"
            )
            conn.execute(
                "INSERT OR IGNORE INTO settings(key,value) VALUES('display_currency_code','SYP')"
            )
            conn.execute(
                "INSERT OR IGNORE INTO settings(key,value) VALUES('company_name',?)",
                (branding.DEFAULT_COMPANY_NAME,),
            )
            conn.execute(
                "INSERT OR IGNORE INTO settings(key,value) VALUES('company_logo',?)",
                (default_brand.DEFAULT_COMPANY_LOGO,),
            )
            conn.execute("INSERT OR IGNORE INTO settings(key,value) VALUES('payment_allocation_mode','oldest')")
            conn.commit()

    def _migrate_cashboxes(self, conn: sqlite3.Connection) -> None:
        """Schema 28: multiple cash boxes, tagging cash ledger rows by box."""
        for table, column in (
            ("ledger_entries", "cashbox_id"),
            ("payments", "cashbox_id"),
            ("expenses", "cashbox_id"),
            ("invoices", "cashbox_id"),
        ):
            if self._table_exists(conn, table) and not self._has_column(conn, table, column):
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} INTEGER")
        row = conn.execute(
            "SELECT id FROM cashboxes WHERE is_default=1 ORDER BY id LIMIT 1"
        ).fetchone()
        if row is None:
            cur = conn.execute(
                "INSERT INTO cashboxes(name,box_type,is_default,is_active)"
                " VALUES('الصندوق الرئيسي','نقدي',1,1)"
            )
            default_id = int(cur.lastrowid)
        else:
            default_id = int(row["id"])
        conn.execute(
            "UPDATE ledger_entries SET cashbox_id=? WHERE account_code='CASH' AND cashbox_id IS NULL",
            (default_id,),
        )
        conn.execute("UPDATE payments SET cashbox_id=? WHERE cashbox_id IS NULL", (default_id,))
        if self._table_exists(conn, "expenses"):
            conn.execute("UPDATE expenses SET cashbox_id=? WHERE cashbox_id IS NULL", (default_id,))
        conn.commit()

    @staticmethod
    def _table_exists(conn: sqlite3.Connection, table: str) -> bool:
        return conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
        ).fetchone() is not None

    @staticmethod
    def _has_column(conn: sqlite3.Connection, table: str, column: str) -> bool:
        if not Database._table_exists(conn, table):
            return False
        return any(str(r[1]) == column for r in conn.execute(f"PRAGMA table_info({table})").fetchall())

    _LEDGER_RATE_CASE = """
        CASE {ref}.source_type
          WHEN 'invoice' THEN (SELECT invoice_exchange_rate FROM invoices WHERE invoices.id={ref}.source_id)
          WHEN 'payment' THEN (SELECT CASE WHEN UPPER(COALESCE(payment_currency_code,''))='SYP'
                                           THEN payment_exchange_rate ELSE NULL END
                                 FROM payments WHERE payments.id={ref}.source_id)
          WHEN 'cashbox_open' THEN (SELECT opening_exchange_rate FROM cashboxes WHERE cashboxes.id={ref}.source_id)
          WHEN 'expense' THEN (SELECT expense_exchange_rate FROM expenses WHERE expenses.id={ref}.source_id)
          WHEN 'opening' THEN (SELECT CASE {ref}.party_type
                                         WHEN 'customer' THEN (SELECT opening_exchange_rate FROM customers WHERE customers.id={ref}.party_id)
                                         WHEN 'supplier' THEN (SELECT opening_exchange_rate FROM suppliers WHERE suppliers.id={ref}.party_id)
                                       END)
          ELSE NULL
        END
    """

    def _ensure_ledger_display_rate(self, conn: sqlite3.Connection) -> None:
        """Add ledger_entries.display_rate, backfill it, and keep it stamped.

        A trigger stamps the historical SYP-per-USD rate on every new posting
        from its source snapshot (invoice/payment/cashbox/party opening), so
        ledger-derived totals never revalue when the global rate changes.
        """
        if not self._table_exists(conn, "ledger_entries"):
            return
        if not self._has_column(conn, "ledger_entries", "display_rate"):
            conn.execute("ALTER TABLE ledger_entries ADD COLUMN display_rate REAL")
            case = self._LEDGER_RATE_CASE.format(ref="ledger_entries")
            conn.execute(
                f"""UPDATE ledger_entries SET display_rate = COALESCE(
                        NULLIF({case}, 0),
                        (SELECT CAST(value AS REAL) FROM settings WHERE key='exchange_rate_syp_per_usd'),
                        1.0)
                    WHERE display_rate IS NULL""",
            )
        # (Re)create the stamping trigger -- idempotent.
        new_case = self._LEDGER_RATE_CASE.format(ref="NEW")
        conn.execute("DROP TRIGGER IF EXISTS ledger_stamp_display_rate")
        conn.execute(
            f"""CREATE TRIGGER ledger_stamp_display_rate
                AFTER INSERT ON ledger_entries
                FOR EACH ROW WHEN NEW.display_rate IS NULL
                BEGIN
                  UPDATE ledger_entries SET display_rate = COALESCE(
                      NULLIF({new_case}, 0),
                      (SELECT CAST(value AS REAL) FROM settings WHERE key='exchange_rate_syp_per_usd'),
                      1.0)
                  WHERE ledger_entries.id = NEW.id;
                END""",
        )

    def _pre_schema_migrate(self, conn: sqlite3.Connection) -> None:
        """Add columns needed by phase-3 indexes before SCHEMA_SQL runs."""
        if self._table_exists(conn, "invoices") and not self._has_column(conn, "invoices", "initial_paid_amount"):
            conn.execute("ALTER TABLE invoices ADD COLUMN initial_paid_amount REAL NOT NULL DEFAULT 0")
            conn.execute("UPDATE invoices SET initial_paid_amount=paid_amount")

        # Schema 16: remember the oversell permission that applied when each
        # sale was saved. Existing invoices stay strict (0), which preserves
        # their previous rebuild behavior exactly.
        if self._table_exists(conn, "invoices") and not self._has_column(conn, "invoices", "allow_negative_stock"):
            conn.execute("ALTER TABLE invoices ADD COLUMN allow_negative_stock INTEGER NOT NULL DEFAULT 0")

        # Schema 8: snapshot the display currency/rate onto each invoice so
        # printed documents reflect the rate that was actually in force when
        # the invoice was issued. Invoices created before this migration have
        # no true historical rate on file, so they are backfilled with
        # whichever rate/currency is configured *now* -- identical to what
        # they already displayed everywhere else before this change, and far
        # better than leaving the printed rate blank.
        if self._table_exists(conn, "invoices") and not self._has_column(conn, "invoices", "invoice_exchange_rate"):
            conn.execute("ALTER TABLE invoices ADD COLUMN invoice_exchange_rate REAL")
            conn.execute("ALTER TABLE invoices ADD COLUMN invoice_currency_code TEXT")
            conn.execute("ALTER TABLE invoices ADD COLUMN invoice_currency_symbol TEXT")
            if self._table_exists(conn, "settings"):
                settings = {
                    str(r["key"]): str(r["value"])
                    for r in conn.execute("SELECT key,value FROM settings").fetchall()
                }
            else:
                settings = {}
            from nano_offline.core import currency as _currency

            rate = _currency.get_effective_rate(settings)
            code = _currency.get_display_currency(settings)
            symbol = _currency.get_display_symbol(settings)
            conn.execute(
                "UPDATE invoices SET invoice_exchange_rate=?, invoice_currency_code=?, invoice_currency_symbol=? "
                "WHERE invoice_exchange_rate IS NULL",
                (rate, code, symbol),
            )

        # Schema 17: freeze the invoice's print choices. Existing rows are
        # backfilled with today's settings, which is exactly what they were
        # already showing before this migration; new invoices snapshot at
        # creation and keep that snapshot on later edits.
        if self._table_exists(conn, "invoices") and not self._has_column(conn, "invoices", "print_options"):
            conn.execute("ALTER TABLE invoices ADD COLUMN print_options TEXT")
            from nano_offline.core import invoice_settings as _invoice_settings

            if self._table_exists(conn, "settings"):
                settings = {
                    str(r["key"]): str(r["value"])
                    for r in conn.execute("SELECT key,value FROM settings").fetchall()
                }
            else:
                settings = {}
            snapshot = _invoice_settings.encode_print_snapshot(
                _invoice_settings.print_snapshot_from_settings(settings)
            )
            conn.execute(
                "UPDATE invoices SET print_options=? WHERE print_options IS NULL",
                (snapshot,),
            )

        # Schema 9: same snapshot on `payments`, so a customer/supplier
        # statement can show every cash movement at the rate that applied
        # when it happened, not just invoices. `invoice_initial` rows are
        # regenerated from their invoice on every rebuild (see
        # AccountingRebuilder._sync_initial_invoice_payments) and inherit the
        # invoice's own rate there, so this backfill only needs to cover
        # existing `voucher`/`legacy` rows already on disk.
        if self._table_exists(conn, "payments") and not self._has_column(conn, "payments", "payment_exchange_rate"):
            conn.execute("ALTER TABLE payments ADD COLUMN payment_exchange_rate REAL")
            conn.execute("ALTER TABLE payments ADD COLUMN payment_currency_code TEXT")
            conn.execute("ALTER TABLE payments ADD COLUMN payment_currency_symbol TEXT")
            if self._table_exists(conn, "settings"):
                settings = {
                    str(r["key"]): str(r["value"])
                    for r in conn.execute("SELECT key,value FROM settings").fetchall()
                }
            else:
                settings = {}
            from nano_offline.core import currency as _currency

            rate = _currency.get_effective_rate(settings)
            code = _currency.get_display_currency(settings)
            symbol = _currency.get_display_symbol(settings)
            conn.execute(
                "UPDATE payments SET payment_exchange_rate=?, payment_currency_code=?, payment_currency_symbol=? "
                "WHERE payment_exchange_rate IS NULL",
                (rate, code, symbol),
            )

        if self._table_exists(conn, "payments"):
            if not self._has_column(conn, "payments", "reference"):
                conn.execute("ALTER TABLE payments ADD COLUMN reference TEXT")
            if not self._has_column(conn, "payments", "source_type"):
                conn.execute("ALTER TABLE payments ADD COLUMN source_type TEXT NOT NULL DEFAULT 'legacy'")
            if not self._has_column(conn, "payments", "source_id"):
                conn.execute("ALTER TABLE payments ADD COLUMN source_id INTEGER")

        if self._table_exists(conn, "audit_log"):
            if not self._has_column(conn, "audit_log", "user_id"):
                conn.execute("ALTER TABLE audit_log ADD COLUMN user_id INTEGER REFERENCES users(id) ON DELETE SET NULL")
            if not self._has_column(conn, "audit_log", "username"):
                conn.execute("ALTER TABLE audit_log ADD COLUMN username TEXT")
            # Phase 10: tamper-evident chain columns. Non-destructive; legacy
            # rows keep NULL hashes and become the sealed chain root.
            if not self._has_column(conn, "audit_log", "prev_hash"):
                conn.execute("ALTER TABLE audit_log ADD COLUMN prev_hash TEXT")
            if not self._has_column(conn, "audit_log", "row_hash"):
                conn.execute("ALTER TABLE audit_log ADD COLUMN row_hash TEXT")

        if self._table_exists(conn, "users"):
            for column in ("quick_auth_type", "quick_auth_hash", "quick_auth_salt", "quick_auth_key_id", "remember_token_hash"):
                if not self._has_column(conn, "users", column):
                    conn.execute(f"ALTER TABLE users ADD COLUMN {column} TEXT")
            # Schema 27: per-user permission overrides + forced password change.
            if not self._has_column(conn, "users", "permissions_json"):
                conn.execute("ALTER TABLE users ADD COLUMN permissions_json TEXT")
            if not self._has_column(conn, "users", "must_change_password"):
                conn.execute("ALTER TABLE users ADD COLUMN must_change_password INTEGER NOT NULL DEFAULT 0")
            if not self._has_column(conn, "users", "password_changed_at"):
                conn.execute("ALTER TABLE users ADD COLUMN password_changed_at TEXT")
            if not self._has_column(conn, "users", "last_seen_at"):
                conn.execute("ALTER TABLE users ADD COLUMN last_seen_at TEXT")
            # Schema 27 also adds the fifth role (warehouse). Older databases
            # carry a hard CHECK that only lists the original four, so the
            # table has to be rebuilt once to drop it.
            users_sql_row = conn.execute(
                "SELECT sql FROM sqlite_master WHERE type='table' AND name='users'"
            ).fetchone()
            if users_sql_row and "CHECK(role IN" in str(users_sql_row[0] or ""):
                self._rebuild_users_table(conn)

        if self._table_exists(conn, "items") and not self._has_column(conn, "items", "barcode"):
            # Must happen here (pre-schema), not in _migrate(), because
            # SCHEMA_SQL's CREATE UNIQUE INDEX on items(barcode) runs right
            # after this and would fail against an old database that doesn't
            # have the column yet.
            conn.execute("ALTER TABLE items ADD COLUMN barcode TEXT")

        # Schema 18: composite/assembly flag. Existing items are plain
        # (non-composite) stock/service items.
        if self._table_exists(conn, "items") and not self._has_column(conn, "items", "is_composite"):
            conn.execute("ALTER TABLE items ADD COLUMN is_composite INTEGER NOT NULL DEFAULT 0")

        if self._table_exists(conn, "expenses"):
            if not self._has_column(conn, "expenses", "category_id"):
                conn.execute("ALTER TABLE expenses ADD COLUMN category_id INTEGER REFERENCES expense_categories(id) ON DELETE SET NULL")
            if not self._has_column(conn, "expenses", "reference"):
                conn.execute("ALTER TABLE expenses ADD COLUMN reference TEXT")
            if not self._has_column(conn, "expenses", "notes"):
                conn.execute("ALTER TABLE expenses ADD COLUMN notes TEXT")
            if not self._has_column(conn, "expenses", "updated_at"):
                conn.execute("ALTER TABLE expenses ADD COLUMN updated_at TEXT")
                conn.execute("UPDATE expenses SET updated_at=created_at WHERE updated_at IS NULL")
            # PHASE10 wave2 (B4): receipt photo captured with the system camera; stored
            # as a downscaled JPEG BLOB directly in the row (so it travels with the
            # existing encrypted/plain backups, which bundle this database) plus a
            # human-readable original filename for the UI.
            if not self._has_column(conn, "expenses", "receipt_image"):
                conn.execute("ALTER TABLE expenses ADD COLUMN receipt_image BLOB")
            if not self._has_column(conn, "expenses", "receipt_name"):
                conn.execute("ALTER TABLE expenses ADD COLUMN receipt_name TEXT")

    @staticmethod
    def _users_table_ddl(table: str) -> str:
        return f"""
        CREATE TABLE {table} (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            username TEXT NOT NULL COLLATE NOCASE UNIQUE,
            full_name TEXT NOT NULL,
            password_hash TEXT NOT NULL,
            password_salt TEXT NOT NULL,
            role TEXT NOT NULL,
            is_active INTEGER NOT NULL DEFAULT 1 CHECK(is_active IN (0,1)),
            failed_attempts INTEGER NOT NULL DEFAULT 0,
            locked_until TEXT,
            last_login_at TEXT,
            quick_auth_type TEXT,
            quick_auth_hash TEXT,
            quick_auth_salt TEXT,
            quick_auth_key_id TEXT,
            remember_token_hash TEXT,
            permissions_json TEXT,
            must_change_password INTEGER NOT NULL DEFAULT 0 CHECK(must_change_password IN (0,1)),
            password_changed_at TEXT,
            last_seen_at TEXT,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
        """

    def _rebuild_users_table(self, conn: sqlite3.Connection) -> None:
        """One-off rebuild that drops the legacy four-role CHECK constraint.

        SQLite cannot ALTER a CHECK, so the table is recreated with the exact
        same columns/ids and ``audit_log``'s foreign key keeps pointing at the
        restored ``users`` table. A fresh temporary name is used (never
        renaming ``users`` itself) so SQLite cannot rewrite the FK in
        ``audit_log`` to point at the temporary table.
        """
        if conn.in_transaction:
            conn.commit()
        conn.execute("PRAGMA foreign_keys = OFF")
        try:
            old_columns = {str(r[1]) for r in conn.execute("PRAGMA table_info(users)")}
            target = [
                "id", "username", "full_name", "password_hash", "password_salt", "role",
                "is_active", "failed_attempts", "locked_until", "last_login_at",
                "quick_auth_type", "quick_auth_hash", "quick_auth_salt", "quick_auth_key_id",
                "remember_token_hash", "permissions_json", "must_change_password",
                "password_changed_at", "last_seen_at", "created_at", "updated_at",
            ]
            common = [column for column in target if column in old_columns]
            columns = ",".join(common)
            conn.execute("DROP TABLE IF EXISTS users_new")
            conn.execute(self._users_table_ddl("users_new"))
            conn.execute(f"INSERT INTO users_new({columns}) SELECT {columns} FROM users")
            conn.execute("DROP TABLE users")
            conn.execute("ALTER TABLE users_new RENAME TO users")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_users_username ON users(username)")
            conn.commit()
        finally:
            conn.execute("PRAGMA foreign_keys = ON")

    def _migrate(self, conn: sqlite3.Connection) -> None:
        """Non-destructive migrations from phases 1 and 2."""
        # Schema 19: print-station columns. Runs after SCHEMA_SQL so the
        # `sections` table already exists for the REFERENCES clause.
        if self._table_exists(conn, "categories") and not self._has_column(conn, "categories", "section_id"):
            conn.execute("ALTER TABLE categories ADD COLUMN section_id INTEGER REFERENCES sections(id) ON DELETE SET NULL")
        if self._table_exists(conn, "items") and not self._has_column(conn, "items", "section_id"):
            conn.execute("ALTER TABLE items ADD COLUMN section_id INTEGER REFERENCES sections(id) ON DELETE SET NULL")

        # Schema 20: per-line kitchen send marker for incremental station prints.
        if self._table_exists(conn, "invoice_lines") and not self._has_column(conn, "invoice_lines", "printed_at"):
            conn.execute("ALTER TABLE invoice_lines ADD COLUMN printed_at TEXT")

        # Schema 21: per-section fallback printer.
        if self._table_exists(conn, "sections") and not self._has_column(conn, "sections", "fallback_section_id"):
            conn.execute("ALTER TABLE sections ADD COLUMN fallback_section_id INTEGER REFERENCES sections(id) ON DELETE SET NULL")

        # Schema 22: kitchen "ready" marker per line.
        if self._table_exists(conn, "invoice_lines") and not self._has_column(conn, "invoice_lines", "kitchen_ready_at"):
            conn.execute("ALTER TABLE invoice_lines ADD COLUMN kitchen_ready_at TEXT")

        # Schema 24: system party flag (hidden from customer lists/pickers).
        if self._table_exists(conn, "customers") and not self._has_column(conn, "customers", "is_system"):
            conn.execute("ALTER TABLE customers ADD COLUMN is_system INTEGER NOT NULL DEFAULT 0")

        # Schema 25: per-section system-printer support.
        if self._table_exists(conn, "sections") and not self._has_column(conn, "sections", "printer_type"):
            conn.execute("ALTER TABLE sections ADD COLUMN printer_type TEXT NOT NULL DEFAULT 'network'")
        if self._table_exists(conn, "sections") and not self._has_column(conn, "sections", "printer_name"):
            conn.execute("ALTER TABLE sections ADD COLUMN printer_name TEXT")

        # Schema 26: party opening balances + currency + credit limit + notes.
        for _party_table in ("customers", "suppliers"):
            if not self._table_exists(conn, _party_table):
                continue
            if not self._has_column(conn, _party_table, "opening_balance"):
                conn.execute(f"ALTER TABLE {_party_table} ADD COLUMN opening_balance REAL NOT NULL DEFAULT 0")
            if not self._has_column(conn, _party_table, "opening_balance_date"):
                conn.execute(f"ALTER TABLE {_party_table} ADD COLUMN opening_balance_date TEXT")
            if not self._has_column(conn, _party_table, "opening_exchange_rate"):
                conn.execute(f"ALTER TABLE {_party_table} ADD COLUMN opening_exchange_rate REAL")
            if not self._has_column(conn, _party_table, "opening_currency_code"):
                conn.execute(f"ALTER TABLE {_party_table} ADD COLUMN opening_currency_code TEXT")
            if not self._has_column(conn, _party_table, "currency"):
                conn.execute(f"ALTER TABLE {_party_table} ADD COLUMN currency TEXT NOT NULL DEFAULT ''")
            if not self._has_column(conn, _party_table, "credit_limit"):
                conn.execute(f"ALTER TABLE {_party_table} ADD COLUMN credit_limit REAL NOT NULL DEFAULT 0")
            if not self._has_column(conn, _party_table, "notes"):
                conn.execute(f"ALTER TABLE {_party_table} ADD COLUMN notes TEXT")

        if self._table_exists(conn, "expenses"):
            if not self._has_column(conn, "expenses", "expense_exchange_rate"):
                conn.execute("ALTER TABLE expenses ADD COLUMN expense_exchange_rate REAL")
            if not self._has_column(conn, "expenses", "expense_currency_code"):
                conn.execute("ALTER TABLE expenses ADD COLUMN expense_currency_code TEXT")

        if self._table_exists(conn, "cashboxes"):
            if not self._has_column(conn, "cashboxes", "opening_exchange_rate"):
                conn.execute("ALTER TABLE cashboxes ADD COLUMN opening_exchange_rate REAL")
            if not self._has_column(conn, "cashboxes", "opening_currency_code"):
                conn.execute("ALTER TABLE cashboxes ADD COLUMN opening_currency_code TEXT")

        added_opening_qty = False
        added_opening_cost = False
        if not self._has_column(conn, "items", "opening_quantity"):
            conn.execute("ALTER TABLE items ADD COLUMN opening_quantity REAL NOT NULL DEFAULT 0")
            added_opening_qty = True
        if not self._has_column(conn, "items", "opening_unit_cost"):
            conn.execute("ALTER TABLE items ADD COLUMN opening_unit_cost REAL NOT NULL DEFAULT 0")
            added_opening_cost = True

        if added_opening_qty or added_opening_cost:
            for item in conn.execute("SELECT id,purchase_price FROM items").fetchall():
                opening = conn.execute(
                    """SELECT COALESCE(SUM(quantity_delta),0) AS qty, COALESCE(SUM(value_delta),0) AS value
                       FROM inventory_movements
                       WHERE item_id=? AND invoice_id IS NULL AND movement_type='adjustment'""",
                    (item["id"],),
                ).fetchone()
                qty = float(opening["qty"] or 0)
                value = float(opening["value"] or 0)
                unit_cost = value / qty if abs(qty) > 1e-9 else 0.0
                conn.execute(
                    "UPDATE items SET opening_quantity=?,opening_unit_cost=? WHERE id=?",
                    (qty, unit_cost, item["id"]),
                )

        # Optional per-unit selling price override (added in v0.9.5).
        if self._table_exists(conn, "item_units") and not self._has_column(conn, "item_units", "selling_price"):
            conn.execute("ALTER TABLE item_units ADD COLUMN selling_price REAL")
        # Optional per-unit purchase price override (added in v0.9.6).
        if self._table_exists(conn, "item_units") and not self._has_column(conn, "item_units", "purchase_price"):
            conn.execute("ALTER TABLE item_units ADD COLUMN purchase_price REAL")

        # Phase-2 invoice-linked payment rows were derived and can be safely
        # regenerated from invoices.initial_paid_amount by AccountingRebuilder.
        if self._table_exists(conn, "payments"):
            conn.execute(
                "DELETE FROM payments WHERE invoice_id IS NOT NULL AND source_type='legacy'"
            )

        # Phase 7: existing service sale lines had zero COGS. Snapshot the
        # current configured service purchase_price exactly once during the
        # schema-4 -> schema-5 upgrade; new invoices snapshot cost at creation.
        old_version_row = conn.execute("SELECT value FROM schema_meta WHERE key='schema_version'").fetchone()
        old_version = int(old_version_row[0]) if old_version_row else 0
        if old_version < 5 and self._table_exists(conn, "invoice_lines") and self._table_exists(conn, "items"):
            conn.execute(
                """UPDATE invoice_lines
                   SET unit_cost=(SELECT COALESCE(i.purchase_price,0) * invoice_lines.conversion_factor
                                  FROM items i WHERE i.id=invoice_lines.item_id),
                       cost_amount=(SELECT COALESCE(i.purchase_price,0) * invoice_lines.conversion_factor * invoice_lines.quantity
                                    FROM items i WHERE i.id=invoice_lines.item_id)
                   WHERE invoice_id IN (SELECT id FROM invoices WHERE type='sale')
                     AND item_id IN (SELECT id FROM items WHERE item_type='خدمة')
                     AND ABS(COALESCE(cost_amount,0)) < 1e-9"""
            )

        # Preserve old text expense categories while normalizing new records.
        if self._table_exists(conn, "expenses"):
            names = [
                str(r[0]).strip()
                for r in conn.execute(
                    "SELECT DISTINCT category FROM expenses WHERE category IS NOT NULL AND TRIM(category)<>''"
                ).fetchall()
            ]
            for name in names:
                conn.execute("INSERT OR IGNORE INTO expense_categories(name) VALUES(?)", (name,))
            conn.execute(
                """UPDATE expenses
                   SET category_id=(SELECT ec.id FROM expense_categories ec WHERE ec.name=expenses.category)
                   WHERE category_id IS NULL AND category IS NOT NULL AND TRIM(category)<>''"""
            )

    def set_actor(self, user_id: int | None, username: str | None) -> None:
        self._actor.user_id = int(user_id) if user_id is not None else None
        self._actor.username = (username or "").strip() or None

    def actor(self) -> tuple[int | None, str | None]:
        return getattr(self._actor, "user_id", None), getattr(self._actor, "username", None)

    def checkpoint(self) -> None:
        with self.connect() as conn:
            conn.execute("PRAGMA wal_checkpoint(FULL)")

    @contextlib.contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        conn = self.connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def integrity_check(self) -> str:
        with self.connect() as conn:
            return str(conn.execute("PRAGMA integrity_check").fetchone()[0])

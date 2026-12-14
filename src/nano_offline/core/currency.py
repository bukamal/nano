"""Dual-currency support: values are always *stored* in USD; the UI, the
printed invoices/receipts and every report *display* the equivalent amount
in whichever currency the user has chosen to see -- Syrian pounds (SYP,
the default) or US dollars (USD).

Nothing about the database schema changes -- every numeric money column
(``selling_price``, ``unit_price``, ``amount`` ...) keeps holding a plain
USD float exactly as before. This module is the single place that knows
how to turn a stored USD number into the figure a user should see (and
back again when a user *types* a figure into a form), for whichever
display currency is currently selected.

Both the exchange rate (how many SYP equal one USD, e.g. ``13500``) and
the *chosen display currency* live in the open-ended ``settings``
key/value table like every other branding/config value, under
:data:`EXCHANGE_RATE_KEY` and :data:`DISPLAY_CURRENCY_KEY` respectively,
so either can be changed from the admin screen without a schema migration
and takes effect immediately everywhere.

When the display currency is SYP, amounts are multiplied by the exchange
rate exactly as before. When it is USD, the display currency *is* the
stored currency, so conversion is the identity (rate=1). Formatting is
value-aware: whole SYP figures stay clean ("13,500") while a small rate
that produces fractional pounds ("0.35") keeps the meaningful decimals
instead of rounding to zero. USD always shows two decimals.
"""

from __future__ import annotations

from decimal import ROUND_HALF_UP, Decimal

from nano_offline.core import precision_settings

STORED_CURRENCY_CODE = "USD"
DISPLAY_CURRENCY_CODE = "SYP"  # kept for backward compatibility; prefer get_display_currency()

DISPLAY_CURRENCY_SYP = "SYP"
DISPLAY_CURRENCY_USD = "USD"
SUPPORTED_DISPLAY_CURRENCIES = (DISPLAY_CURRENCY_SYP, DISPLAY_CURRENCY_USD)
DEFAULT_DISPLAY_CURRENCY = DISPLAY_CURRENCY_SYP

DEFAULT_DISPLAY_SYMBOL = "ل.س"
DEFAULT_USD_DISPLAY_SYMBOL = "$"
_DEFAULT_SYMBOL_BY_CURRENCY = {
    DISPLAY_CURRENCY_SYP: DEFAULT_DISPLAY_SYMBOL,
    DISPLAY_CURRENCY_USD: DEFAULT_USD_DISPLAY_SYMBOL,
}
_DEFAULT_DECIMALS_BY_CURRENCY = {
    # Arithmetic/rounding keeps cents for SYP too; the display helpers below
    # still trim trailing zeros so a whole-pound figure reads "13,500", not
    # "13,500.00". This matters when the configured rate makes prices
    # fractional (e.g. rate 1.5 -> a 0.35 ل.س price must not round to 0).
    DISPLAY_CURRENCY_SYP: 2,
    DISPLAY_CURRENCY_USD: 2,
}

EXCHANGE_RATE_KEY = "exchange_rate_syp_per_usd"
DISPLAY_SYMBOL_KEY = "display_currency_symbol"
USD_DISPLAY_SYMBOL_KEY = "display_currency_symbol_usd"
DISPLAY_CURRENCY_KEY = "display_currency_code"
_SYMBOL_KEY_BY_CURRENCY = {
    DISPLAY_CURRENCY_SYP: DISPLAY_SYMBOL_KEY,
    DISPLAY_CURRENCY_USD: USD_DISPLAY_SYMBOL_KEY,
}

DEFAULT_EXCHANGE_RATE = 13500.0


def get_display_currency(settings) -> str:
    """Return which currency amounts should be *displayed* in: ``"SYP"`` or ``"USD"``.

    Falls back to :data:`DEFAULT_DISPLAY_CURRENCY` (SYP) for a fresh database,
    a missing/blank setting, or any unrecognised value -- so old databases
    that predate this setting keep behaving exactly as before.
    """
    raw = settings.get(DISPLAY_CURRENCY_KEY, "") if settings is not None else ""
    code = str(raw or "").strip().upper()
    return code if code in SUPPORTED_DISPLAY_CURRENCIES else DEFAULT_DISPLAY_CURRENCY


def get_exchange_rate(settings) -> float:
    """Return how many SYP equal 1 USD right now (falls back to the default).

    This is the *configured* SYP rate regardless of which currency is
    currently displayed -- it stays remembered/editable even while USD
    display is active, so switching back to SYP display doesn't lose it.
    Use :func:`get_effective_rate` for actual conversions.
    """
    raw = settings.get(EXCHANGE_RATE_KEY, "") if settings is not None else ""
    try:
        rate = float(raw)
    except (TypeError, ValueError):
        return DEFAULT_EXCHANGE_RATE
    return rate if rate > 0 else DEFAULT_EXCHANGE_RATE


def get_effective_rate(settings) -> float:
    """Return the rate that should actually be used to convert stored USD
    into the *currently displayed* currency.

    ``1.0`` when the display currency is USD (display == stored, no
    conversion), otherwise the configured SYP-per-USD rate.
    """
    if get_display_currency(settings) == DISPLAY_CURRENCY_USD:
        return 1.0
    return get_exchange_rate(settings)


# --------------------------------------------------------------------------- #
# Single-source-of-truth writers + change notification
# --------------------------------------------------------------------------- #
#: Listeners called with no arguments whenever the display currency or the
#: exchange rate changes. Surfaces (status bar, home board, grids) subscribe so
#: every place that shows money stays in step without each re-reading settings
#: at a different time.
_change_listeners = []


def on_change(listener) -> None:
    if listener not in _change_listeners:
        _change_listeners.append(listener)


def off_change(listener) -> None:
    try:
        _change_listeners.remove(listener)
    except ValueError:
        pass


def _notify_change() -> None:
    for listener in list(_change_listeners):
        try:
            listener()
        except Exception:
            pass


def set_display_currency(settings, code: str) -> str:
    """Persist the display currency and notify every subscriber."""
    normalized = str(code or "").strip().upper()
    if normalized not in SUPPORTED_DISPLAY_CURRENCIES:
        normalized = DEFAULT_DISPLAY_CURRENCY
    if settings is not None:
        settings.set(DISPLAY_CURRENCY_KEY, normalized)
    _notify_change()
    return normalized


def set_exchange_rate(settings, rate) -> float:
    """Persist the SYP-per-USD rate and notify every subscriber."""
    try:
        value = float(rate or 0)
    except (TypeError, ValueError):
        value = 0.0
    if value <= 0:
        raise ValueError("سعر الصرف يجب أن يكون رقمًا أكبر من صفر")
    if settings is not None:
        settings.set(EXCHANGE_RATE_KEY, str(value))
    _notify_change()
    return value


def invoice_settings(invoice: dict | None, settings=None):
    """Return a settings view pinned to an invoice's currency snapshot.

    Invoice rows store the exchange rate and display symbol that were in
    effect when they were created (``invoice_exchange_rate`` /
    ``invoice_currency_code`` / ``invoice_currency_symbol``). Payment and
    detail screens for that invoice must keep using those values -- not
    today's display currency -- otherwise switching the display currency
    later would make a historical SYP invoice show a dollar-sized amount
    in its payment field.

    Falls back to ``settings`` for invoices created before the snapshot
    columns existed (or with an invalid/zero rate).
    """
    if not invoice:
        return settings
    try:
        rate = float(invoice.get("invoice_exchange_rate") or 0)
    except (TypeError, ValueError):
        rate = 0.0
    code = str(invoice.get("invoice_currency_code") or "").strip().upper()
    if rate <= 0 or code not in SUPPORTED_DISPLAY_CURRENCIES:
        return settings
    symbol = str(invoice.get("invoice_currency_symbol") or "").strip()
    if not symbol:
        symbol = _DEFAULT_SYMBOL_BY_CURRENCY[code]
    return {
        DISPLAY_CURRENCY_KEY: code,
        EXCHANGE_RATE_KEY: str(rate),
        DISPLAY_SYMBOL_KEY: symbol if code == DISPLAY_CURRENCY_SYP else DEFAULT_DISPLAY_SYMBOL,
        USD_DISPLAY_SYMBOL_KEY: symbol if code == DISPLAY_CURRENCY_USD else DEFAULT_USD_DISPLAY_SYMBOL,
    }


def invoice_view_settings(invoice: dict | None, settings=None):
    """Viewing settings for an invoice: the CURRENT display currency, but the
    invoice's HISTORICAL rate.

    The display-currency switch (USD/SYP) is a viewing preference and must
    apply to the sales/purchases tables, detail sheet and payment dialog. The
    invoice's own ``invoice_exchange_rate`` is still used when converting to
    SYP, so its value never reprices when today's rate changes. Printing keeps
    using :func:`invoice_settings` (the issuance currency).
    """
    if not invoice:
        return settings
    try:
        rate = float(invoice.get("invoice_exchange_rate") or 0)
    except (TypeError, ValueError):
        rate = 0.0
    if rate <= 0:
        return settings
    code = get_display_currency(settings)
    symbol = _DEFAULT_SYMBOL_BY_CURRENCY[code]
    return {
        DISPLAY_CURRENCY_KEY: code,
        EXCHANGE_RATE_KEY: str(rate),
        DISPLAY_SYMBOL_KEY: symbol if code == DISPLAY_CURRENCY_SYP else DEFAULT_DISPLAY_SYMBOL,
        USD_DISPLAY_SYMBOL_KEY: symbol if code == DISPLAY_CURRENCY_USD else DEFAULT_USD_DISPLAY_SYMBOL,
    }


def row_display_value(row: dict | None, amount_usd, settings=None) -> float:
    """Convert a stored USD amount to the display currency using the row's own
    historical rate (any of the snapshot keys a document/posting carries),
    falling back to the current rate. 1.0 for USD display."""
    value = float(amount_usd or 0)
    if get_display_currency(settings) == DISPLAY_CURRENCY_USD:
        return value
    rate = 0.0
    for key in (
        "invoice_exchange_rate", "payment_exchange_rate", "expense_exchange_rate",
        "opening_exchange_rate", "movement_exchange_rate", "display_rate",
    ):
        try:
            r = float((row or {}).get(key) or 0)
        except (TypeError, ValueError):
            r = 0.0
        if r > 0:
            rate = r
            break
    if rate <= 0:
        rate = get_exchange_rate(settings)
    return value * rate


def opening_settings(row: dict | None, settings=None):
    """Settings view pinned to a party/cashbox opening-balance rate snapshot.

    Opening balances store the display rate/currency in effect when they were
    set (``opening_exchange_rate`` / ``opening_currency_code``). Displaying them
    through this view keeps their historical value instead of repricing them
    when today's rate changes. Falls back to ``settings`` when there is no
    snapshot (legacy rows) so behaviour is unchanged.
    """
    if not row:
        return settings
    try:
        rate = float(row.get("opening_exchange_rate") or 0)
    except (TypeError, ValueError):
        rate = 0.0
    code = str(row.get("opening_currency_code") or "").strip().upper()
    if rate <= 0 or code not in SUPPORTED_DISPLAY_CURRENCIES:
        return settings
    symbol = _DEFAULT_SYMBOL_BY_CURRENCY[code]
    return {
        DISPLAY_CURRENCY_KEY: code,
        EXCHANGE_RATE_KEY: str(rate),
        DISPLAY_SYMBOL_KEY: symbol if code == DISPLAY_CURRENCY_SYP else DEFAULT_DISPLAY_SYMBOL,
        USD_DISPLAY_SYMBOL_KEY: symbol if code == DISPLAY_CURRENCY_USD else DEFAULT_USD_DISPLAY_SYMBOL,
    }


def _default_decimals(settings) -> int:
    return _DEFAULT_DECIMALS_BY_CURRENCY.get(get_display_currency(settings), 2)


def _auto_decimals(code: str, value: float) -> int:
    """Decimals for an *auto* setting, based on the value actually shown.

    USD always shows cents. SYP usually shows whole pounds, but when the
    current rate makes a figure fractional (very common once the rate is a
    small number like 1.5) it must keep the meaningful decimals instead of
    rounding 0.35 down to 0.
    """
    if str(code or "").upper() == DISPLAY_CURRENCY_USD:
        return 2
    amount = abs(float(value or 0))
    if abs(amount - round(amount)) < 1e-9:
        return 0
    return 2 if amount >= 0.01 else 4


def _trim_trailing_zeros(text: str) -> str:
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text


def _round_half_up(value: float | int | None, decimals: int) -> Decimal:
    """Round a display amount half-up, the way money is normally rounded.

    ``f"{v:.2f}"`` uses binary floating point + round-half-even, so a stored
    value that should read 5000.00 (e.g. 4999.995 after a USD<->SYP
    round-trip) formats as "4999.99". Decimal half-up turns it back into
    "5000.00" regardless of the underlying binary representation.
    """
    quantum = Decimal(1).scaleb(-int(decimals))
    return Decimal(repr(float(value or 0))).quantize(quantum, rounding=ROUND_HALF_UP)


def round_half_up(value: float | int | None, decimals: int) -> float:
    """Half-up rounding to ``decimals`` places, as a float.

    Use instead of the builtin ``round`` (round-half-even + binary skew) when
    seeding an editable cell with a display amount, so a stored price that
    should read 5000.0 does not become 4999.99.
    """
    return float(_round_half_up(value, decimals))


def _snap_display(value: float, code: str, rate: float | None) -> float:
    """Snap a SYP display value to the nearest whole pound when it sits within
    the USD<->SYP storage round-trip margin.

    Rows written before the storage quantum was widened hold whole-pound
    prices that read back a hair off (e.g. 5000 stored at 6 places reads
    4999.99..5000.01 depending on the rate). A SYP price that is within
    ``rate * 1e-6`` of a whole pound was clearly entered as that whole pound,
    so it is shown as such; fractional SYP (small rates) is untouched.
    """
    if str(code or "").upper() != DISPLAY_CURRENCY_SYP:
        return float(value)
    try:
        rate_value = float(rate or 0)
    except (TypeError, ValueError):
        return float(value)
    if rate_value <= 0:
        return float(value)
    nearest = float(round(float(value)))
    if abs(float(value) - nearest) <= rate_value * 1e-6:
        return nearest
    return float(value)


def display_price(amount_usd: float | int | None, settings=None, *, rate: float | None = None, field: str = "price") -> float:
    """Stored USD -> display-currency price, snapped and rounded half-up.

    This is what editable price cells are seeded with: it applies the same
    whole-pound snapping as the display formatters so the cell value and the
    formatted text agree.
    """
    if rate is None:
        rate = get_effective_rate(settings)
    code = get_display_currency(settings) if settings is not None else DEFAULT_DISPLAY_CURRENCY
    value = _snap_display(to_display(amount_usd, rate), code, rate)
    decimals = precision_settings.decimals(settings, field) if settings is not None else None
    if decimals is None:
        decimals = _default_decimals(settings) if settings is not None else 2
    return round_half_up(value, decimals)


def decimals_for(settings, field: str = "total") -> int:
    """Decimal places used for arithmetic rounding for ``field``.

    The admin precision setting wins; ``auto`` falls back to the display
    currency's own convention (2 for both currencies). Display helpers use a
    value-aware variant so whole SYP figures still render without ".00".
    """
    explicit = precision_settings.decimals(settings, field)
    return _default_decimals(settings) if explicit is None else explicit


def get_display_symbol(settings) -> str:
    """Return the symbol/label to print after amounts, for whichever
    currency is currently displayed (each currency remembers its own
    symbol independently, so switching modes never leaves a stale "ل.س"
    next to a dollar figure or vice versa).
    """
    if settings is None:
        return DEFAULT_DISPLAY_SYMBOL
    display_currency = get_display_currency(settings)
    key = _SYMBOL_KEY_BY_CURRENCY[display_currency]
    return settings.get(key, "") or _DEFAULT_SYMBOL_BY_CURRENCY[display_currency]


def symbol_for(settings, code: str | None) -> str:
    """Symbol for an explicit currency code (falls back to the display one)."""
    normalized = str(code or "").strip().upper()
    if normalized not in SUPPORTED_DISPLAY_CURRENCIES:
        return get_display_symbol(settings)
    if settings is not None:
        key = _SYMBOL_KEY_BY_CURRENCY[normalized]
        value = settings.get(key, "")
        if value:
            return value
    return _DEFAULT_SYMBOL_BY_CURRENCY[normalized]


def party_currency(settings, code: str | None) -> str:
    """Resolve a party's stored currency: an explicit SYP/USD wins, otherwise
    inherit the global display currency. Used to pin a party's invoices and
    vouchers to the currency it actually deals in."""
    normalized = str(code or "").strip().upper()
    if normalized in SUPPORTED_DISPLAY_CURRENCIES:
        return normalized
    return get_display_currency(settings)


def effective_rate_for(settings, code: str | None) -> float:
    """Rate to persist alongside an explicit currency snapshot.

    Mirrors :func:`get_effective_rate`: 1.0 for USD (display == stored), the
    configured SYP-per-USD rate otherwise.
    """
    normalized = str(code or "").strip().upper()
    if normalized == DISPLAY_CURRENCY_USD:
        return 1.0
    return get_exchange_rate(settings)


def to_display(amount_usd: float | int | None, rate: float) -> float:
    """Convert a stored USD amount into the displayed amount at ``rate``.

    Pass ``1.0`` (or :func:`get_effective_rate` in USD mode) when the
    display currency is USD -- the conversion is then the identity.
    """
    return float(amount_usd or 0) * float(rate or 0)


def to_stored(amount_displayed: float | int | None, rate: float) -> float:
    """Convert a displayed-currency amount a user typed in back into USD for storage."""
    rate = float(rate or 0) or DEFAULT_EXCHANGE_RATE
    return float(amount_displayed or 0) / rate


# NOTE: this used to wrap every "amount symbol" string in U+2066/U+2069
# (LEFT-TO-RIGHT ISOLATE / POP DIRECTIONAL ISOLATE) to pin the amount before
# the symbol regardless of surrounding context. In practice that isolate is
# exactly what causes the symbol to flip sides once the amount is embedded
# inside a longer Arabic sentence (e.g. "دفعة جزئية — سيُسجَّل 1,000 ل.س على
# حساب العميل") -- the Bidi algorithm treats the isolated run as a single
# strongly-LTR unit and reorders it against the Arabic text around it.
# Plain, unwrapped text -- exactly like the dashboard's exchange-rate box
# ("13,500 ل.س"), which never used this wrapping -- renders in the correct
# amount-then-symbol order in every context, so the isolate is dropped
# entirely rather than reworked.
_LRI = ""
_PDI = ""


def _amount_with_symbol(text: str, symbol: str) -> str:
    return f"{text} {symbol}"


def format_amount(
    amount_usd: float | int | None,
    settings=None,
    *,
    rate: float | None = None,
    symbol: str | None = None,
    with_symbol: bool = True,
    decimals: int | None = None,
    field: str = "total",
    code: str | None = None,
) -> str:
    """Format a *stored* USD amount as text in the currently displayed currency.

    ``decimals`` defaults to the admin precision setting for ``field``
    ("price"/"qty"/"total"); an ``auto`` setting keeps meaningful decimals
    for the shown value and trims trailing zeros (whole SYP = "13,500",
    fractional = "0.35"). Pass an explicit number to override either way.
    ``code`` names the target currency when ``rate``/``symbol`` are pinned to
    a currency other than the global display currency.
    """
    if rate is None:
        rate = get_effective_rate(settings)
    if symbol is None:
        symbol = get_display_symbol(settings)
    target_code = str(code or "").upper() if code else (
        get_display_currency(settings) if settings is not None else DEFAULT_DISPLAY_CURRENCY
    )
    value = _snap_display(to_display(amount_usd, rate), target_code, rate)
    explicit = precision_settings.decimals(settings, field) if settings is not None else None
    trim = False
    if decimals is None:
        if explicit is None:
            decimals = _auto_decimals(target_code, value)
            trim = target_code == DISPLAY_CURRENCY_SYP
        else:
            decimals = explicit
    text = f"{_round_half_up(value, decimals):,.{decimals}f}"
    if trim:
        text = _trim_trailing_zeros(text)
    return _amount_with_symbol(text, symbol) if with_symbol else text


def _round_for_input(value: float, *, decimals: int = 2) -> str:
    rounded = _round_half_up(value, decimals)
    if rounded == rounded.to_integral_value():
        return f"{int(rounded)}"
    return f"{rounded:.{decimals}f}"


def to_input_text(amount_usd: float | int | None, settings=None, *, rate: float | None = None) -> str:
    """Plain (no thousands separator, no symbol) text for an editable field,
    in the currently displayed currency."""
    if rate is None:
        rate = get_effective_rate(settings)
    code = get_display_currency(settings) if settings is not None else DEFAULT_DISPLAY_CURRENCY
    value = _snap_display(to_display(amount_usd, rate), code, rate)
    # Whole figures are the common case; keep decimals only when they matter.
    return _round_for_input(value)


def format_display_input(value: float | int | None, settings=None, *, field: str = "total", decimals: int | None = None) -> str:
    """Editable-field text for a value already in the *display* currency.

    Rounded to the display decimals (0 for SYP, 2 for USD by default; an
    explicit admin precision wins), with no thousands separators or symbol so
    the value can be read back with ``float(...)``. Keeps wide-denomination
    figures like a SYP total whole so the paid field matches the shown total.
    """
    code = get_display_currency(settings) if settings is not None else DEFAULT_DISPLAY_CURRENCY
    rate = get_exchange_rate(settings) if settings is not None else None
    numeric = _snap_display(float(value or 0), code, rate)
    explicit = precision_settings.decimals(settings, field) if settings is not None else None
    if decimals is None:
        if explicit is None:
            decimals = _auto_decimals(code, numeric)
        else:
            decimals = explicit
    text = f"{_round_half_up(numeric, decimals):.{decimals}f}"
    if explicit is None and decimals:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


def format_qty(value: float | int | None, settings=None) -> str:
    """Quantity formatting: admin qty-decimals when set, else strip trailing
    zeros (no thousands separators, no forced decimals)."""
    v = float(value or 0)
    decimals = precision_settings.decimals(settings, "qty")
    if decimals is None:
        return str(int(v)) if v == int(v) else f"{v:.3f}".rstrip("0").rstrip(".")
    return f"{v:.{decimals}f}"


def format_plain(value: float | int | None) -> str:
    """Format a value that is *already* in the display currency -- no conversion, no symbol.

    Use this for numbers derived purely from other already-converted, on-screen
    figures (e.g. quantity × an already-converted unit price entered live in a
    form), where converting again would double-convert.
    """
    return _round_for_input(float(value or 0))


def format_display_value(value: float | int | None, settings=None, *, symbol: str | None = None, with_symbol: bool = True, decimals: int | None = None, field: str = "total") -> str:
    """Format a value that is *already* in the display currency, with thousands separators.

    ``decimals`` defaults to the admin precision setting for ``field``.
    """
    if symbol is None:
        symbol = get_display_symbol(settings)
    target_code = get_display_currency(settings) if settings is not None else DEFAULT_DISPLAY_CURRENCY
    snap_rate = get_exchange_rate(settings) if settings is not None else None
    numeric = _snap_display(float(value or 0), target_code, snap_rate)
    explicit = precision_settings.decimals(settings, field) if settings is not None else None
    trim = False
    if decimals is None:
        if explicit is None:
            decimals = _auto_decimals(target_code, numeric)
            trim = target_code == DISPLAY_CURRENCY_SYP
        else:
            decimals = explicit
    text = f"{_round_half_up(numeric, decimals):,.{decimals}f}"
    if trim:
        text = _trim_trailing_zeros(text)
    return _amount_with_symbol(text, symbol) if with_symbol else text


def amount_field_label(base_label: str, settings=None) -> str:
    """Build a form-field label that names the currently displayed currency,
    e.g. ``"المبلغ (ل.س)"`` in SYP mode or ``"المبلغ ($)"`` in USD mode.

    Use this instead of hard-coding "(ل.س)" in any label for a field whose
    value is entered/shown in the display currency, so the label stays
    correct when the admin switches the display currency.
    """
    return f"{base_label} ({get_display_symbol(settings)})"


def parse_display_input(text: str | int | float | None, settings=None, *, rate: float | None = None) -> float:
    """Parse a figure a user typed into a field, in the currently displayed
    currency, and return the USD value to store."""
    if rate is None:
        rate = get_effective_rate(settings)
    if text is None or text == "":
        return 0.0
    cleaned = str(text).replace(",", "").strip()
    if not cleaned:
        return 0.0
    try:
        displayed_value = float(cleaned)
    except ValueError:
        raise ValueError(f"قيمة غير صالحة: {text}") from None
    return to_stored(displayed_value, rate)


__all__ = [
    "STORED_CURRENCY_CODE",
    "DISPLAY_CURRENCY_CODE",
    "DISPLAY_CURRENCY_SYP",
    "DISPLAY_CURRENCY_USD",
    "SUPPORTED_DISPLAY_CURRENCIES",
    "DEFAULT_DISPLAY_CURRENCY",
    "DEFAULT_DISPLAY_SYMBOL",
    "DEFAULT_USD_DISPLAY_SYMBOL",
    "EXCHANGE_RATE_KEY",
    "DISPLAY_SYMBOL_KEY",
    "USD_DISPLAY_SYMBOL_KEY",
    "DISPLAY_CURRENCY_KEY",
    "DEFAULT_EXCHANGE_RATE",
    "get_display_currency",
    "get_exchange_rate",
    "get_effective_rate",
    "on_change",
    "off_change",
    "set_display_currency",
    "set_exchange_rate",
    "invoice_settings",
    "opening_settings",
    "invoice_view_settings",
    "row_display_value",
    "get_display_symbol",
    "symbol_for",
    "party_currency",
    "effective_rate_for",
    "to_display",
    "to_stored",
    "round_half_up",
    "display_price",
    "amount_field_label",
    "decimals_for",
    "format_amount",
    "format_plain",
    "format_qty",
    "format_display_input",
    "format_display_value",
    "to_input_text",
    "parse_display_input",
]

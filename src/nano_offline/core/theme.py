"""Centralized design tokens for the Cashir UI — light *and* dark aware.

Every color used across the app's views should come from here instead of
being repeated as a raw hex literal. This keeps the visual language
consistent and means a rebrand/theme change is a one-file edit instead of a
grep-and-replace across every view.

Usage (unchanged from before dark mode existed — this is the whole point):
    from nano_offline.core.theme import Colors

    ft.Text("...", color=Colors.TEXT_PRIMARY)

Theme wiring
-----------------
``Colors`` and ``Shadow`` are no longer plain classes with fixed class
attributes. ``Colors.PRIMARY`` (etc.) is resolved *at access time* against
the active light/dark mode and the selected brand accent (see
``set_mode``/``set_brand_accent`` below),
via a metaclass ``__getattr__`` (only invoked once *normal* attribute
lookup fails — which is why the classes below have empty bodies instead of
the literal hex values). This means every one of the hundreds of existing
``Colors.X`` / ``Shadow.X`` call sites across the app needed **zero
changes** to become dark-mode-aware — they already read the attribute
fresh every time a view is (re)built, they just now get the dark hex when
dark mode is active instead of always getting the light one.

The one thing this trick does *not* do for free is repaint controls that
were already built and added to the page before the mode changed — a
``ft.Text(color=Colors.TEXT_PRIMARY)`` bakes in a concrete color string the
moment it's constructed, same as any other Python attribute access. Cashir's
views are cheap to rebuild from scratch (every ``*_view.py`` builds fresh
controls on every ``show_center()`` call, nothing is cached/reused), so a
mode switch is applied by re-running whichever full-screen rebuild the app
already uses elsewhere for the same "everything must repaint" need after a
backup restore (``main.py``'s ``open_shell()`` / ``reset_page()`` pair) —
see ``main.py``'s ``apply_theme_settings(rebuild=True)`` for the call site
that ties this together with ``core.theme_settings``.
"""

from __future__ import annotations

import flet as ft

# --- Mode state ----------------------------------------------------------#
# The *resolved* physical mode actually in effect right now — always
# "light" or "dark", never "system"/"auto". Resolving "follow the system"
# or "dark between 7pm and 6am" into one of these two is
# ``core.theme_settings.resolve_effective_mode``'s job; this module only
# ever deals in the end result, so it stays a trivial on/off switch.
_state: dict[str, str] = {"mode": "light"}
_DEFAULT_BRAND_ACCENT = "#0B5FCC"
_brand_accent = _DEFAULT_BRAND_ACCENT
# Brand *style*: "gradient" paints the familiar three-stop brand ramp,
# "solid" flattens every brand surface to one fully-saturated block. Kept
# separate from the accent so the same colour can be shown either way.
_DEFAULT_BRAND_STYLE = "gradient"
_BRAND_STYLES = ("gradient", "solid")
_brand_style = _DEFAULT_BRAND_STYLE
BRAND_PRESETS = (
    ("#0B5FCC", "أزرق كاشير"),
    ("#2563EB", "أزرق ملكي"),
    ("#0E7490", "محيطي"),
    ("#0F766E", "تركوازي"),
    ("#047857", "زمردي"),
    ("#4F46E5", "نيلي"),
    ("#7C3AED", "بنفسجي"),
    ("#BE185D", "وردي توتي"),
    ("#C2410C", "طوبي"),
    ("#B45309", "كهرماني"),
    ("#475569", "رمادي أردوازي"),
    ("#334155", "فحمي"),
)


def _blend_color(color: str, target: str, amount: float) -> str:
    source_rgb = tuple(int(color[index:index + 2], 16) for index in (1, 3, 5))
    target_rgb = tuple(int(target[index:index + 2], 16) for index in (1, 3, 5))
    blended = tuple(
        round(source + (destination - source) * amount)
        for source, destination in zip(source_rgb, target_rgb, strict=True)
    )
    return "#" + "".join(f"{channel:02X}" for channel in blended)


_brand_tokens_cache: dict[str, tuple[dict[str, str], dict[str, str]]] = {}


def _brand_tokens(accent: str) -> tuple[dict[str, str], dict[str, str]]:
    # Memoised per accent: brand tokens are resolved on *every* ``Colors.X``
    # access (thousands of times while building a screen), and recomputing the
    # blend arithmetic each time was a measurable chunk of UI build time.
    cached = _brand_tokens_cache.get(accent)
    if cached is not None:
        return cached
    light = {
        "PRIMARY": accent,
        "PRIMARY_DARK": _blend_color(accent, "#000000", 0.20),
        "PRIMARY_BG": _blend_color(accent, "#FFFFFF", 0.92),
        "PRIMARY_BORDER": _blend_color(accent, "#FFFFFF", 0.68),
        # Three-stop brand ramp (deep -> primary -> sky) used by every gradient
        # header/hero, derived from the accent so a single Appearance choice
        # repaints the whole gradient language.
        "BRAND_START": accent,
        "BRAND_MID": _blend_color(accent, "#2563EB", 0.45),
        "BRAND_DEEP": _blend_color(accent, "#000000", 0.18),
        "BRAND_CYAN": _blend_color(accent, "#22D3EE", 0.55),
    }
    dark = {
        "PRIMARY": _blend_color(accent, "#FFFFFF", 0.32),
        "PRIMARY_DARK": _blend_color(accent, "#FFFFFF", 0.46),
        "PRIMARY_BG": _blend_color(accent, "#000000", 0.82),
        "PRIMARY_BORDER": _blend_color(accent, "#000000", 0.52),
        "BRAND_START": accent,
        "BRAND_MID": _blend_color(accent, "#3B82F6", 0.42),
        "BRAND_DEEP": _blend_color(accent, "#000000", 0.18),
        "BRAND_CYAN": _blend_color(accent, "#22D3EE", 0.60),
    }
    _brand_tokens_cache[accent] = (light, dark)
    return light, dark


def normalize_brand_accent(color: str | None) -> str:
    candidate = str(color or _DEFAULT_BRAND_ACCENT).strip().upper()
    if len(candidate) == 7 and candidate.startswith("#"):
        try:
            int(candidate[1:], 16)
        except ValueError:
            return _DEFAULT_BRAND_ACCENT
        return candidate
    return _DEFAULT_BRAND_ACCENT


def set_brand_accent(color: str | None) -> None:
    """Set the shared brand color used by UI and documents."""
    global _brand_accent
    _brand_accent = normalize_brand_accent(color)


def get_brand_accent() -> str:
    return _brand_accent


def normalize_brand_style(style: str | None) -> str:
    candidate = str(style or "").strip().lower()
    return candidate if candidate in _BRAND_STYLES else _DEFAULT_BRAND_STYLE


def set_brand_style(style: str | None) -> None:
    """Choose how brand surfaces are painted app-wide: ``"gradient"`` (the
    default three-stop ramp) or ``"solid"`` (one saturated, flat block)."""
    global _brand_style
    _brand_style = normalize_brand_style(style)


def get_brand_style() -> str:
    return _brand_style


# Global bold switch (Admin > المظهر). When on, shared components render their
# labels at W_700 so buttons/menus/titles/tabs/etc. follow the setting even
# when they set an explicit weight.
_ui_bold = False


def set_ui_bold(enabled: bool) -> None:
    global _ui_bold
    _ui_bold = bool(enabled)


def ui_bold() -> bool:
    return _ui_bold


def weight(default: "ft.FontWeight | None" = None) -> "ft.FontWeight | None":
    """The render weight for a label: bold when the global switch is on."""
    return ft.FontWeight.W_700 if _ui_bold else default


def get_mode() -> str:
    """The currently active resolved mode: ``"light"`` or ``"dark"``."""
    return _state["mode"]


def is_dark() -> bool:
    return _state["mode"] == "dark"


def set_mode(mode: str) -> None:
    """Set the active mode. Anything other than the literal ``"dark"`` is light.

    Deliberately permissive instead of raising on an unexpected value —
    this is called from startup/settings-resolution code where a stray
    typo'd or legacy-stored value should degrade to the safe default
    (light) rather than crash the whole app.
    """
    _state["mode"] = "dark" if mode == "dark" else "light"


class _LightTokens:
    """Reference copy of every light-mode value. Never used directly at
    runtime for attribute access (see ``Colors`` below) — exists purely so
    the actual values are readable/greppable/diffable in one place, and so
    ``_LIGHT`` can be built from it instead of duplicated by hand.
    """

    # Brand / primary — Cashir blue, taken from the app mark. The cyan
    # accent mirrors the highlight ribbon in the logo and is used as the
    # second stop of brand gradients (splash, auth panel, badges).
    PRIMARY = "#0B5FCC"
    PRIMARY_DARK = "#0A4CAB"
    PRIMARY_BG = "#EAF3FF"
    PRIMARY_BORDER = "#BBD4F9"
    BRAND_START = "#0B5FCC"
    BRAND_MID = "#1761DA"
    BRAND_DEEP = "#0A4CAB"
    BRAND_CYAN = "#189FDE"

    # Neutral surfaces — a subtle cool tint gives depth instead of the flat
    # grey that made every screen read the same.
    WHITE = "#FFFFFF"
    BACKGROUND = "#F4F7FD"
    BACKGROUND_ALT = "#EAF0FA"

    # Borders — tinted towards the brand hue rather than neutral grey.
    BORDER = "#E3EAF6"
    BORDER_ALT = "#E8EEF8"
    BORDER_STRONG = "#C7D2E5"
    # Table gridlines — deliberately near-black and crisp (the faint BORDER
    # above made wide tables wash out). Used for the horizontal + vertical
    # separators in DataGrid.
    GRID_LINE = "#1E293B"
    # Table header bar: light (white) bar with near-black label text in light
    # mode; dark bar with light text in dark mode.
    HEADER_BG = "#FFFFFF"
    HEADER_TEXT = "#0F172A"

    # Text
    TEXT_PRIMARY = "#0F172A"
    TEXT_SECONDARY = "#5B6B7F"
    TEXT_MUTED = "#475569"
    TEXT_MUTED_DARK = "#334155"
    TEXT_FAINT = "#94A3B8"

    # Success / green
    SUCCESS = "#16A34A"
    SUCCESS_DARK = "#15803D"
    SUCCESS_ALT = "#059669"
    SUCCESS_DARKER = "#166534"
    SUCCESS_BG = "#ECFDF5"

    # Danger / red
    DANGER = "#EF4444"
    DANGER_DARK = "#DC2626"
    DANGER_DARKER = "#B91C1C"
    DANGER_BG = "#FEF2F2"
    DANGER_BORDER = "#FECACA"

    # Warning / amber
    WARNING = "#F59E0B"
    WARNING_DARK = "#D97706"
    WARNING_DARKER = "#B45309"
    WARNING_BG = "#FFFBEB"
    WARNING_BG_ALT = "#FFF7ED"

    # Orange (distinct accent, e.g. purchases/alerts)
    ORANGE = "#EA580C"
    ORANGE_DARK = "#9A3412"

    # Purple (distinct accent, e.g. services/reports)
    PURPLE = "#7C3AED"
    PURPLE_LIGHT = "#8B5CF6"
    PURPLE_BG = "#F5F3FF"

    # Gold/yellow — money emphasis (amounts, prices, totals rows). Kept dark
    # enough in light mode to stay readable as text, bright in dark mode.
    GOLD = "#A16207"
    GOLD_BG = "#FEF9C3"


_LIGHT: dict[str, str] = {k: v for k, v in vars(_LightTokens).items() if k.isupper()}

# Dark-mode counterpart of the table above — same token names, tuned so
# text/icon-on-surface contrast stays readable rather than a naive hue
# inversion: surfaces get *darker*, text/accents get *lighter and slightly
# desaturated* so nothing glows or vibrates on an OLED screen at night, and
# semantic colors (success/danger/warning) keep their identity while
# backing off enough to stay legible on a dark surface.
_DARK: dict[str, str] = {
    "PRIMARY": "#60A5FA",
    "PRIMARY_DARK": "#93C5FD",
    "PRIMARY_BG": "#0E2A4E",
    "PRIMARY_BORDER": "#1E4B8F",
    "BRAND_START": "#0B5FCC",
    "BRAND_MID": "#3B82F6",
    "BRAND_DEEP": "#0A4CAB",
    "BRAND_CYAN": "#38BDF8",
    "WHITE": "#1E293B",  # "card surface" — kept token role, not literal color
    "BACKGROUND": "#0F172A",
    "BACKGROUND_ALT": "#1E293B",
    "BORDER": "#334155",
    "BORDER_ALT": "#334155",
    "BORDER_STRONG": "#475569",
    "GRID_LINE": "#64748B",
    "HEADER_BG": "#1E293B",
    "HEADER_TEXT": "#F1F5F9",
    "TEXT_PRIMARY": "#F1F5F9",
    "TEXT_SECONDARY": "#94A3B8",
    "TEXT_MUTED": "#CBD5E1",
    "TEXT_MUTED_DARK": "#E2E8F0",
    "TEXT_FAINT": "#64748B",
    "SUCCESS": "#4ADE80",
    "SUCCESS_DARK": "#22C55E",
    "SUCCESS_ALT": "#34D399",
    "SUCCESS_DARKER": "#86EFAC",
    "SUCCESS_BG": "#0F2E1A",
    "DANGER": "#F87171",
    "DANGER_DARK": "#EF4444",
    "DANGER_DARKER": "#FCA5A5",
    "DANGER_BG": "#3A1214",
    "DANGER_BORDER": "#7F1D1D",
    "WARNING": "#FBBF24",
    "WARNING_DARK": "#F59E0B",
    "WARNING_DARKER": "#FDE68A",
    "WARNING_BG": "#3A2A0A",
    "WARNING_BG_ALT": "#3A230A",
    "ORANGE": "#FB923C",
    "ORANGE_DARK": "#FDBA74",
    "PURPLE": "#A78BFA",
    "PURPLE_LIGHT": "#C4B5FD",
    "PURPLE_BG": "#241A3A",
    "GOLD": "#FACC15",
    "GOLD_BG": "#3A2A0A",
}

assert set(_DARK) == set(_LIGHT), "dark/light token tables drifted out of sync"


class _ColorsMeta(type):
    def __getattr__(cls, name: str):
        if name in {"PRIMARY", "PRIMARY_DARK", "PRIMARY_BG", "PRIMARY_BORDER", "BRAND_START", "BRAND_MID", "BRAND_DEEP", "BRAND_CYAN"}:
            light, dark = _brand_tokens(_brand_accent)
            return (dark if _state["mode"] == "dark" else light)[name]
        table = _DARK if _state["mode"] == "dark" else _LIGHT
        try:
            return table[name]
        except KeyError:
            raise AttributeError(name) from None


class Colors(metaclass=_ColorsMeta):
    """Mode-aware color tokens — see the module docstring. Deliberately has
    no class body: every ``Colors.X`` access falls through to
    ``_ColorsMeta.__getattr__`` above, which is what makes it live-switch
    between light and dark.
    """


class Spacing:
    """Common spacing scale (px) used for padding/margins/gaps."""

    XS = 4
    SM = 8
    MD = 12
    LG = 16
    XL = 20
    XXL = 24


class Radius:
    """Common corner-radius scale (px)."""

    SM = 10
    MD = 14
    LG = 16
    XL = 20


class IconSize:
    """Icon-only button sizes (px), keyed by the *role* the icon plays —
    not by screen. Before this existed, near-identical actions were sized
    ad hoc per call site (a "close this sheet" X was 19px in one view and
    20px in another; a quantity +/- stepper was 16px in the invoice editor
    but 18px in the POS cart) purely because whoever wrote that call site
    picked a number that looked fine in isolation. Pick the token that
    matches the *role*, not whatever pixel value looks closest to what was
    there before, so the same kind of action reads identically everywhere
    it appears.
    """

    INLINE = 18  # row-level actions: edit, quantity steppers, small remove
    HEADER = 20  # dialog/sheet/panel header actions: close, settings, mark-all
    HERO = 34    # a single prominent, page-level add/create action


# Elevation scale (soft, low-opacity shadows) for surface depth, resolved
# against the active mode the same way ``Colors`` is (see module docstring)
# — a dark-mode shadow needs a darker/less visible tint than the light-mode
# one or it reads as a pale halo instead of depth, so this can't just reuse
# a fixed color the way the original single-mode version did.
#
# Usage (unchanged):
#     ft.Container(..., shadow=Shadow.SM)   # list rows, chips
#     ft.Container(..., shadow=Shadow.MD)   # standard content cards
#     ft.Container(..., shadow=Shadow.LG)   # dialogs, KPI/metric cards
_SHADOW_RECIPES: dict[str, tuple[int, int, tuple[int, int], str]] = {
    "SM": (10, 0, (0, 2), "BORDER"),
    "SOFT": (14, 0, (0, 3), "BORDER"),  # used by the smart barcode scanner's floating chips/dock
    "MD": (18, 0, (0, 5), "BORDER"),
    "LG": (26, 0, (0, 9), "BORDER_STRONG"),
    # A soft tinted "glow" for brand-gradient chips/headers — reads as depth in
    # light mode and a gentle halo in dark mode without a hard edge.
    "GLOW": (28, 0, (0, 6), "PRIMARY"),
}


class _ShadowMeta(type):
    def __getattr__(cls, name: str):
        try:
            blur, spread, (dx, dy), border_token = _SHADOW_RECIPES[name]
        except KeyError:
            raise AttributeError(name) from None
        return ft.BoxShadow(
            blur_radius=blur,
            spread_radius=spread,
            color=getattr(Colors, border_token),
            offset=ft.Offset(dx, dy),
        )


class Shadow(metaclass=_ShadowMeta):
    """Mode-aware elevation tokens — see ``Colors`` docstring for the pattern."""


class _SeverityStyles:
    """Lazily-resolved replacement for what used to be a plain dict.

    Shared with NotificationCenter's panel (views/notifications_view.py) and
    DashboardCenter's alerts card (views/dashboard_view.py) so a "warning"
    alert reads the same regardless of which screen renders it. Keyed by
    NotificationService.Alert.severity ("info" | "warning" | "urgent").

    A plain ``dict`` built at import time would freeze in whatever mode was
    active the moment this module first loaded (always light, since that's
    the startup default) and never notice a later switch to dark. This
    keeps the exact same ``.get(key, default)`` / ``[key]`` call-site API
    every existing view already uses, but resolves the actual Colors.* hex
    values fresh on every access.
    """

    _RECIPES = {
        "urgent": ("DANGER", "DANGER_BG", ft.Icons.PRIORITY_HIGH_ROUNDED),
        "warning": ("WARNING_DARK", "WARNING_BG", ft.Icons.WARNING_AMBER_ROUNDED),
        "info": ("PRIMARY", "PRIMARY_BG", ft.Icons.INFO_OUTLINE_ROUNDED),
    }

    def __getitem__(self, key: str):
        color_token, bg_token, icon = self._RECIPES[key]
        return (getattr(Colors, color_token), getattr(Colors, bg_token), icon)

    def get(self, key: str, default=None):
        try:
            return self[key]
        except KeyError:
            return default


class _StatusStyles:
    """Lazily-resolved replacement for what used to be a plain dict.

    Shared (icon, text_color, bg_color, border_color) triples for the small
    inline status pill used by the auth flow (activation + login).
    Centralized here so both screens recolor identically instead of each
    keeping its own copy that can drift out of sync. See ``_SeverityStyles``
    above for why this can't be a plain dict anymore.
    """

    _RECIPES = {
        "info": (ft.Icons.INFO_OUTLINE_ROUNDED, "TEXT_SECONDARY", "BACKGROUND_ALT", "BORDER"),
        "success": (ft.Icons.CHECK_CIRCLE_ROUNDED, "SUCCESS_DARKER", "SUCCESS_BG", "SUCCESS"),
        "error": (ft.Icons.ERROR_ROUNDED, "DANGER_DARKER", "DANGER_BG", "DANGER_BORDER"),
    }

    def __getitem__(self, key: str):
        icon, color_token, bg_token, border_token = self._RECIPES[key]
        return (icon, getattr(Colors, color_token), getattr(Colors, bg_token), getattr(Colors, border_token))

    def get(self, key: str, default=None):
        try:
            return self[key]
        except KeyError:
            return default


SEVERITY_STYLE = _SeverityStyles()
STATUS_STYLES = _StatusStyles()


class LazyPalette:
    """A ``list``-like sequence of ``Colors`` tokens resolved on access.

    For the handful of views that cycle through a fixed set of accent
    colors by index (e.g. ``PALETTE[category_id % len(PALETTE)]`` for
    category/tag chips) — a plain ``[Colors.PRIMARY, Colors.ORANGE, ...]``
    list would bake in the light-mode hex values the moment the module
    first imports and never see a later mode switch, same issue as
    ``SEVERITY_STYLE``/``STATUS_STYLES`` above. Supports ``len()``,
    ``[index]``, and iteration, so existing call sites need no changes
    beyond building the palette with this instead of a plain list.

    Usage:
        CATEGORY_PALETTE = LazyPalette("PRIMARY", "PURPLE_LIGHT", "ORANGE")
        ...
        accent = CATEGORY_PALETTE[i % len(CATEGORY_PALETTE)]
    """

    def __init__(self, *tokens: str):
        self._tokens = tokens

    def __len__(self) -> int:
        return len(self._tokens)

    def __getitem__(self, index: int) -> str:
        return getattr(Colors, self._tokens[index])

    def __iter__(self):
        return (getattr(Colors, t) for t in self._tokens)


def _flat_gradient(color: str) -> ft.LinearGradient:
    """A visually-solid fill (a two-stop gradient with identical stops, since
    Flutter needs at least two) so solid mode and gradient mode share the
    exact same ``gradient=`` call sites."""
    return ft.LinearGradient(
        colors=[color, color],
        begin=ft.alignment.center_left,
        end=ft.alignment.center_right,
    )


def _use_solid(style: str | None) -> bool:
    return (style if style is not None else _brand_style) == "solid"


def brand_gradient(*, soft: bool = False, diagonal: bool = True, style: str | None = None) -> ft.LinearGradient:
    """The shared brand gradient (deep -> primary -> sky).

    One helper so splash, the command bar, section headers and every hero use
    the exact same ramp; ``soft=True`` returns a very light wash suited to
    large background surfaces instead of a header. In solid mode the ramp
    collapses to one saturated brand block. ``style`` overrides the active
    style (used by the settings live-preview).
    """
    if _use_solid(style):
        # Bold and clearly visible: headers become the full brand colour, and
        # the "soft" wash becomes a *rich mid tint* (not the near-white wash
        # that made solid mode look identical to gradient mode).
        base = _blend_color(Colors.BRAND_START, "#FFFFFF", 0.58) if soft else Colors.BRAND_START
        return _flat_gradient(base)
    colors = [Colors.BRAND_START, Colors.BRAND_MID, Colors.BRAND_CYAN]
    if soft:
        colors = [_blend_color(color, "#FFFFFF", 0.90) for color in colors]
    begin = ft.alignment.top_left if diagonal else ft.alignment.center_left
    end = ft.alignment.bottom_right if diagonal else ft.alignment.center_right
    return ft.LinearGradient(colors=colors, begin=begin, end=end)


def tile_gradient(accent: str, *, diagonal: bool = True, style: str | None = None) -> ft.LinearGradient:
    """A dark -> accent -> bright ramp that stays white-text safe.

    Shortcut tiles/first-run cards put white labels straight on the gradient,
    so unlike ``brand_gradient`` this keeps every stop dark enough for AA text.
    In solid mode the accent is shown as one flat, fully-saturated block.
    """
    if _use_solid(style):
        # Only deepened enough to keep white labels legible on light hues.
        return _flat_gradient(_blend_color(accent, "#000000", 0.08))
    deep = _blend_color(accent, "#000000", 0.32)
    bright = _blend_color(accent, "#FFFFFF", 0.10)
    begin = ft.alignment.top_left if diagonal else ft.alignment.center_left
    end = ft.alignment.bottom_right if diagonal else ft.alignment.center_right
    return ft.LinearGradient(colors=[deep, accent, bright], begin=begin, end=end)


# Distinct white-text-safe accent hues for the home shortcut tiles.
TILE_ACCENTS = ("#0B5FCC", "#7C3AED", "#059669", "#EA580C", "#0891B2", "#BE185D")


def tint(accent: str, amount: float = 0.90) -> str:
    """Lighten ``accent`` towards white — for tinted backgrounds/borders."""
    return _blend_color(accent, "#FFFFFF", amount)


def shade(accent: str, amount: float = 0.25) -> str:
    """Darken ``accent`` towards black — for text over tinted surfaces."""
    return _blend_color(accent, "#000000", amount)


def surface_gradient(style: str | None = None) -> ft.LinearGradient:
    """A soft wash (card surface -> faint brand tint) for elevated cards.

    In solid mode the wash flattens to the plain surface colour so cards read
    as clean, untextured panes.
    """
    if _use_solid(style):
        return _flat_gradient(Colors.WHITE)
    if _state["mode"] == "dark":
        return ft.LinearGradient(
            colors=[Colors.WHITE, Colors.BACKGROUND_ALT],
            begin=ft.alignment.top_left, end=ft.alignment.bottom_right,
        )
    return ft.LinearGradient(
        colors=[Colors.WHITE, _blend_color(Colors.BRAND_CYAN, "#FFFFFF", 0.93)],
        begin=ft.alignment.top_left, end=ft.alignment.bottom_right,
    )


__all__ = [
    "Colors", "Spacing", "Radius", "IconSize", "Shadow", "SEVERITY_STYLE", "STATUS_STYLES", "LazyPalette",
    "BRAND_PRESETS", "get_brand_accent", "set_brand_accent", "normalize_brand_accent",
    "get_brand_style", "set_brand_style", "normalize_brand_style",
    "get_mode", "set_mode", "is_dark", "ui_bold", "set_ui_bold", "weight",
    "brand_gradient", "surface_gradient",
    "tile_gradient", "TILE_ACCENTS", "tint", "shade",
]

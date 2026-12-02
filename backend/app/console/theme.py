"""Console themes. Neutrals come from the terminal design system.

The accent is Holdfast Signal, not the family's brass. Rich renderables
cannot read Textual ``$variables``, so every render function takes a Palette.
"""

from __future__ import annotations

from dataclasses import dataclass

from textual.theme import Theme

WARN_PCT = 70


@dataclass(frozen=True)
class Palette:
    accent: str
    foreground: str
    muted: str
    ok: str
    warn: str
    crit: str
    track: str
    dark: bool = True

    def severity(self, pct: int | None, switch: int = 90) -> str:
        if pct is None:
            return self.muted
        if pct >= switch:
            return self.crit
        if pct >= WARN_PCT:
            return self.warn
        return self.ok

    @classmethod
    def from_theme(cls, theme: Theme) -> Palette:
        foreground = theme.foreground if isinstance(theme.foreground, str) else "#F4F1EA"
        muted = theme.secondary if isinstance(theme.secondary, str) else "#9A978F"
        ok = theme.success if isinstance(theme.success, str) else "#9DDBB4"
        warn = theme.warning if isinstance(theme.warning, str) else "#E6C07B"
        crit = theme.error if isinstance(theme.error, str) else "#FFB4A8"
        track = theme.variables.get("track", "#3A3E44")
        return cls(
            accent=theme.primary,
            foreground=foreground,
            muted=muted,
            ok=ok,
            warn=warn,
            crit=crit,
            track=track,
            dark=theme.dark,
        )


DARK = Theme(
    name="holdfast-dark",
    primary="#3DF5C8",
    secondary="#9A978F",
    accent="#3DF5C8",
    foreground="#F4F1EA",
    background="#16171A",
    surface="#1E1F23",
    panel="#2A2C31",
    success="#9DDBB4",
    warning="#E6C07B",
    error="#FFB4A8",
    dark=True,
    variables={
        "footer-key-foreground": "#3DF5C8",
        "block-cursor-background": "#2A2C31",
        "block-cursor-foreground": "#F4F1EA",
        "block-cursor-text-style": "none",
        "track": "#3A3E44",
    },
)

LIGHT = Theme(
    name="holdfast-light",
    primary="#09745D",
    secondary="#4A433A",
    accent="#09745D",
    foreground="#1C1915",
    background="#FFFBF5",
    surface="#F4EFE6",
    panel="#E8E0D3",
    success="#1B5E3B",
    warning="#7A5410",
    error="#8E2F24",
    dark=False,
    variables={
        "footer-key-foreground": "#09745D",
        "block-cursor-background": "#E8E0D3",
        "block-cursor-foreground": "#1C1915",
        "block-cursor-text-style": "none",
        "track": "#D9D0C3",
    },
)

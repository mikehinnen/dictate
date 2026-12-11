"""
Reads the text around the cursor of the focused field through the macOS
Accessibility API, which the app already needs for the simulated Cmd+V.

Only used to fit a dictation into its surroundings (textrules.fit_insertion).
The text read here is never logged and never stored. Password fields are
never read.

Ported from Blitztext's FocusedFieldReader (MIT), see THIRD_PARTY_NOTICES.md.
"""

from __future__ import annotations

import sys
from typing import NamedTuple

try:
    from AppKit import NSWorkspace
    from ApplicationServices import (  # type: ignore[import-not-found]
        AXIsProcessTrusted,
        AXUIElementCopyAttributeValue,
        AXUIElementCreateApplication,
        AXUIElementCreateSystemWide,
        AXUIElementSetAttributeValue,
        AXUIElementSetMessagingTimeout,
        AXValueGetValue,
        kAXValueCFRangeType,
    )
    _AVAILABLE = True
except Exception as _e:  # noqa: BLE001
    print(f"[focus] Accessibility API unavailable: {_e}", file=sys.stderr)
    _AVAILABLE = False

# Characters kept on each side of the cursor. The fit only looks at the
# edges, so there is no reason to hold more of someone's document.
BEFORE_LIMIT = 200
AFTER_LIMIT = 50

# Every Accessibility call gives up after this many seconds, so an app that
# hangs cannot hold up a dictation. The system default is six seconds.
AX_TIMEOUT_SECONDS = 0.12

# Terminals report their whole screen as the field value, with the cursor
# somewhere in the padding: the text "around the cursor" is not what the
# shell will see. No fit there.
SKIP_BUNDLE_IDS: frozenset[str] = frozenset({
    "com.googlecode.iterm2",
    "com.apple.Terminal",
    "dev.warp.Warp-Stable",
    "com.mitchellh.ghostty",
    "net.kovidgoyal.kitty",
    "org.alacritty",
    "com.github.wez.wezterm",
})

# Chromium and Firefox only build their web accessibility tree on request.
# Safari does it on its own.
MANUAL_ACCESSIBILITY_BUNDLE_IDS: frozenset[str] = frozenset({
    "com.google.Chrome", "com.google.Chrome.beta", "com.google.Chrome.dev",
    "com.google.Chrome.canary", "org.chromium.Chromium",
    "com.microsoft.edgemac", "com.microsoft.edgemac.Beta",
    "com.microsoft.edgemac.Dev", "com.brave.Browser",
    "company.thebrowser.Browser", "company.thebrowser.dia",
    "com.vivaldi.Vivaldi", "com.operasoftware.Opera", "org.mozilla.firefox",
    "org.mozilla.firefoxdeveloperedition", "app.zen-browser.zen",
})

_timeout_set = False


class FocusedField(NamedTuple):
    before: str  # text before the cursor (or before the selection)
    after: str   # text after the cursor (or after the selection)


def _attribute(element, name: str):
    err, value = AXUIElementCopyAttributeValue(element, name, None)
    return value if err == 0 else None


def around(value: str, location: int, length: int) -> FocusedField | None:
    """Splits `value` at a selection given in UTF-16 units, which is what
    Accessibility reports. Python strings index code points, so an emoji
    before the cursor would otherwise shift the cut."""
    units = value.encode("utf-16-le")
    total = len(units) // 2
    if location < 0 or length < 0 or location + length > total:
        return None
    before = units[: location * 2].decode("utf-16-le", errors="ignore")
    after = units[(location + length) * 2:].decode("utf-16-le", errors="ignore")
    return FocusedField(before[-BEFORE_LIMIT:], after[:AFTER_LIMIT])


def read_focused_field() -> FocusedField | None:
    """Text around the cursor in the focused field of the frontmost app.
    None whenever that is not known for sure: no Accessibility grant, a
    terminal, a password field, a field without readable text or cursor."""
    global _timeout_set
    if not _AVAILABLE or not AXIsProcessTrusted():
        return None
    try:
        if not _timeout_set:
            # Applies to every Accessibility call of this process.
            AXUIElementSetMessagingTimeout(
                AXUIElementCreateSystemWide(), AX_TIMEOUT_SECONDS
            )
            _timeout_set = True

        front = NSWorkspace.sharedWorkspace().frontmostApplication()
        if front is None:
            return None
        bundle_id = front.bundleIdentifier()
        if bundle_id in SKIP_BUNDLE_IDS:
            return None
        app = AXUIElementCreateApplication(front.processIdentifier())
        if bundle_id in MANUAL_ACCESSIBILITY_BUNDLE_IDS:
            AXUIElementSetAttributeValue(app, "AXManualAccessibility", True)

        focused = _attribute(app, "AXFocusedUIElement")
        if focused is None:
            return None
        # Native and web password fields both report this subrole.
        if _attribute(focused, "AXSubrole") == "AXSecureTextField":
            return None
        value = _attribute(focused, "AXValue")
        selection = _attribute(focused, "AXSelectedTextRange")
        if not isinstance(value, str) or selection is None:
            return None
        ok, cf_range = AXValueGetValue(selection, kAXValueCFRangeType, None)
        if not ok:
            return None
        location, length = cf_range
        return around(str(value), int(location), int(length))
    except Exception as e:  # noqa: BLE001
        print(f"[focus] read failed: {e}", file=sys.stderr)
        return None

"""Scrolling with two fingers on a trackpad, or a mouse wheel, everywhere.

This is the shared scrolling module, identical in every one of my Python
apps (like theme.py). Call `install(root)` once, after the window is made.
From then on, in every window of the app:

  - whatever is under the pointer scrolls: a list, a table, a text box or a
    scrolling page, whether or not it has been clicked on first;
  - a box that already shows everything hands the scroll to the page it sits
    in, so a long form keeps moving when the pointer crosses a small box;
  - sideways works too: two fingers sideways on a trackpad, or Shift and the
    wheel;
  - a drop-down or number box no longer changes its value when the pointer
    happens to be over it while scrolling; the page scrolls instead.

Why it is needed. Tk's own handling differs by version and system, and each
has a gap:

  - Tk 8.6 on Windows drops the small movements a laptop's precision
    touchpad sends, so tables and lists only scroll one way, in jumps;
  - Tk 9 on a Mac reports two fingers as a new event (<TouchpadScroll>) that
    older code never listens for;
  - no version scrolls a page built on a canvas, or anything while the
    pointer is over a label or button inside one.

Everything is turned into a distance in pixels first, then applied to the
widget in the unit it understands, carrying the remainder, so slow movements
add up instead of being lost.
"""
from __future__ import annotations

import sys

NOTCH = 60          # pixels for one click of an ordinary mouse wheel
ROW = 20            # pixels treated as one row of a list or table

_SCROLLS = ("Text", "Treeview", "Listbox", "Canvas")
_HANDS_ON = ("TCombobox", "TSpinbox", "Spinbox")   # scroll the page, keep the value
_BARS = ("Scrollbar", "TScrollbar")                # Tk's own handling is right
_STOPS = ("Toplevel", "Tk", "Menu")

_WHEEL = ("<MouseWheel>", "<Shift-MouseWheel>")
_BUTTONS = ("<Button-4>", "<Button-5>", "<Shift-Button-4>", "<Shift-Button-5>",
            "<Button-6>", "<Button-7>")


def _signed16(n: int) -> int:
    n &= 0xFFFF
    return n - 0x10000 if n >= 0x8000 else n


def distance(kind: str, delta=0, num=0, state=0, old_mac=False):
    """(across, down) in pixels for one event. Positive is right and down.

    kind is "wheel", "touchpad" or "button" (the X11 wheel buttons).
    old_mac is true for Tk 8.x on macOS, which reports small raw numbers
    where everything else reports multiples of 120."""
    shift = bool(state & 0x0001)
    if kind == "touchpad":
        try:
            d = int(delta)
        except (TypeError, ValueError):
            return 0.0, 0.0
        return float(-(d >> 16)), float(-_signed16(d))
    if kind == "button":
        if num in (6, 7):
            return (-NOTCH if num == 6 else NOTCH), 0.0
        if num not in (4, 5):
            return 0.0, 0.0
        px = -NOTCH if num == 4 else NOTCH
    else:
        try:
            d = float(delta)
        except (TypeError, ValueError):
            return 0.0, 0.0
        px = -d * 10.0 if old_mac else -d * NOTCH / 120.0
    return (float(px), 0.0) if shift else (0.0, float(px))


class _Wheel:
    def __init__(self, root):
        self.root = root
        self.tk = root.tk
        try:
            major = int(str(self.tk.call("info", "patchlevel")).split(".")[0])
        except (ValueError, Exception):     # noqa: BLE001 - any odd build
            major = 8
        self.old_mac = sys.platform == "darwin" and major < 9
        self.carry = (None, 0.0)            # ((path, axis), pixels not yet used)

    # ------------------------------------------------------------ binding
    def bind(self):
        root = self.root
        seqs = [(s, "wheel") for s in _WHEEL]
        if sys.platform not in ("win32", "darwin"):
            seqs += [(s, "button") for s in _BUTTONS]
        seqs.append(("<TouchpadScroll>", "touchpad"))
        for seq, kind in seqs:
            handler = (lambda e, k=kind: self.on_event(e, k))
            try:
                root.bind_all(seq, handler, add="+")
            except Exception:               # noqa: BLE001 - no such event in this Tk
                continue
            for cls in _SCROLLS + _HANDS_ON:
                try:
                    root.bind_class(cls, seq, handler)
                except Exception:           # noqa: BLE001
                    pass

    # ------------------------------------------------------------- events
    def on_event(self, event, kind):
        num = getattr(event, "num", 0)
        state = getattr(event, "state", 0)
        dx, dy = distance(kind, getattr(event, "delta", 0) or 0,
                          num if isinstance(num, int) else 0,
                          state if isinstance(state, int) else 0, self.old_mac)
        if not dx and not dy:
            return None
        try:
            start = str(self.tk.call("winfo", "containing", event.x_root, event.y_root))
        except Exception:                   # noqa: BLE001
            start = ""
        if not start:
            start = str(getattr(event.widget, "_w", event.widget))
        try:
            if str(self.tk.call("winfo", "class", start)) in _BARS:
                return None
        except Exception:                   # noqa: BLE001
            return None
        handled = False
        for axis, px in (("x", dx), ("y", dy)):
            if not px:
                continue
            target = self.find(start, axis)
            if target:
                self.scroll(target[0], target[1], axis, px)
                handled = True
        return "break" if handled else None

    def view(self, path, axis):
        try:
            lo, hi = self.tk.splitlist(self.tk.call(path, axis + "view"))[:2]
            return float(lo), float(hi)
        except Exception:                   # noqa: BLE001
            return None

    def find(self, path, axis):
        """The nearest thing at or above path that has more to show along
        this axis: (path, class), or None."""
        try:
            while path and path != ".":
                cls = str(self.tk.call("winfo", "class", path))
                if cls in _SCROLLS:
                    v = self.view(path, axis)
                    if v is not None and v[1] - v[0] < 1.0 - 1e-9:
                        return path, cls
                if cls in _STOPS:
                    return None
                path = str(self.tk.call("winfo", "parent", path))
        except Exception:                   # noqa: BLE001 - widget went away
            return None
        return None

    def scroll(self, path, cls, axis, px):
        key = (path, axis)
        if self.carry[0] == key and (self.carry[1] > 0) == (px > 0):
            px += self.carry[1]
        cmd = axis + "view"
        try:
            if cls == "Text":
                steps = int(px)
                self.carry = (key, px - steps)
                if steps:
                    self.tk.call(path, cmd, "scroll", steps, "pixels")
            elif axis == "y" and cls in ("Treeview", "Listbox"):
                steps = int(px / ROW)
                self.carry = (key, px - steps * ROW)
                if steps:
                    self.tk.call(path, cmd, "scroll", steps, "units")
            else:
                v = self.view(path, axis)
                size = int(self.tk.call("winfo", "width" if axis == "x" else "height", path))
                if v is None or size <= 1:
                    return
                span = v[1] - v[0]
                want = min(max(v[0] + px * span / size, 0.0), 1.0 - span)
                self.tk.call(path, cmd, "moveto", want)
                self.carry = (None, 0.0)
        except Exception:                   # noqa: BLE001 - widget went away
            self.carry = (None, 0.0)


def install(root):
    """Turn on pointer-following scrolling for every window of this app.
    Safe to call more than once."""
    if getattr(root, "_scrolling_installed", None) is not None:
        return root._scrolling_installed
    w = _Wheel(root)
    w.bind()
    root._scrolling_installed = w
    return w

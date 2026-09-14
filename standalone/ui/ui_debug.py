"""Opt-in UI instrumentation for diagnosing repaint / rebuild churn (flicker).

Enable with the environment variable ``ARRANGER_UI_DEBUG=1`` before launching
the app.  All output is prefixed ``[UIDBG]`` so it is easy to filter from the
console (or via read_console_messages).  Everything short-circuits on the flag,
so there is zero cost when it is off.

What it measures, per user action:
  * how many state.notify() calls fired and their `source` labels (redundant
    notifications inflate work);
  * how many coalesced UI refreshes ran, and how long each took;
  * how many widgets the inspector destroyed + created during a refresh
    (the destroy-and-rebuild churn that causes flicker);
  * how many times each watched region actually REPAINTED after a refresh
    settled (more than ~1 paint per action = visible flicker).

Usage (wired in app.py, all guarded by ENABLED):
    from .ui_debug import ENABLED, log, UIProbe, count_widgets
"""
import os
import time

from PySide6.QtCore import QObject, QEvent

_flag = os.environ.get("ARRANGER_UI_DEBUG", "")
ENABLED = bool(_flag)
VERBOSE = _flag == "verbose"


def log(msg: str) -> None:
    if ENABLED:
        print(f"[UIDBG] {msg}", flush=True)


def count_widgets(widget) -> int:
    """Total descendant QWidgets (a cheap churn proxy)."""
    from PySide6.QtWidgets import QWidget
    try:
        return len(widget.findChildren(QWidget))
    except Exception:
        return -1


class UIProbe(QObject):
    """A single application-wide event filter that tallies Paint / LayoutRequest
    / Resize events per *watched region* (the inspector, the central editor, …).

    Install once on the QApplication; register regions with ``watch(widget,
    name)``.  For every event, the painted widget is mapped to the nearest
    watched ancestor, so leaf-widget paints are attributed to their region.
    Call ``dump(label)`` to print and reset the tallies (do this shortly AFTER a
    refresh so deferred paints are included)."""

    _WATCHED = (QEvent.Type.Paint, QEvent.Type.LayoutRequest, QEvent.Type.Resize)

    def __init__(self):
        super().__init__()
        self._roots = []          # list of (widget, name)
        self._paint = {}
        self._layout = {}
        self._resize = {}

    def watch(self, widget, name: str) -> None:
        if widget is not None:
            self._roots.append((widget, name))

    def _region(self, obj):
        w = obj
        # Bounded walk up the parent chain to the first watched root.
        for _ in range(40):
            if w is None:
                return None
            for root, name in self._roots:
                if w is root:
                    return name
            parent = getattr(w, "parent", None)
            w = parent() if callable(parent) else None
        return None

    def eventFilter(self, obj, ev):
        if ENABLED:
            t = ev.type()
            if t in self._WATCHED:
                region = self._region(obj)
                if region is not None:
                    tbl = (self._paint if t == QEvent.Type.Paint
                           else self._layout if t == QEvent.Type.LayoutRequest
                           else self._resize)
                    tbl[region] = tbl.get(region, 0) + 1
        return False

    def dump(self, label: str) -> None:
        if not ENABLED:
            return
        if self._paint or self._layout or self._resize:
            log(f"{label}: paints={self._paint} layouts={self._layout} "
                f"resizes={self._resize}")
        self._paint.clear()
        self._layout.clear()
        self._resize.clear()


class Timer:
    """Context manager that logs elapsed ms under a label (debug-only)."""
    def __init__(self, label):
        self.label = label
        self.t0 = 0.0

    def __enter__(self):
        self.t0 = time.perf_counter()
        return self

    def __exit__(self, *exc):
        if ENABLED:
            log(f"{self.label}: {(time.perf_counter() - self.t0) * 1e3:.1f} ms")
        return False

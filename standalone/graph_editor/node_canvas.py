"""Node graph canvas widget.

A QWidget that renders and interacts with a GraphModel.  Handles:
  - Pan (middle-mouse or click-drag on empty space)
  - Zoom (mouse wheel)
  - Node drag
  - Marquee selection
  - Click-drag port-to-port connection
  - Right-click on connection to remove
  - Delete key to remove selected nodes
  - Node body click to select; shift-click to add/remove
  - Node minimize/maximize toggle button
  - Per-node settings widgets embedded inline
  - Context menu on node body (reserved; currently "Set as default synth" for synths)

Coordinate spaces:
  scene  – logical coordinates stored in GraphNode.x / .y
  view   – screen pixels; scene_to_view / view_to_scene convert between them

Each node occupies a scene rectangle computed by _node_rect().
Port circles sit on the left (inputs) and right (outputs) edges of that rect.
"""

from __future__ import annotations

import math
from typing import Optional, Callable

from PySide6.QtWidgets import (
    QWidget, QSizePolicy, QMenu,
    QGraphicsScene, QGraphicsView, QFrame,
)
from PySide6.QtCore import Qt, QPointF, QRectF, QPoint, Signal, QTimer
from PySide6.QtGui import (
    QPainter, QPen, QBrush, QColor, QPainterPath, QFont,
    QFontMetrics, QMouseEvent, QWheelEvent, QKeyEvent,
    QCursor, QAction,
)

from .graph_model import GraphModel, GraphNode, GraphConnection, PortDef, PortType
from .param_widgets import SmartFloatWidget, XYPadWidget


# ---------------------------------------------------------------------------
# Visual constants
# ---------------------------------------------------------------------------

NODE_W          = 180     # base node width (scene units)
NODE_W_WIDE     = 460     # wider width for two-column parameter nodes
                          # (each column ~220px so the label + adaptive slider +
                          # spinbox fit without the edit box clipping the edge)
NODE_HEADER_H   = 26      # title bar height
PORT_ROW_H      = 16      # height per port row (compact)
PORT_R          = 5       # port circle radius (smaller = more compact)
SETTINGS_PAD    = 4       # padding inside settings area
MIN_BUTTON_W    = 16      # minimize toggle button width
MIN_BUTTON_H    = 13
TWO_COL_THRESHOLD = 6     # param count above which two-column layout kicks in
ZOOM_HIDE_SCALE = 0.75    # hide settings widgets below this zoom level

# Colours
C_BG            = QColor("#0d1117")
C_GRID          = QColor("#1c2333")
C_NODE_BG       = QColor("#1a2236")
C_NODE_BORDER   = QColor("#2a3a5c")
C_NODE_SEL      = QColor("#3a7bd5")
C_NODE_HEADER   = {
    "track_source":        QColor("#1a3a5c"),
    "midi_source":         QColor("#1a4a5c"),   # teal — external MIDI input
    "control_source":      QColor("#2a3a1c"),
    "fluidsynth":          QColor("#3a1a4a"),
    "sine":                QColor("#3a2a1a"),
    "sampler":             QColor("#1a3a3a"),
    "mixer":               QColor("#1a2a3a"),
    "output":              QColor("#0d2a1a"),
    "split_stereo":        QColor("#1a2a2a"),
    "merge_stereo":        QColor("#1a2a2a"),
    "note_gate":           QColor("#2a1a3a"),
    "pattern_source":      QColor("#3a2a0a"),   # warm dark amber
    "beat_pattern_source": QColor("#3a1a0a"),   # darker amber
}
C_NODE_HEADER_DEFAULT = QColor("#1a2a3a")

C_PORT = {
    PortType.MIDI:       QColor("#f9ca24"),
    PortType.AUDIO:      QColor("#6bcb77"),
    PortType.AUDIO_MONO: QColor("#a8e6a3"),   # lighter green — single channel
    PortType.CONTROL:    QColor("#4d96ff"),
    PortType.PATTERN:    QColor("#fa8072"),   # salmon — pattern data
}
C_PORT_HOVER    = QColor("#ffffff")
C_WIRE          = QColor("#4d96ff")
C_WIRE_AUDIO    = QColor("#6bcb77")
C_WIRE_MIDI     = QColor("#f9ca24")
C_WIRE_PREVIEW  = QColor("#aaaaaa")
C_MARQUEE_FILL  = QColor(61, 122, 213, 40)
C_MARQUEE_LINE  = QColor("#3a7bd5")
C_TEXT          = QColor("#e6e6e6")
C_TEXT_DIM      = QColor("#888888")
C_DEFAULT_BADGE = QColor("#f9ca24")


# ---------------------------------------------------------------------------
# Scaled widget view — wraps a settings QWidget in a QGraphicsProxyWidget
# so it scales visually (and interactively) with the node graph zoom.
# ---------------------------------------------------------------------------

class _ScaledWidgetView(QGraphicsView):
    """QGraphicsView that wraps a single QWidget via QGraphicsProxyWidget.

    Calling set_zoom(scale) scales the embedded widget uniformly, making
    sliders, text boxes, etc. grow and shrink with the canvas zoom.
    """

    def __init__(self, widget: QWidget, parent: QWidget = None):
        self._scene = QGraphicsScene()
        super().__init__(self._scene, parent)
        # QGraphicsScene.addWidget() requires a top-level (parentless) widget.
        # Callers often pass widgets created with a parent for ownership; strip
        # it here so the proxy embedding works on all Qt platform back-ends.
        widget.setParent(None)
        self._proxy = self._scene.addWidget(widget)
        self._inner = widget

        self.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.setFrameShape(QFrame.NoFrame)
        self.setStyleSheet("background: transparent; border: none;")
        self.setRenderHint(QPainter.Antialiasing)
        self.setAttribute(Qt.WA_TranslucentBackground)
        self.viewport().setStyleSheet("background: transparent;")
        # Anchor scene content to top-left so high-DPI viewport
        # sizing doesn't shift the proxy widget away from (0,0).
        self.setAlignment(Qt.AlignLeft | Qt.AlignTop)

    def set_zoom(self, scale: float, avail_width: float) -> tuple[int, int]:
        """Apply zoom and compute the view-space size.

        Returns (width, height) in view pixels.  The caller is responsible
        for positioning and sizing this widget via setGeometry() so that
        position and size are applied atomically (avoids a deferred-layout
        race on some Qt platform back-ends).
        """
        self.resetTransform()
        self.scale(scale, scale)
        self._inner.setFixedWidth(int(avail_width))
        base_h = self._inner.sizeHint().height()
        self.setSceneRect(0, 0, avail_width, base_h)
        return int(avail_width * scale), int(base_h * scale)

    def sizeHint(self):
        """Return the inner widget's unscaled size hint."""
        return self._inner.sizeHint()

    def wheelEvent(self, event: QWheelEvent) -> None:
        # Forward to parent canvas for zoom instead of scrolling
        event.ignore()


# ---------------------------------------------------------------------------
# Hit-test result
# ---------------------------------------------------------------------------

class _Hit:
    NONE        = "none"
    NODE_BODY   = "node_body"
    NODE_HEADER = "node_header"   # for drag
    PORT        = "port"
    WIRE        = "wire"
    MIN_BUTTON  = "min_button"

    def __init__(self, kind=NONE, node: GraphNode = None,
                 port: PortDef = None, conn: GraphConnection = None):
        self.kind = kind
        self.node = node
        self.port = port          # PortDef
        self.conn = conn          # GraphConnection


# ---------------------------------------------------------------------------
# Node graph canvas
# ---------------------------------------------------------------------------

class NodeGraphCanvas(QWidget):
    """Interactive node graph editor canvas.

    Signals:
      graph_changed()       – emitted whenever the model is mutated
      node_settings_needed(GraphNode)  – reserved for future settings dialogs
    """

    graph_changed = Signal()
    node_right_clicked = Signal(object, QPoint)   # (GraphNode, global_pos)
    param_changed = Signal(str, str, float)        # (node_id, param_id, value) — low-latency path
    selection_changed = Signal(object)             # primary selected GraphNode, or None

    def __init__(self, model: GraphModel, parent=None,
                 settings_factory: Callable = None):
        """
        settings_factory(node, parent) -> QWidget | None
            If provided, called to create an inline settings widget for a node.
            The widget is embedded below the port rows when the node is not
            minimised.  Pass None to use the built-in default widgets.
        """
        super().__init__(parent)
        self.model = model
        self._settings_factory = settings_factory
        self._server_engine = None   # Set by the window after construction
        self._state = None            # Set by the window after construction (AppState)

        self.setFocusPolicy(Qt.StrongFocus)
        self.setMouseTracking(True)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        self.setMinimumSize(400, 300)

        # Viewport transform
        self._origin = QPointF(0.0, 0.0)  # scene point at canvas (0,0)
        self._scale  = 1.0

        # Interaction state
        self._pan_start: Optional[QPointF] = None
        self._pan_origin_start: Optional[QPointF] = None

        self._drag_node: Optional[GraphNode] = None
        self._drag_offset: QPointF = QPointF()

        self._connect_src_node: Optional[GraphNode] = None
        self._connect_src_port: Optional[PortDef]   = None
        self._connect_cursor:   QPointF              = QPointF()

        self._marquee_start: Optional[QPointF] = None
        self._marquee_end:   Optional[QPointF] = None

        self._hover_port_node: Optional[GraphNode] = None
        self._hover_port:      Optional[PortDef]   = None
        self._hover_conn:      Optional[GraphConnection] = None

        self.selected_nodes: set = set()   # node_ids

        # When True, on-canvas param widgets are suppressed because params are
        # edited in the (co-located) inspector instead — nodes become pure
        # layout/wiring. Set by the host when an inspector is available.
        self.params_in_inspector: bool = False

        # Inline settings widgets: node_id → QWidget
        self._settings_widgets: dict = {}
        self._rebuild_settings_widgets()

    # -----------------------------------------------------------------------
    # Public API
    # -----------------------------------------------------------------------

    def set_model(self, model: GraphModel) -> None:
        """Replace the graph model (e.g. after load)."""
        # Remove old settings widgets
        for w in self._settings_widgets.values():
            w.setParent(None)
            w.deleteLater()
        self._settings_widgets.clear()

        self.model = model
        self.selected_nodes.clear()
        self.emit_selection()
        self._rebuild_settings_widgets()
        self.update()

    def frame_all(self) -> None:
        """Zoom/pan to fit all nodes in view."""
        if not self.model.nodes:
            return
        xs = [n.x for n in self.model.nodes]
        ys = [n.y for n in self.model.nodes]
        max_ws = [n.x + self._node_width(n) for n in self.model.nodes]
        max_hs = [n.y + self._node_height(n) for n in self.model.nodes]

        margin = 60
        sx = min(xs) - margin
        sy = min(ys) - margin
        ex = max(max_ws) + margin
        ey = max(max_hs) + margin

        sw, sh = ex - sx, ey - sy
        if sw < 1 or sh < 1:
            return

        scale_x = self.width()  / sw
        scale_y = self.height() / sh
        self._scale = min(scale_x, scale_y, 2.0)
        self._origin = QPointF(sx, sy)
        self.update()

    # -----------------------------------------------------------------------
    # Coordinate helpers
    # -----------------------------------------------------------------------

    def scene_to_view(self, p: QPointF) -> QPointF:
        return QPointF(
            (p.x() - self._origin.x()) * self._scale,
            (p.y() - self._origin.y()) * self._scale,
        )

    def view_to_scene(self, p: QPointF) -> QPointF:
        return QPointF(
            p.x() / self._scale + self._origin.x(),
            p.y() / self._scale + self._origin.y(),
        )

    # -----------------------------------------------------------------------
    # Node geometry (scene units)
    # -----------------------------------------------------------------------

    def _node_width(self, node: GraphNode) -> float:
        # Params live in the inspector → no wide two-column body to fit.
        if self.params_in_inspector:
            return NODE_W
        view = self._settings_widgets.get(node.node_id)
        if view is not None:
            inner = getattr(view, '_inner', view)
            if getattr(inner, '_two_column', False):
                return NODE_W_WIDE
        return NODE_W

    def _node_height(self, node: GraphNode) -> float:
        if node.minimised:
            return NODE_HEADER_H
        vis = node.visible_ports()
        n_in  = len([p for p in vis if not p.is_output])
        n_out = len([p for p in vis if p.is_output])
        # Settings are interleaved between the two port columns, not stacked below.
        # Node height = header + max(ports, 1) rows + small bottom pad + settings.
        n_ports = max(n_in, n_out, 1)
        port_h = n_ports * PORT_ROW_H + SETTINGS_PAD * 2
        settings_h = self._settings_height(node)
        return NODE_HEADER_H + port_h + settings_h

    def _settings_height(self, node: GraphNode) -> float:
        # Params live in the inspector → nodes reserve no on-canvas settings space.
        if self.params_in_inspector:
            return 0
        view = self._settings_widgets.get(node.node_id)
        if view is None:
            return 0
        # Use the inner widget's unscaled sizeHint for scene-space height
        inner = getattr(view, '_inner', view)
        return inner.sizeHint().height() + SETTINGS_PAD

    def _node_rect(self, node: GraphNode) -> QRectF:
        return QRectF(node.x, node.y, self._node_width(node), self._node_height(node))

    def _port_scene_pos(self, node: GraphNode, port: PortDef) -> QPointF:
        """Centre of a port circle in scene coordinates.

        For minimised nodes all ports converge to the midpoint of the header
        edge so wires land cleanly on the collapsed box.
        """
        rect = self._node_rect(node)

        if node.minimised:
            # All wires land on the left/right midpoint of the header
            mid_y = rect.top() + NODE_HEADER_H / 2
            if port.is_output:
                return QPointF(rect.right(), mid_y)
            else:
                return QPointF(rect.left(), mid_y)

        ins  = [p for p in node.visible_ports() if not p.is_output]
        outs = [p for p in node.visible_ports() if p.is_output]
        port_area_top = rect.top() + NODE_HEADER_H + SETTINGS_PAD

        if port.is_output:
            idx = outs.index(port) if port in outs else 0
            y = port_area_top + idx * PORT_ROW_H + PORT_ROW_H / 2
            return QPointF(rect.right(), y)
        else:
            idx = ins.index(port) if port in ins else 0
            y = port_area_top + idx * PORT_ROW_H + PORT_ROW_H / 2
            return QPointF(rect.left(), y)

    # -----------------------------------------------------------------------
    # Hit testing
    # -----------------------------------------------------------------------

    def _hit_test(self, scene_pos: QPointF) -> _Hit:
        # Test ports first (priority over body)
        for node in reversed(self.model.nodes):
            if node.minimised:
                # Still test minimize button
                r = self._node_rect(node)
                mb = self._min_button_rect(r)
                if mb.contains(scene_pos):
                    return _Hit(_Hit.MIN_BUTTON, node)
                # Header drag only
                header = QRectF(r.left(), r.top(), r.width(), NODE_HEADER_H)
                if header.contains(scene_pos):
                    return _Hit(_Hit.NODE_HEADER, node)
                continue

            for port in node.visible_ports():
                pp = self._port_scene_pos(node, port)
                if (scene_pos - pp).manhattanLength() <= PORT_R * 2.2:
                    return _Hit(_Hit.PORT, node, port)

        for node in reversed(self.model.nodes):
            r = self._node_rect(node)
            mb = self._min_button_rect(r)
            if mb.contains(scene_pos):
                return _Hit(_Hit.MIN_BUTTON, node)
            if r.contains(scene_pos):
                return _Hit(_Hit.NODE_BODY, node)

        # Test wires
        for conn in self.model.connections:
            if self._wire_hit(conn, scene_pos):
                return _Hit(_Hit.WIRE, conn=conn)

        return _Hit()

    def _min_button_rect(self, node_rect: QRectF) -> QRectF:
        return QRectF(
            node_rect.right() - MIN_BUTTON_W - 4,
            node_rect.top() + (NODE_HEADER_H - MIN_BUTTON_H) / 2,
            MIN_BUTTON_W, MIN_BUTTON_H,
        )

    def _wire_hit(self, conn: GraphConnection, pos: QPointF, thresh: float = 6.0) -> bool:
        src_node = self.model.get_node(conn.from_node)
        dst_node = self.model.get_node(conn.to_node)
        if not src_node or not dst_node:
            return False
        sp = self._find_port(src_node, conn.from_port)
        dp = self._find_port(dst_node, conn.to_port)
        if not sp or not dp:
            return False
        p0 = self._port_scene_pos(src_node, sp)
        p1 = self._port_scene_pos(dst_node, dp)
        return _point_to_bezier_dist(pos, p0, p1) < thresh

    def _find_port(self, node: GraphNode, port_id: str) -> Optional[PortDef]:
        return next((p for p in node.ports() if p.port_id == port_id), None)

    # -----------------------------------------------------------------------
    # Settings widgets
    # -----------------------------------------------------------------------

    def _rebuild_settings_widgets(self) -> None:
        """Create inline settings widgets for all nodes."""
        # Remove any whose node no longer exists
        live_ids = {n.node_id for n in self.model.nodes}
        for nid in list(self._settings_widgets.keys()):
            if nid not in live_ids:
                w = self._settings_widgets.pop(nid)
                w.setParent(None)
                w.deleteLater()

        for node in self.model.nodes:
            if node.node_id not in self._settings_widgets:
                self._create_settings_widget(node)

    def _create_settings_widget(self, node: GraphNode) -> None:
        """Create (or recreate) the inline settings widget for a node.

        The raw widget is wrapped in a _ScaledWidgetView so that it scales
        visually with the canvas zoom level.
        """
        # Remove existing if present
        if node.node_id in self._settings_widgets:
            old = self._settings_widgets.pop(node.node_id)
            old.setParent(None)
            old.deleteLater()

        if self._settings_factory:
            w = self._settings_factory(node, self)
        else:
            settings = getattr(self, '_settings', None)
            w = _make_default_settings_widget(node, self, self._on_node_param_changed, settings=settings)

        if w:
            view = _ScaledWidgetView(w, self)
            view.hide()
            self._settings_widgets[node.node_id] = view

    def emit_selection(self) -> None:
        """Emit selection_changed with the single selected node (or None).

        The inspector renders a node only when exactly one is selected; a
        multi-selection or empty selection clears it.
        """
        node = None
        if len(self.selected_nodes) == 1:
            node = self.model.get_node(next(iter(self.selected_nodes)))
        self.selection_changed.emit(node)

    def _on_node_param_changed(self, node_id: str, key: str, value) -> None:
        """Called by inline settings widgets when a param changes."""
        node = self.model.get_node(node_id)
        if node:
            node.params[key] = value
            # Regenerate mixer ports if channel_count changed
            if key == "channel_count":
                self._create_settings_widget(node)
                self.graph_changed.emit()
            else:
                # Emit low-latency set_param for numeric values so the audio
                # thread sees the change immediately.  Skip graph_changed for
                # numeric params to avoid a full graph rebuild that blocks the
                # UI thread and interrupts slider drags.  The graph model
                # already has the new value; mark_dirty() will pick it up the
                # next time a structural change or playback triggers it.
                if isinstance(value, (int, float)):
                    self.param_changed.emit(node_id, key, float(value))
                else:
                    self.graph_changed.emit()
            self.update()

    def _place_settings_widgets(self) -> None:
        """Position settings widgets over their nodes (view space).

        Settings are placed at the bottom of the port area — below all port
        rows — so they sit between the two columns rather than having a
        separate section.

        Widgets are clipped to only show in non-overlapped regions, so that
        painted node bodies from nodes drawn on top properly obscure widgets
        from nodes drawn below.

        When zoomed out past ZOOM_HIDE_SCALE, widgets are hidden since they
        would be too small to interact with.
        """
        from PySide6.QtGui import QRegion

        # Params live in the inspector → keep nodes as pure layout/wiring.
        if self.params_in_inspector:
            for w in self._settings_widgets.values():
                w.hide()
            return

        # Hide all widgets when zoomed out too far to interact
        if self._scale < ZOOM_HIDE_SCALE:
            for w in self._settings_widgets.values():
                w.hide()
            return

        for idx, node in enumerate(self.model.nodes):
            view = self._settings_widgets.get(node.node_id)
            if view is None:
                continue
            if node.minimised:
                view.hide()
                continue
            r = self._node_rect(node)
            node_w = r.width()
            vis = node.visible_ports()
            n_ports = max(len([p for p in vis if not p.is_output]),
                          len([p for p in vis if p.is_output]), 1)
            port_bottom = (r.top() + NODE_HEADER_H + SETTINGS_PAD +
                           n_ports * PORT_ROW_H)

            # Apply zoom to the embedded widget and compute view-space size
            avail_w = node_w - SETTINGS_PAD * 2
            w_width, w_height = view.set_zoom(self._scale, avail_w)

            # Convert scene position to view position and set geometry
            # atomically (separate setFixedSize + move can race on some
            # Qt platform back-ends, leaving the widget stuck at 0,0).
            tl = self.scene_to_view(QPointF(r.left() + SETTINGS_PAD, port_bottom))
            view.setGeometry(int(tl.x()), int(tl.y()), w_width, w_height)
            
            # Compute clipping region: subtract rectangles of all nodes drawn after this one
            # (nodes drawn later appear on top and should obscure this widget)
            clip_region = QRegion(0, 0, w_width, w_height)
            
            for later_node in self.model.nodes[idx + 1:]:
                later_r = self._node_rect(later_node)
                # Convert later node's rect to view space
                later_tl = self.scene_to_view(QPointF(later_r.left(), later_r.top()))
                later_br = self.scene_to_view(QPointF(later_r.right(), later_r.bottom()))
                later_view_rect = QRectF(later_tl, later_br).toRect()
                
                # Convert to widget's local coordinates (relative to this widget's top-left)
                widget_tl = QPointF(int(tl.x()), int(tl.y()))
                local_rect = later_view_rect.translated(-int(widget_tl.x()), -int(widget_tl.y()))
                
                # Subtract this overlapping region
                clip_region = clip_region.subtracted(QRegion(local_rect))
            
            # If completely obscured, hide the widget; otherwise set mask and show
            if clip_region.isEmpty():
                view.hide()
            else:
                view.setMask(clip_region)
                view.show()
                view.raise_()

    # -----------------------------------------------------------------------
    # Paint
    # -----------------------------------------------------------------------

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)

        # Background
        painter.fillRect(self.rect(), C_BG)
        self._draw_grid(painter)

        # Apply transform
        painter.save()
        painter.translate(-self._origin.x() * self._scale,
                          -self._origin.y() * self._scale)
        painter.scale(self._scale, self._scale)

        self._draw_connections(painter)
        if self._connect_src_port is not None:
            self._draw_preview_wire(painter)
        self._draw_nodes(painter)
        self._draw_marquee(painter)

        painter.restore()

        self._place_settings_widgets()

    def _draw_grid(self, painter: QPainter) -> None:
        pen = QPen(C_GRID)
        pen.setWidth(1)
        painter.setPen(pen)
        step = 40 * self._scale
        ox = (-self._origin.x() * self._scale) % step
        oy = (-self._origin.y() * self._scale) % step
        x = ox
        while x < self.width():
            painter.drawLine(int(x), 0, int(x), self.height())
            x += step
        y = oy
        while y < self.height():
            painter.drawLine(0, int(y), self.width(), int(y))
            y += step

    def _draw_connections(self, painter: QPainter) -> None:
        for conn in self.model.connections:
            src = self.model.get_node(conn.from_node)
            dst = self.model.get_node(conn.to_node)
            if not src or not dst:
                continue
            sp = self._find_port(src, conn.from_port)
            dp = self._find_port(dst, conn.to_port)
            if not sp or not dp:
                continue
            p0 = self._port_scene_pos(src, sp)
            p1 = self._port_scene_pos(dst, dp)
            is_hover = (conn is self._hover_conn)
            col = _wire_color(sp.ptype)
            if is_hover:
                col = col.lighter(160)
            pen = QPen(col, 2.0 if not is_hover else 3.0)
            painter.setPen(pen)
            painter.setBrush(Qt.NoBrush)
            painter.drawPath(_bezier_path(p0, p1))

    def _draw_preview_wire(self, painter: QPainter) -> None:
        if not self._connect_src_node:
            return
        p0 = self._port_scene_pos(self._connect_src_node, self._connect_src_port)
        pen = QPen(C_WIRE_PREVIEW, 1.5, Qt.DashLine)
        painter.setPen(pen)
        painter.setBrush(Qt.NoBrush)
        painter.drawPath(_bezier_path(p0, self._connect_cursor))

    def _draw_nodes(self, painter: QPainter) -> None:
        for node in self.model.nodes:
            self._draw_node(painter, node)

    def _draw_node(self, painter: QPainter, node: GraphNode) -> None:
        r = self._node_rect(node)
        is_sel = node.node_id in self.selected_nodes

        # Shadow
        shadow = QPainterPath()
        shadow.addRoundedRect(r.adjusted(3, 3, 3, 3), 6, 6)
        painter.fillPath(shadow, QColor(0, 0, 0, 60))

        # Body
        body_path = QPainterPath()
        body_path.addRoundedRect(r, 6, 6)
        painter.fillPath(body_path, C_NODE_BG)

        # Header
        header_rect = QRectF(r.left(), r.top(), r.width(), NODE_HEADER_H)
        header_path = QPainterPath()
        header_path.addRoundedRect(header_rect, 6, 6)
        # Cover bottom corners of header with square corners
        header_path.addRect(QRectF(r.left(), r.top() + NODE_HEADER_H / 2,
                                   r.width(), NODE_HEADER_H / 2))
        hcol = C_NODE_HEADER.get(node.node_type, C_NODE_HEADER_DEFAULT)
        painter.fillPath(header_path, hcol)

        # Border
        border_pen = QPen(C_NODE_SEL if is_sel else C_NODE_BORDER,
                          2.5 if is_sel else 1.0)
        painter.setPen(border_pen)
        painter.setBrush(Qt.NoBrush)
        painter.drawRoundedRect(r, 6, 6)

        # Clip all subsequent text/drawing to this node's rect to prevent
        # text from a node drawn earlier leaking over nodes drawn on top.
        painter.save()
        clip_path = QPainterPath()
        clip_path.addRoundedRect(r.adjusted(-1, -1, 1, 1), 6, 6)
        painter.setClipPath(clip_path)

        # Title
        font = QFont("Segoe UI", 8)
        font.setBold(True)
        painter.setFont(font)
        painter.setPen(QPen(C_TEXT))
        text_rect = QRectF(r.left() + 8, r.top(), r.width() - MIN_BUTTON_W - 16, NODE_HEADER_H)
        painter.drawText(text_rect, Qt.AlignVCenter | Qt.AlignLeft,
                         node.display_name or node.node_type)

        # Default-synth badge
        if node.is_default_synth:
            badge_r = QRectF(r.left() + 4, r.top() + 4, 6, 6)
            painter.setBrush(QBrush(C_DEFAULT_BADGE))
            painter.setPen(Qt.NoPen)
            painter.drawEllipse(badge_r)

        # Minimize button
        mb = self._min_button_rect(r)
        painter.setBrush(QBrush(QColor("#2a3a5c")))
        painter.setPen(QPen(C_NODE_BORDER))
        painter.drawRoundedRect(mb, 3, 3)
        painter.setPen(QPen(C_TEXT))
        painter.setFont(QFont("Segoe UI", 7))
        painter.drawText(mb, Qt.AlignCenter, "−" if not node.minimised else "+")

        if not node.minimised:
            # Ports
            self._draw_ports(painter, node)

        painter.restore()  # remove clip

    def _draw_ports(self, painter: QPainter, node: GraphNode) -> None:
        r = self._node_rect(node)
        ins  = [p for p in node.visible_ports() if not p.is_output]
        outs = [p for p in node.visible_ports() if p.is_output]
        port_area_top = r.top() + NODE_HEADER_H + SETTINGS_PAD

        font = QFont("Segoe UI", 7)
        painter.setFont(font)

        for i, port in enumerate(ins):
            y = port_area_top + i * PORT_ROW_H + PORT_ROW_H / 2
            cx = r.left()
            is_hover = (self._hover_port_node is node and self._hover_port is port)
            col = C_PORT_HOVER if is_hover else C_PORT[port.ptype]
            painter.setBrush(QBrush(col))
            painter.setPen(QPen(col.darker(120), 1))
            painter.drawEllipse(QPointF(cx, y), PORT_R, PORT_R)
            painter.setPen(QPen(C_TEXT_DIM))
            label_x = cx + PORT_R + 3
            label_w = r.width() / 2 - PORT_R - 8
            painter.drawText(QRectF(label_x, y - PORT_ROW_H / 2, label_w, PORT_ROW_H),
                             Qt.AlignVCenter | Qt.AlignLeft, port.name)

        for i, port in enumerate(outs):
            y = port_area_top + i * PORT_ROW_H + PORT_ROW_H / 2
            cx = r.right()
            is_hover = (self._hover_port_node is node and self._hover_port is port)
            col = C_PORT_HOVER if is_hover else C_PORT[port.ptype]
            painter.setBrush(QBrush(col))
            painter.setPen(QPen(col.darker(120), 1))
            painter.drawEllipse(QPointF(cx, y), PORT_R, PORT_R)
            lbl_w = r.width() / 2 - PORT_R - 8
            painter.setPen(QPen(C_TEXT_DIM))
            painter.drawText(QRectF(cx - lbl_w - PORT_R - 3, y - PORT_ROW_H / 2,
                                    lbl_w, PORT_ROW_H),
                             Qt.AlignVCenter | Qt.AlignRight, port.name)

        # Dim indicator for hidden ports
        all_ports = node.ports()
        n_hidden = len(all_ports) - len(node.visible_ports())
        if n_hidden > 0:
            port_bottom = port_area_top + max(len(ins), len(outs), 1) * PORT_ROW_H
            hint_y = port_bottom - 2
            painter.setPen(QPen(QColor("#444c5e")))
            painter.setFont(QFont("Segoe UI", 6))
            painter.drawText(
                QRectF(r.left() + 4, hint_y - 8, r.width() - 8, 10),
                Qt.AlignRight | Qt.AlignVCenter,
                f"+{n_hidden} hidden ▸"
            )

    def _draw_marquee(self, painter: QPainter) -> None:
        if self._marquee_start is None or self._marquee_end is None:
            return
        r = QRectF(self._marquee_start, self._marquee_end).normalized()
        painter.fillRect(r, C_MARQUEE_FILL)
        painter.setPen(QPen(C_MARQUEE_LINE, 1, Qt.DashLine))
        painter.setBrush(Qt.NoBrush)
        painter.drawRect(r)

    # -----------------------------------------------------------------------
    # Port visibility context menus
    # -----------------------------------------------------------------------

    def _show_port_context_menu(self, node: GraphNode, port: PortDef,
                                 global_pos: QPoint) -> None:
        """Right-click on a port: offer to hide it."""
        menu = QMenu(self)
        lbl = port.name or port.port_id
        act = menu.addAction(f"Hide port  \"{lbl}\"")
        act.triggered.connect(lambda: self._hide_port(node, port))
        menu.exec(global_pos)

    def _show_canvas_context_menu(self, global_pos: QPoint) -> None:
        """Right-click on empty canvas: offer to reveal hidden ports on any node."""
        # Collect all nodes that have hidden ports
        nodes_with_hidden = [
            n for n in self.model.nodes if n.hidden_ports
        ]
        if not nodes_with_hidden:
            return  # nothing to reveal — don't show an empty menu

        menu = QMenu(self)
        menu.addAction("Reveal hidden ports:").setEnabled(False)
        menu.addSeparator()

        for node in nodes_with_hidden:
            all_ports = node.ports()
            hidden = [p for p in all_ports if p.port_id in node.hidden_ports]
            node_name = node.display_name or node.node_type
            node_menu = menu.addMenu(node_name)
            for port in hidden:
                lbl = port.name or port.port_id
                act = node_menu.addAction(f"↩ {lbl}")
                act.triggered.connect(
                    lambda checked=False, n=node, p=port: self._reveal_port(n, p))
            reveal_all = node_menu.addAction("Reveal all")
            reveal_all.triggered.connect(
                lambda checked=False, n=node: self._reveal_all_ports(n))

        menu.exec(global_pos)

    def _hide_port(self, node: GraphNode, port: PortDef) -> None:
        """Hide a port; if it has connections, remove them first."""
        # Remove connections on this port
        to_remove = [
            c for c in self.model.connections
            if (c.from_node == node.node_id and c.from_port == port.port_id) or
               (c.to_node   == node.node_id and c.to_port   == port.port_id)
        ]
        for c in to_remove:
            self.model.remove_connection(c.id)
        node.hidden_ports.add(port.port_id)
        if to_remove:
            self.graph_changed.emit()
        self.update()

    def _reveal_port(self, node: GraphNode, port: PortDef) -> None:
        node.hidden_ports.discard(port.port_id)
        self.update()

    def _reveal_all_ports(self, node: GraphNode) -> None:
        node.hidden_ports.clear()
        self.update()

    # -----------------------------------------------------------------------
    # Mouse events
    # -----------------------------------------------------------------------

    def mousePressEvent(self, event: QMouseEvent) -> None:
        scene_pos = self.view_to_scene(QPointF(event.position()))
        hit = self._hit_test(scene_pos)

        if event.button() == Qt.MiddleButton:
            self._pan_start = QPointF(event.position())
            self._pan_origin_start = QPointF(self._origin)
            self.setCursor(QCursor(Qt.ClosedHandCursor))
            return

        if event.button() == Qt.RightButton:
            if hit.kind == _Hit.WIRE:
                self.model.remove_connection(hit.conn.id)
                self.graph_changed.emit()
                self.update()
            elif hit.kind == _Hit.PORT:
                # Right-click on a port → offer to hide it
                self._show_port_context_menu(hit.node, hit.port,
                                             event.globalPosition().toPoint())
            elif hit.kind in (_Hit.NODE_BODY, _Hit.NODE_HEADER):
                # Emit signal; window can show context menu
                self.node_right_clicked.emit(hit.node, event.globalPosition().toPoint())
            else:
                # Empty canvas right-click → offer to reveal hidden ports
                self._show_canvas_context_menu(event.globalPosition().toPoint())
            return

        if event.button() == Qt.LeftButton:
            if hit.kind == _Hit.MIN_BUTTON:
                hit.node.minimised = not hit.node.minimised
                self._place_settings_widgets()
                self.update()
                return

            if hit.kind == _Hit.PORT:
                # Start connection drag from output ports only
                if hit.port.is_output:
                    self._connect_src_node = hit.node
                    self._connect_src_port = hit.port
                    self._connect_cursor   = scene_pos
                elif hit.port.is_output is False:
                    # Allow dragging from input to start a "reverse" connect
                    # by just picking up existing connection if any
                    existing = next(
                        (c for c in self.model.connections
                         if c.to_node == hit.node.node_id and c.to_port == hit.port.port_id),
                        None
                    )
                    if existing:
                        src = self.model.get_node(existing.from_node)
                        src_port = self._find_port(src, existing.from_port)
                        self.model.remove_connection(existing.id)
                        self._connect_src_node = src
                        self._connect_src_port = src_port
                        self._connect_cursor   = scene_pos
                        self.graph_changed.emit()
                return

            if hit.kind in (_Hit.NODE_BODY, _Hit.NODE_HEADER):
                node = hit.node
                # Bring clicked node to front by moving it to end of list
                # (last node is drawn last = on top)
                if node in self.model.nodes:
                    self.model.nodes.remove(node)
                    self.model.nodes.append(node)
                if event.modifiers() & Qt.ShiftModifier:
                    if node.node_id in self.selected_nodes:
                        self.selected_nodes.discard(node.node_id)
                    else:
                        self.selected_nodes.add(node.node_id)
                else:
                    if node.node_id not in self.selected_nodes:
                        self.selected_nodes = {node.node_id}
                self._drag_node = node
                self._drag_offset = QPointF(scene_pos.x() - node.x,
                                            scene_pos.y() - node.y)
                self.emit_selection()
                self.update()
                return

            # Empty space: start pan or marquee
            if event.modifiers() & Qt.ShiftModifier:
                self._marquee_start = scene_pos
                self._marquee_end   = scene_pos
            else:
                self.selected_nodes.clear()
                self.emit_selection()
                self._pan_start = QPointF(event.position())
                self._pan_origin_start = QPointF(self._origin)
                self.setCursor(QCursor(Qt.ClosedHandCursor))
            self.update()

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        scene_pos = self.view_to_scene(QPointF(event.position()))

        # Pan
        if self._pan_start is not None:
            delta = event.position() - self._pan_start
            self._origin = QPointF(
                self._pan_origin_start.x() - delta.x() / self._scale,
                self._pan_origin_start.y() - delta.y() / self._scale,
            )
            self.update()
            return

        # Connection drag
        if self._connect_src_port is not None:
            self._connect_cursor = scene_pos
            # Hover highlight
            hit = self._hit_test(scene_pos)
            if hit.kind == _Hit.PORT and not hit.port.is_output:
                self._hover_port_node = hit.node
                self._hover_port      = hit.port
            else:
                self._hover_port_node = None
                self._hover_port      = None
            self.update()
            return

        # Node drag
        if self._drag_node is not None:
            # One delta for the whole selection, computed BEFORE moving anything
            # (the dragged node is itself selected; recomputing per node gave
            # dx=0 to every node iterated after it).
            dx = scene_pos.x() - self._drag_offset.x() - self._drag_node.x
            dy = scene_pos.y() - self._drag_offset.y() - self._drag_node.y
            moved = set()
            for nid in self.selected_nodes:
                n = self.model.get_node(nid)
                if n:
                    n.x += dx
                    n.y += dy
                    moved.add(nid)
            if self._drag_node.node_id not in moved:
                self._drag_node.x += dx
                self._drag_node.y += dy
            self.update()
            return

        # Marquee
        if self._marquee_start is not None:
            self._marquee_end = scene_pos
            self.update()
            return

        # Hover
        hit = self._hit_test(scene_pos)
        new_hp_node = hit.node if hit.kind == _Hit.PORT else None
        new_hp_port = hit.port if hit.kind == _Hit.PORT else None
        new_hc      = hit.conn if hit.kind == _Hit.WIRE else None
        if (new_hp_node is not self._hover_port_node or
                new_hp_port is not self._hover_port or
                new_hc is not self._hover_conn):
            self._hover_port_node = new_hp_node
            self._hover_port      = new_hp_port
            self._hover_conn      = new_hc
            self.update()

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        scene_pos = self.view_to_scene(QPointF(event.position()))

        if event.button() == Qt.MiddleButton or (
                event.button() == Qt.LeftButton and self._pan_start is not None):
            self._pan_start = None
            self.setCursor(QCursor(Qt.ArrowCursor))
            return

        if event.button() == Qt.LeftButton:
            # Finish connection
            if self._connect_src_port is not None:
                hit = self._hit_test(scene_pos)
                if hit.kind == _Hit.PORT and not hit.port.is_output:
                    src_port = self._connect_src_port
                    dst_port = hit.port
                    # Type check: MIDI→MIDI, AUDIO→AUDIO, CONTROL→CONTROL
                    if src_port.ptype == dst_port.ptype:
                        from .graph_model import GraphConnection
                        conn = GraphConnection(
                            from_node=self._connect_src_node.node_id,
                            from_port=src_port.port_id,
                            to_node=hit.node.node_id,
                            to_port=dst_port.port_id,
                        )
                        if self.model.add_connection(conn):
                            self.graph_changed.emit()
                self._connect_src_node = None
                self._connect_src_port = None
                self._hover_port_node  = None
                self._hover_port       = None
                self.update()
                return

            # Finish node drag
            if self._drag_node is not None:
                self._drag_node = None
                self.graph_changed.emit()
                return

            # Finish marquee
            if self._marquee_start is not None:
                mrect = QRectF(self._marquee_start, self._marquee_end).normalized()
                add_mode = bool(event.modifiers() & Qt.ShiftModifier)
                if not add_mode:
                    self.selected_nodes.clear()
                for node in self.model.nodes:
                    if self._node_rect(node).intersects(mrect):
                        self.selected_nodes.add(node.node_id)
                self._marquee_start = None
                self._marquee_end   = None
                self.emit_selection()
                self.update()
                return

    def wheelEvent(self, event: QWheelEvent) -> None:
        delta = event.angleDelta().y()
        factor = 1.12 if delta > 0 else 1 / 1.12
        mouse_scene = self.view_to_scene(QPointF(event.position()))
        self._scale = max(0.15, min(4.0, self._scale * factor))
        # Keep mouse point fixed
        self._origin = QPointF(
            mouse_scene.x() - event.position().x() / self._scale,
            mouse_scene.y() - event.position().y() / self._scale,
        )
        self.update()

    # -----------------------------------------------------------------------
    # Keyboard
    # -----------------------------------------------------------------------

    def keyPressEvent(self, event: QKeyEvent) -> None:
        if event.key() == Qt.Key_Delete and self.selected_nodes:
            # Don't allow deleting track_source nodes (managed by app)
            to_del = [nid for nid in self.selected_nodes
                      if (n := self.model.get_node(nid)) and
                         n.node_type not in ("track_source",)]
            for nid in to_del:
                self.model.remove_node(nid)
                # Remove the inline settings widget so it doesn't linger on screen
                w = self._settings_widgets.pop(nid, None)
                if w:
                    w.setParent(None)
                    w.deleteLater()
            self.selected_nodes -= set(to_del)
            if to_del:
                self.graph_changed.emit()
            self.update()
        elif event.key() == Qt.Key_F:
            self.frame_all()
        else:
            super().keyPressEvent(event)


# ---------------------------------------------------------------------------
# Default inline settings widgets
# ---------------------------------------------------------------------------

def _resolve_canvas(parent, canvas):
    """Find the owning NodeGraphCanvas for a settings panel.

    Prefer an explicitly-passed ``canvas`` (the inspector builds node panels with
    a non-canvas parent, so the walk-up below can't reach it). Fall back to
    walking the widget parent chain (the in-canvas inline-panel path)."""
    if canvas is not None:
        return canvas
    w = parent
    while w is not None and not isinstance(w, NodeGraphCanvas):
        w = w.parent()
    return w if isinstance(w, NodeGraphCanvas) else None


def _resolve_state(parent, state, canvas=None):
    """Find the AppState for a settings panel.

    Prefer an explicitly-passed ``state``; otherwise read ``_state`` off the
    resolved canvas (explicit ``canvas`` or a parent-chain walk-up)."""
    if state is not None:
        return state
    return getattr(_resolve_canvas(parent, canvas), '_state', None)


def _make_default_settings_widget(node: GraphNode, parent, on_change: Callable,
                                  settings=None, force_single_col: bool = False,
                                  state=None, canvas=None):
    """Build a compact inline settings panel for a node type.

    Returns None if this node type has no settings.
    """
    from PySide6.QtWidgets import (
        QWidget, QFormLayout, QLabel, QDoubleSpinBox, QSpinBox,
        QLineEdit, QPushButton, QHBoxLayout, QSlider,
    )
    from PySide6.QtCore import Qt as _Qt

    t = node.node_type

    if t == "midi_source":
        w = QWidget(parent)
        w.setStyleSheet("background: transparent; color: #ccc;")
        lay = QFormLayout(w)
        lay.setContentsMargins(4, 2, 4, 2)
        lay.setSpacing(3)

        # MIDI device selector (read available ports via rtmidi)
        from PySide6.QtWidgets import QComboBox
        device_combo = QComboBox()
        device_combo.setStyleSheet(
            "background: #0d1117; color: #ccc; border: 1px solid #2a3a5c;")
        current_device = node.params.get("midi_device", "")

        try:
            import rtmidi
            _mi = rtmidi.MidiIn()
            ports = _mi.get_ports()
            del _mi
        except Exception:
            ports = []

        device_combo.addItem("(none)")
        for p in ports:
            device_combo.addItem(p)
        if current_device and current_device in ports:
            device_combo.setCurrentText(current_device)

        def _on_device(text):
            on_change(node.node_id, "midi_device", text if text != "(none)" else "")
        device_combo.currentTextChanged.connect(_on_device)
        lay.addRow(QLabel("Device:"), device_combo)

        # MIDI channel filter (0 = all channels)
        ch_spin = QSpinBox()
        ch_spin.setRange(0, 16)
        ch_spin.setSpecialValueText("All")
        ch_spin.setValue(node.params.get("midi_channel", 0))
        ch_spin.setStyleSheet(
            "background: #0d1117; color: #ccc; border: 1px solid #2a3a5c;")
        ch_spin.setToolTip("0 = all channels; 1-16 = specific channel")
        ch_spin.valueChanged.connect(
            lambda v: on_change(node.node_id, "midi_channel", v))
        lay.addRow(QLabel("Channel:"), ch_spin)

        info = QLabel("Active: No")
        info.setStyleSheet("color: #888;")
        info.setObjectName("midi_source_status")
        lay.addRow(info)

        return w

    if t == "note_gate":
        from PySide6.QtWidgets import QComboBox
        from .graph_model import midi_note_name, midi_pitch_from_name, NOTE_GATE_MODES

        w = QWidget(parent)
        w.setStyleSheet("background: transparent; color: #ccc;")
        lay = QFormLayout(w)
        lay.setContentsMargins(4, 2, 4, 2)
        lay.setSpacing(3)

        # Mode dropdown
        mode_combo = QComboBox()
        mode_combo.addItems(NOTE_GATE_MODES)
        mode_combo.setCurrentIndex(node.params.get("gate_mode", 0))
        mode_combo.setStyleSheet(
            "background: #0d1117; color: #ccc; border: 1px solid #2a3a5c;")
        mode_combo.currentIndexChanged.connect(
            lambda i: on_change(node.node_id, "gate_mode", i))
        lay.addRow(QLabel("Mode:"), mode_combo)

        # Build note-name list for the combo boxes (C-1 to G9, all 128 MIDI notes)
        note_names = [midi_note_name(p) for p in range(128)]

        # Low note
        lo_combo = QComboBox()
        lo_combo.addItems(note_names)
        lo_combo.setCurrentIndex(node.params.get("pitch_lo", 0))
        lo_combo.setStyleSheet(
            "background: #0d1117; color: #ccc; border: 1px solid #2a3a5c;")
        lo_combo.currentIndexChanged.connect(
            lambda i: on_change(node.node_id, "pitch_lo", i))
        lay.addRow(QLabel("Lo note:"), lo_combo)

        # High note
        hi_combo = QComboBox()
        hi_combo.addItems(note_names)
        hi_combo.setCurrentIndex(node.params.get("pitch_hi", 127))
        hi_combo.setStyleSheet(
            "background: #0d1117; color: #ccc; border: 1px solid #2a3a5c;")
        hi_combo.currentIndexChanged.connect(
            lambda i: on_change(node.node_id, "pitch_hi", i))
        lay.addRow(QLabel("Hi note:"), hi_combo)

        return w

    if t in ("mixer", "output"):
        w = QWidget(parent)
        w.setStyleSheet("background: transparent; color: #ccc;")
        lay = QFormLayout(w)
        lay.setContentsMargins(4, 2, 4, 2)
        lay.setSpacing(3)
        spin = QSpinBox()
        spin.setRange(1, 16)
        spin.setValue(node.params.get("channel_count", 2))
        spin.setStyleSheet("background: #0d1117; color: #ccc; border: 1px solid #2a3a5c;")
        spin.setMaximumWidth(60)
        spin.valueChanged.connect(
            lambda v: on_change(node.node_id, "channel_count", v))
        lay.addRow(QLabel("Inputs:"), spin)
        # Per-channel gain sliders
        ch_count = node.params.get("channel_count", 2)
        for i in range(ch_count):
            sld = QSlider(_Qt.Horizontal)
            sld.setRange(0, 100)
            sld.setValue(int(node.params.get(f"gain_{i}", 1.0) * 100))
            sld.setStyleSheet("color: #6bcb77;")
            sld.valueChanged.connect(
                lambda v, idx=i: on_change(node.node_id, f"gain_{idx}", v / 100.0))
            lay.addRow(QLabel(f"Ch {i}:"), sld)
        return w

    if t == "sine":
        w = QWidget(parent)
        w.setStyleSheet("background: transparent; color: #ccc;")
        lay = QFormLayout(w)
        lay.setContentsMargins(4, 2, 4, 2)
        spin = QDoubleSpinBox()
        spin.setRange(0.0, 1.0)
        spin.setSingleStep(0.01)
        spin.setDecimals(2)
        spin.setValue(node.params.get("gain", 0.15))
        spin.setStyleSheet("background: #0d1117; color: #ccc; border: 1px solid #2a3a5c;")
        spin.setMaximumWidth(70)
        spin.valueChanged.connect(
            lambda v: on_change(node.node_id, "gain", v))
        lay.addRow(QLabel("Gain:"), spin)
        return w

    # track_source, control_source, unknown: no settings
    # Pattern source nodes: pattern picker dropdown
    if t in ("pattern_source", "beat_pattern_source"):
        st = _resolve_state(parent, state, canvas)
        if st is not None:
            return _make_pattern_source_widget(node, st, parent, on_change)
        return None

    # Plugin-backed nodes: auto-generate from descriptor
    from .graph_model import get_plugin_descriptor
    desc = get_plugin_descriptor(t)
    if desc:
        # Special-case: control_monitor gets a live sparkline widget
        if t in ("builtin.control_monitor", "control_monitor"):
            return _make_control_monitor_widget(
                node, parent, canvas=_resolve_canvas(parent, canvas))
        return _make_plugin_settings_widget(
            node, desc, parent, on_change, settings=settings,
            force_single_col=force_single_col,
            state=_resolve_state(parent, state, canvas))
    return None


def _make_pattern_source_widget(node: GraphNode, state, parent, on_change: Callable):
    """Inline settings panel for pattern_source and beat_pattern_source nodes.

    Shows a dropdown for selecting a pattern from the current AppState.
    Calls update_pattern_source_node() and fires on_change to push the graph.
    """
    from PySide6.QtWidgets import QWidget, QVBoxLayout, QLabel, QComboBox
    from .graph_model import update_pattern_source_node

    is_beat = node.node_type == "beat_pattern_source"
    items   = state.beat_patterns if is_beat else state.patterns

    w = QWidget(parent)
    w.setStyleSheet("background: transparent; color: #ccc;")
    lay = QVBoxLayout(w)
    lay.setContentsMargins(4, 2, 4, 4)
    lay.setSpacing(2)

    lbl = QLabel("Beat Pattern:" if is_beat else "Pattern:")
    lbl.setStyleSheet("color: #aaa; font-size: 9px;")
    lay.addWidget(lbl)

    combo = QComboBox()
    combo.setStyleSheet(
        "background: #0d1117; color: #ccc; border: 1px solid #2a3a5c; font-size: 9px;")

    selected_id = node.params.get("_pattern_id")
    sel_idx = 0
    for i, pat in enumerate(items):
        combo.addItem(pat.name, pat.id)
        if pat.id == selected_id:
            sel_idx = i
    if combo.count() > 0:
        combo.setCurrentIndex(sel_idx)

    def _on_select(idx):
        pat_id = combo.itemData(idx)
        if pat_id is None:
            return
        if update_pattern_source_node(node, pat_id, state):
            on_change(node.node_id, "_pattern_id", pat_id)

    combo.currentIndexChanged.connect(_on_select)
    lay.addWidget(combo)
    return w


def _make_control_monitor_widget(node: GraphNode, parent, canvas=None) -> "QWidget":
    """Live scrolling sparkline for a control_monitor node.

    Polls the server every 100 ms via the canvas's server_engine reference.
    The canvas is captured explicitly because the widget is reparented into a
    QGraphicsScene (so ``parent()`` no longer reaches it) and the inspector
    builds it with a non-canvas parent (so the parent chain doesn't either).
    """
    if canvas is None:
        canvas = _resolve_canvas(parent, None)
    from PySide6.QtWidgets import QWidget
    from PySide6.QtCore import QTimer, Qt as _Qt
    from PySide6.QtGui import QPainter, QPen, QColor, QFont

    PLOT_H = 60   # pixel height of the sparkline

    class SparklineWidget(QWidget):
        def __init__(self, parent_widget):
            super().__init__(parent_widget)
            self._data: list = []
            self._range = (0.0, 1.0)
            self.setFixedHeight(PLOT_H + 20)  # +20 for labels
            self.setStyleSheet("background: #0d1117; border: 1px solid #1c2333; border-radius: 3px;")

            self._timer = QTimer(self)
            self._timer.setInterval(100)
            self._timer.timeout.connect(self._poll)
            self._timer.start()

        def _poll(self):
            # Use the captured canvas (see docstring): neither parent() nor the
            # build-time parent reliably reaches the canvas in all host views.
            if canvas is None:
                return
            server_engine = getattr(canvas, '_server_engine', None)
            if server_engine is None:
                return
            try:
                data = server_engine.get_node_data(node.node_id, "history")
            except Exception:
                return
            if data:
                self._data = data[-256:]  # keep latest 256 points
                mn, mx = min(self._data), max(self._data)
                span = mx - mn
                if span < 0.001:
                    span = 1.0
                    mn -= 0.5
                self._range = (mn - span * 0.05, mx + span * 0.05)
                self.update()

        def sizeHint(self):
            from PySide6.QtCore import QSize
            return QSize(160, PLOT_H + 20)

        def paintEvent(self, event):
            p = QPainter(self)
            p.setRenderHint(QPainter.Antialiasing)
            w, h = self.width(), self.height()
            plot_h = h - 18
            p.fillRect(self.rect(), QColor("#0d1117"))

            if not self._data:
                p.setPen(QPen(QColor("#444c5e")))
                p.setFont(QFont("Segoe UI", 7))
                p.drawText(self.rect(), _Qt.AlignCenter, "no data")
                return

            lo, hi = self._range
            span = hi - lo if hi != lo else 1.0

            def y_for(v):
                return plot_h - int((v - lo) / span * (plot_h - 4)) - 2

            # Grid lines
            p.setPen(QPen(QColor("#1c2333")))
            for frac in (0.0, 0.25, 0.5, 0.75, 1.0):
                yg = plot_h - int(frac * (plot_h - 4)) - 2
                p.drawLine(0, yg, w, yg)

            # Zero line (if in range)
            if lo < 0 < hi:
                y0 = y_for(0)
                p.setPen(QPen(QColor("#2a3a5c"), 1, _Qt.DashLine))
                p.drawLine(0, y0, w, y0)

            # Sparkline
            n = len(self._data)
            pen = QPen(QColor("#4d96ff"), 1.5)
            p.setPen(pen)
            for i in range(1, n):
                x0 = int((i - 1) / max(n - 1, 1) * (w - 2)) + 1
                x1 = int(i / max(n - 1, 1) * (w - 2)) + 1
                p.drawLine(x0, y_for(self._data[i - 1]),
                           x1, y_for(self._data[i]))

            # Latest value dot
            latest = self._data[-1]
            xd = w - 3
            yd = y_for(latest)
            p.setBrush(_Qt.white)
            p.setPen(_Qt.NoPen)
            p.drawEllipse(xd - 2, yd - 2, 5, 5)

            # Value labels
            p.setPen(QPen(QColor("#888")))
            p.setFont(QFont("Segoe UI", 6))
            p.drawText(2, plot_h + 14,
                       f"min {min(self._data):.3f}  "
                       f"max {max(self._data):.3f}  "
                       f"now {latest:.3f}")

        def hideEvent(self, event):
            self._timer.stop()
            super().hideEvent(event)

        def showEvent(self, event):
            self._timer.start()
            super().showEvent(event)

    return SparklineWidget(parent)


# Maps an XY-pad's X-port id onto the config.json block describing its data
# distribution. Only the timbre pad remains; the performance pad was dropped.
_LATENT_BLOCK_FOR = {"style_x": "latent"}

# Cache parsed config.json per (path, mtime) so re-opening the inspector while
# dragging doesn't re-read/re-parse a multi-hundred-KB file every rebuild.
_latent_cfg_cache: dict = {}


def _load_latent_block(node: GraphNode, x_port_id: str):
    """Return the latent config block (extent/anchors/cloud/hull/density) for an
    XY pad, read from ``<model_dir>/config.json``. ``None`` if not a DDSP latent
    pad or the file/block is absent — the pad then renders as a plain pad."""
    block_key = _LATENT_BLOCK_FOR.get(x_port_id)
    if not block_key:
        return None
    mdir = str(node.params.get("model_dir", "") or "")
    if not mdir:
        return None
    import os, json
    path = os.path.join(mdir, "config.json")
    try:
        mtime = os.path.getmtime(path)
    except OSError:
        return None
    cached = _latent_cfg_cache.get(path)
    if cached is None or cached[0] != mtime:
        try:
            with open(path) as f:
                cfg = json.load(f)
        except (OSError, ValueError):
            return None
        _latent_cfg_cache[path] = (mtime, cfg)
        cached = _latent_cfg_cache[path]
    blk = cached[1].get(block_key)
    return blk if isinstance(blk, dict) else None


# Generic driver-port pool exposed by the DDSP plugin (builtin.ddsp). A model
# declares how many it actually uses (and what they mean) via the config.json
# `custom_drivers` block; these ids are the wiring targets for that metadata.
_DRIVER_POOL_IDS = ("driver1", "driver2", "driver3", "driver4")


def _load_custom_drivers(node: GraphNode):
    """Return the ``custom_drivers`` block from ``<model_dir>/config.json`` as a
    dict (with a non-empty ``drivers`` list), or ``None`` when the model doesn't
    advertise one. Detection is config-authoritative — the ONNX ``driver`` input
    is an overridable initializer and never appears in the graph inputs (see
    ARRANGER_CUSTOM_DRIVER.md §4). Shares the latent-config mtime cache."""
    mdir = str(node.params.get("model_dir", "") or "")
    if not mdir:
        return None
    import os, json
    path = os.path.join(mdir, "config.json")
    try:
        mtime = os.path.getmtime(path)
    except OSError:
        return None
    cached = _latent_cfg_cache.get(path)
    if cached is None or cached[0] != mtime:
        try:
            with open(path) as f:
                cfg = json.load(f)
        except (OSError, ValueError):
            return None
        _latent_cfg_cache[path] = (mtime, cfg)
        cached = _latent_cfg_cache[path]
    blk = cached[1].get("custom_drivers")
    if not isinstance(blk, dict):
        return None
    drivers = blk.get("drivers")
    if not isinstance(drivers, list) or not drivers:
        return None
    return blk


def _make_plugin_settings_widget(node: GraphNode, desc: dict, parent, on_change: Callable, settings=None, force_single_col: bool = False, state=None):
    """Auto-generate a settings panel from a plugin descriptor.

    Generates widgets for:
      - Control input ports (based on ControlHint)
      - ConfigParams (file pickers, dropdowns, spinboxes, etc.)

    Uses two-column layout when the total parameter count exceeds
    TWO_COL_THRESHOLD, so that long parameter lists don't produce
    excessively tall nodes.
    """
    from PySide6.QtWidgets import (
        QWidget, QFormLayout, QLabel, QDoubleSpinBox, QSpinBox,
        QLineEdit, QPushButton, QHBoxLayout, QCheckBox, QComboBox,
    )
    from PySide6.QtCore import Qt as _Qt

    ports = desc.get("ports", [])
    config_params = desc.get("config_params", [])

    # Filter to control input ports only
    ctrl_inputs = [p for p in ports
                   if p.get("type") == "control" and p.get("role") == "input"]

    if not ctrl_inputs and not config_params:
        return None

    # Count visible params to decide on two-column layout
    n_visible_config = sum(
        1 for cp in config_params
        if not cp.get("advanced", False) or node.params.get(cp.get("id", ""), cp.get("default", ""))
    )
    n_total = n_visible_config + len(ctrl_inputs)
    # Single-column when hosted in the (narrow) inspector; two-column only on
    # the canvas where horizontal space is cheap.
    use_two_col = (n_total >= TWO_COL_THRESHOLD) and not force_single_col

    w = QWidget(parent)
    w.setStyleSheet("background: transparent; color: #ccc;")
    w._two_column = use_two_col

    if use_two_col:
        outer = QHBoxLayout(w)
        outer.setContentsMargins(4, 2, 4, 2)
        outer.setSpacing(8)
        left_form = QFormLayout()
        left_form.setSpacing(3)
        right_form = QFormLayout()
        right_form.setSpacing(3)
        for _f in (left_form, right_form):
            _f.setFieldGrowthPolicy(QFormLayout.AllNonFixedFieldsGrow)
            _f.setLabelAlignment(_Qt.AlignLeft)
        outer.addLayout(left_form)
        outer.addLayout(right_form)
        _forms = [left_form, right_form]
        _row_counter = [0]

        def _add_row(label, widget):
            _forms[_row_counter[0] % 2].addRow(label, widget)
            _row_counter[0] += 1

        lay = left_form  # fallback reference (unused when two-col)
    else:
        lay = QFormLayout(w)
        lay.setContentsMargins(2, 2, 2, 2)
        lay.setSpacing(3)
        # Let value fields fill the available width instead of being squeezed
        # by long labels — important in the narrow inspector.
        lay.setFieldGrowthPolicy(QFormLayout.AllNonFixedFieldsGrow)
        lay.setLabelAlignment(_Qt.AlignLeft)

        def _add_row(label, widget):
            lay.addRow(label, widget)

    STYLE_ACTIVE = "background: #0d1117; color: #ccc; border: 1px solid #2a3a5c;"
    STYLE_DISABLED = "background: #111; color: #444; border: 1px solid #1a1a1a;"

    import re as _re

    def _short_label(s: str) -> str:
        """Trim a trailing file-extension hint, e.g. 'Scale File (.scl)' →
        'Scale File', so labels don't crowd out the value field."""
        return _re.sub(r'\s*\(\.[^)]*\)\s*$', '', s)

    _ctrl_widgets: dict = {}

    # --- Config params first (file pickers, etc.) ---
    for cp in config_params:
        cp_id = cp.get("id", "")
        cp_display = _short_label(cp.get("display_name", cp_id))
        cp_type = cp.get("type", "string")
        cp_default = cp.get("default", "")
        stored = node.params.get(cp_id, cp_default)

        # DDSP: the loudness floor/ceiling only feed the fallback loudness map.
        # Hide them when the model bundles an expression network and it's enabled
        # (the expression model supersedes that mapping).
        if cp_id in ("loud_floor_db", "loud_ceil_db"):
            import os
            mdir = str(node.params.get("model_dir", "") or "")
            use_expr = node.params.get("use_expression", True)
            use_expr = use_expr not in (False, "false", "False", 0, "0", "")
            if use_expr and mdir and os.path.exists(os.path.join(mdir, "expression.onnx")):
                continue

        # Skip advanced params unless user has set a value
        if cp.get("advanced", False) and not stored:
            continue

        if cp_type == "filepath" or cp_type == "dirpath":
            row = QWidget()
            row_lay = QHBoxLayout(row)
            row_lay.setContentsMargins(0, 0, 0, 0)
            row_lay.setSpacing(3)
            edit = QLineEdit(str(stored))
            edit.setPlaceholderText(cp.get("doc", ""))
            edit.setReadOnly(True)
            edit.setCursorPosition(0)  # show the start of the name, not the tail
            edit.setStyleSheet("color: #aaa; background: #0d1117; border: 1px solid #2a3a5c;")
            row_lay.addWidget(edit)
            browse_btn = QPushButton("…")
            browse_btn.setMaximumWidth(24)
            browse_btn.setStyleSheet("background: #1a2236; color: #ccc;")

            file_filter = cp.get("file_filter", "All Files (*)")
            save_mode = cp.get("save_mode", False)
            is_dir = (cp_type == "dirpath")
            _CP_CATEGORIES = {
                'sf2_path': 'instruments', 'sample_path': 'samples',
                'scl_path': 'scales', 'kbm_path': 'scales',
                'model_dir': 'models', 'output_path': 'midi_capture',
            }
            _cat = _CP_CATEGORIES.get(cp_id, 'node_files')
            def _browse(checked=False, e=edit, cid=cp_id, ff=file_filter, sm=save_mode, dr=is_dir, cat=_cat):
                from PySide6.QtWidgets import QFileDialog
                start = settings.get_recent_dir(cat) if settings else ""
                # Use the canvas's top-level window as parent: the settings
                # widget lives inside a QGraphicsScene (parent was cleared by
                # _ScaledWidgetView), so it can't host a modal dialog.
                dlg_parent = parent.window() if parent else None
                if dr:
                    p = QFileDialog.getExistingDirectory(
                        dlg_parent, f"Select {cp_display}", start,
                        options=QFileDialog.Option.DontUseNativeDialog | QFileDialog.Option.ShowDirsOnly)
                elif sm:
                    p, _ = QFileDialog.getSaveFileName(
                        dlg_parent, f"Select {cp_display}", start, ff,
                        options=QFileDialog.Option.DontUseNativeDialog)
                else:
                    p, _ = QFileDialog.getOpenFileName(
                        dlg_parent, f"Select {cp_display}", start, ff,
                        options=QFileDialog.Option.DontUseNativeDialog)
                if p:
                    if settings:
                        settings.set_recent_dir(cat, p)
                    e.setText(p)
                    on_change(node.node_id, cid, p)
            browse_btn.clicked.connect(_browse)
            row_lay.addWidget(browse_btn)
            _add_row(QLabel(cp_display + ":"), row)

        elif cp_type == "categorical":
            combo = QComboBox()
            combo.setStyleSheet(STYLE_ACTIVE)
            choices = cp.get("choices", [])
            combo.addItems(choices)
            try:
                idx = choices.index(str(stored))
            except ValueError:
                idx = 0
            combo.setCurrentIndex(idx)
            combo.currentTextChanged.connect(
                lambda text, cid=cp_id: on_change(node.node_id, cid, text))
            _add_row(QLabel(cp_display + ":"), combo)

        elif cp_type == "integer":
            # Special handling for automation_track_id: show dropdown of track names
            if cp_id == "automation_track_id":
                # Inspector builds this with a non-canvas parent, so prefer the
                # explicitly-passed state and fall back to the canvas walk-up.
                state = _resolve_state(parent, state)

                if state and hasattr(state, 'automation_tracks'):
                    combo = QComboBox()
                    combo.setStyleSheet(STYLE_ACTIVE)
                    combo.setMaximumWidth(200)
                    
                    # Add "(No automation track)" option
                    combo.addItem("(No automation track)", 0)
                    
                    # Add all automation tracks by name
                    for track in state.automation_tracks:
                        combo.addItem(track.name, track.id)
                    
                    # Select current track
                    current_id = int(stored) if stored else 0
                    for i in range(combo.count()):
                        if combo.itemData(i) == current_id:
                            combo.setCurrentIndex(i)
                            break
                    
                    # Connect to parameter change
                    combo.currentIndexChanged.connect(
                        lambda idx, cid=cp_id, cb=combo: on_change(node.node_id, cid, cb.itemData(idx)))

                    _add_row(QLabel(cp_display + ":"), combo)
                else:
                    # Fallback to spinbox if state not available
                    spin = QSpinBox()
                    spin.setRange(0, 999999)
                    spin.setValue(int(stored) if stored else 0)
                    spin.setStyleSheet(STYLE_ACTIVE)
                    spin.setMaximumWidth(80)
                    spin.valueChanged.connect(
                        lambda v, cid=cp_id: on_change(node.node_id, cid, v))
                    _add_row(QLabel(cp_display + ":"), spin)
            else:
                # Default integer handling
                spin = QSpinBox()
                spin.setRange(0, 999999)
                spin.setValue(int(stored) if stored else 0)
                spin.setStyleSheet(STYLE_ACTIVE)
                spin.setMaximumWidth(80)
                spin.valueChanged.connect(
                    lambda v, cid=cp_id: on_change(node.node_id, cid, v))
                _add_row(QLabel(cp_display + ":"), spin)

        elif cp_type == "bool":
            cb = QCheckBox()
            cb.setChecked(str(stored).lower() in ("1", "true", "yes"))
            cb.setStyleSheet("""
                QCheckBox {
                    color: #ccc;
                }
                QCheckBox::indicator {
                    width: 14px;
                    height: 14px;
                    border: 1px solid #b794f4;
                    border-radius: 3px;
                    background: #0d1117;
                }
                QCheckBox::indicator:checked {
                    background: #b794f4;
                }
                QCheckBox::indicator:hover {
                    border-color: #d4b5ff;
                }
            """)
            cb.toggled.connect(
                lambda checked, cid=cp_id: on_change(node.node_id, cid, 1 if checked else 0))
            _add_row(QLabel(cp_display + ":"), cb)

        elif cp_type == "float":
            spin = QDoubleSpinBox()
            spin.setRange(-1e6, 1e6)
            spin.setValue(float(stored) if stored else 0.0)
            spin.setStyleSheet(STYLE_ACTIVE)
            spin.setMaximumWidth(80)
            spin.valueChanged.connect(
                lambda v, cid=cp_id: on_change(node.node_id, cid, v))
            _add_row(QLabel(cp_display + ":"), spin)

        else:  # string
            edit = QLineEdit(str(stored))
            edit.setStyleSheet(STYLE_ACTIVE)
            edit.textChanged.connect(
                lambda text, cid=cp_id: on_change(node.node_id, cid, text))
            _add_row(QLabel(cp_display + ":"), edit)

    # Detect 2D latent pairs (e.g. style_x/style_y, perf_x/perf_y) so they can
    # render as a single XY pad instead of two sliders — better for sweeping a
    # latent live. A pair is two continuous control inputs whose ids end in
    # "_x"/"_y" sharing a base.
    _ctrl_by_id = {cp.get("id", ""): cp for cp in ctrl_inputs}
    _xy_pair = {}     # x_id -> (x_port, y_port, base_label)
    _xy_skip = set()  # ids consumed by a pad (both x and y)
    for cp in ctrl_inputs:
        xid = cp.get("id", "")
        if xid.endswith("_x") and cp.get("hint", "continuous") == "continuous":
            yid = xid[:-2] + "_y"
            yp = _ctrl_by_id.get(yid)
            if yp is not None and yp.get("hint", "continuous") == "continuous":
                base = cp.get("display_name", xid)
                if base.lower().endswith(" x"):
                    base = base[:-2].strip()
                _xy_pair[xid] = (cp, yp, base)
                _xy_skip.add(xid)
                _xy_skip.add(yid)

    # --- Control input ports ---
    for p in ctrl_inputs:
        pid = p.get("id", "")

        # Custom-driver pool ports are not rendered as anonymous sliders here —
        # they get a dedicated, model-labelled driver row below (or a greyed
        # placeholder when the model advertises none).
        if pid in _DRIVER_POOL_IDS:
            continue

        # DDSP: hide controls that are inert for the currently-loaded model, so the
        # panel doesn't show dead knobs (mirrors the loud_floor/ceil hide above).
        #   - 'attack' is clamped to a declick when an expression net drives the
        #     onset (it only shapes the fallback path) → hide when expression active.
        #   - 'vibrato' is a no-op without an f0 expression net → hide then.
        if pid in ("attack", "vibrato"):
            import os
            mdir = str(node.params.get("model_dir", "") or "")
            use_expr = node.params.get("use_expression", True)
            use_expr = use_expr not in (False, "false", "False", 0, "0", "")
            has = lambda fn: bool(mdir) and os.path.exists(os.path.join(mdir, fn))
            if pid == "attack" and use_expr and has("expression.onnx"):
                continue
            if pid == "vibrato" and not (use_expr and has("f0_expression.onnx")):
                continue

        # 2D latent pair → one XY pad (rendered on the X member; Y is skipped).
        if pid in _xy_skip:
            if pid in _xy_pair:
                xp, yp, base = _xy_pair[pid]
                pad = XYPadWidget(
                    float(xp.get("min", 0.0)), float(xp.get("max", 1.0)),
                    float(yp.get("min", 0.0)), float(yp.get("max", 1.0)),
                    float(node.params.get(xp["id"], xp.get("default", 0.0))),
                    float(node.params.get(yp["id"], yp.get("default", 0.0))),
                    x_label=xp.get("display_name", "X"),
                    y_label=yp.get("display_name", "Y"),
                    latent=_load_latent_block(node, xp["id"]),
                    parent=w)
                pad.xChanged.connect(
                    lambda v, k=xp["id"]: on_change(node.node_id, k, v))
                pad.yChanged.connect(
                    lambda v, k=yp["id"]: on_change(node.node_id, k, v))
                lbl = QLabel(base + ":")
                lbl.setStyleSheet("color: #aaa; font-size: 8px;")
                _add_row(lbl, pad)
                _ctrl_widgets[xp["id"]] = pad
                _ctrl_widgets[yp["id"]] = pad
            continue

        display = _short_label(p.get("display_name", pid))
        hint = p.get("hint", "continuous")
        p_min = float(p.get("min", 0.0))
        p_max = float(p.get("max", 1.0))
        p_def = float(p.get("default", 0.0))
        p_step = float(p.get("step", 0.0))
        choices = p.get("choices", [])
        stored = node.params.get(pid, p_def)

        pid_capture = pid

        if hint == "toggle":
            cb = QCheckBox()
            cb.setChecked(float(stored) > 0.5)
            cb.setStyleSheet("""
                QCheckBox {
                    color: #ccc;
                }
                QCheckBox::indicator {
                    width: 14px;
                    height: 14px;
                    border: 1px solid #b794f4;
                    border-radius: 3px;
                    background: #0d1117;
                }
                QCheckBox::indicator:checked {
                    background: #b794f4;
                }
                QCheckBox::indicator:hover {
                    border-color: #d4b5ff;
                }
            """)
            cb.toggled.connect(
                lambda checked, k=pid_capture: on_change(
                    node.node_id, k, 1.0 if checked else 0.0))
            lbl = QLabel(display + ":")
            lbl.setStyleSheet("color: #aaa; font-size: 8px;")
            _add_row(lbl, cb)
            _ctrl_widgets[pid] = cb

        elif hint in ("categorical", "radio") and choices:
            combo = QComboBox()
            combo.setStyleSheet(STYLE_ACTIVE)
            combo.setMaximumWidth(140)
            for i, ch in enumerate(choices):
                combo.addItem(ch, float(i))
            current_idx = max(0, min(len(choices) - 1, int(round(float(stored)))))
            combo.setCurrentIndex(current_idx)
            combo.currentIndexChanged.connect(
                lambda idx, k=pid_capture: on_change(node.node_id, k, float(idx)))
            lbl = QLabel(display + ":")
            lbl.setStyleSheet("color: #aaa; font-size: 8px;")
            _add_row(lbl, combo)
            _ctrl_widgets[pid] = combo

        elif hint == "integer":
            spin = QSpinBox()
            spin.setRange(int(p_min), int(p_max))
            spin.setValue(int(round(float(stored))))
            if p_step > 0:
                spin.setSingleStep(int(p_step))
            spin.setStyleSheet(STYLE_ACTIVE)
            spin.setMaximumWidth(80)
            spin.valueChanged.connect(
                lambda v, k=pid_capture: on_change(node.node_id, k, float(v)))
            lbl = QLabel(display + ":")
            lbl.setStyleSheet("color: #aaa; font-size: 8px;")
            _add_row(lbl, spin)
            _ctrl_widgets[pid] = spin

        elif hint == "meter":
            # Read-only meter — just show label for now (future: VU bar)
            val_lbl = QLabel(f"{float(stored):.2f}")
            val_lbl.setStyleSheet("color: #6bcb77; font-size: 8px;")
            _add_row(QLabel(display + ":"), val_lbl)

        else:
            # Continuous (default) → SmartFloatWidget with adaptive slider
            widget = SmartFloatWidget(float(stored), p_min, p_max, parent=w)
            widget.valueChanged.connect(
                lambda v, k=pid_capture: on_change(node.node_id, k, v))
            lbl = QLabel(display + ":")
            lbl.setStyleSheet("color: #aaa; font-size: 8px;")
            _add_row(lbl, widget)
            _ctrl_widgets[pid] = widget

    # --- Custom-driver row (DDSP) ---------------------------------------
    # A model-advertised per-frame driver (e.g. didgeridoo wah). The pool of
    # driverN ports always exists on the DDSP node; whether a row is live or
    # greyed depends on the loaded model's custom_drivers block. Each live
    # driver gets a value control (automatable, wired to its driverN port) plus
    # a CC spinbox routing a MIDI controller to it (default = model suggested_cc,
    # or 1). Greyed placeholder when the model advertises none.
    driver_ports = sorted(
        (p for p in ctrl_inputs if p.get("id", "") in _DRIVER_POOL_IDS),
        key=lambda p: p.get("id", ""))
    if driver_ports:
        import json as _json
        cd = _load_custom_drivers(node)
        if cd is None:
            lbl = QLabel("Drivers:")
            lbl.setStyleSheet("color: #555; font-size: 8px;")
            placeholder = QLabel("— none for this model —")
            placeholder.setStyleSheet(
                "color: #555; font-size: 8px; font-style: italic;")
            placeholder.setEnabled(False)
            _add_row(lbl, placeholder)
        else:
            try:
                _cc_map = _json.loads(node.params.get("driver_cc_map", "") or "{}")
                if not isinstance(_cc_map, dict):
                    _cc_map = {}
            except (ValueError, TypeError):
                _cc_map = {}
            for i, dv in enumerate(cd.get("drivers", [])):
                if i >= len(driver_ports):
                    break  # more drivers than the port pool; plugin warns too
                pid = driver_ports[i]["id"]
                did = str(dv.get("id", pid))
                rng = dv.get("range", [0.0, 1.0])
                try:
                    lo, hi = float(rng[0]), float(rng[1])
                except (TypeError, ValueError, IndexError):
                    lo, hi = 0.0, 1.0
                default = float(dv.get("default", 0.5 * (lo + hi)))
                sugg_cc = int(dv.get("suggested_cc", 1))
                stored = float(node.params.get(pid, default))
                # The plugin uses a large-negative "unset" sentinel as the port
                # default; show the model default instead of that raw value.
                if stored <= -1.0e8:
                    stored = default

                val = SmartFloatWidget(stored, lo, hi, parent=w)
                val.valueChanged.connect(
                    lambda v, k=pid: on_change(node.node_id, k, v))

                cc_spin = QSpinBox()
                cc_spin.setRange(0, 127)
                cc_spin.setValue(int(_cc_map.get(did, sugg_cc)))
                cc_spin.setStyleSheet(STYLE_ACTIVE)
                cc_spin.setMaximumWidth(56)
                cc_spin.setToolTip(
                    f"MIDI CC that drives '{did}' live (0 = none/unrouted)")

                def _cc_changed(v, did=did):
                    # Re-read the stored map so each driver's spinbox merges into
                    # the same object instead of clobbering siblings.
                    try:
                        m = _json.loads(node.params.get("driver_cc_map", "") or "{}")
                        if not isinstance(m, dict):
                            m = {}
                    except (ValueError, TypeError):
                        m = {}
                    m[did] = int(v)
                    on_change(node.node_id, "driver_cc_map", _json.dumps(m))

                cc_spin.valueChanged.connect(_cc_changed)

                cont = QWidget(w)
                h = QHBoxLayout(cont)
                h.setContentsMargins(0, 0, 0, 0)
                h.setSpacing(4)
                h.addWidget(val, 1)
                cc_lbl = QLabel("CC")
                cc_lbl.setStyleSheet("color: #777; font-size: 8px;")
                h.addWidget(cc_lbl)
                h.addWidget(cc_spin)

                lbl = QLabel(_short_label(str(dv.get("label", did))) + ":")
                lbl.setStyleSheet("color: #aaa; font-size: 8px;")
                if dv.get("description"):
                    lbl.setToolTip(str(dv["description"]))
                _add_row(lbl, cont)
                _ctrl_widgets[pid] = val

    def refresh_wired_ports(wired: set):
        for sym, widget in _ctrl_widgets.items():
            driven = sym in wired
            
            # SmartFloatWidget / XYPadWidget have a setDriven method
            if isinstance(widget, (SmartFloatWidget, XYPadWidget)):
                widget.setDriven(driven)
            else:
                widget.setEnabled(not driven)
                if hasattr(widget, 'setStyleSheet') and not isinstance(widget, QCheckBox):
                    widget.setStyleSheet(STYLE_DISABLED if driven else STYLE_ACTIVE)

    # Store widget references for external access
    w.refresh_wired_ports = refresh_wired_ports
    w._ctrl_widgets = _ctrl_widgets

    # --- Preset dropdown (inserted at row 0 so it appears above params) ---
    # Setting each mapped widget fires its normal change signal, which calls
    # on_change → _on_node_param_changed → writes node.params and emits the
    # live param_changed for the audio engine. Categorical/integer ports map
    # float preset values through int conversion. The dropdown stays on its
    # placeholder row after selection so subsequent slider drags don't look
    # like they're still "inside" a named preset.
    presets = desc.get("presets", []) or []
    if presets:
        preset_combo = QComboBox()
        preset_combo.setStyleSheet(STYLE_ACTIVE)
        preset_combo.addItem("— Preset —", -1)  # placeholder
        for i, ps in enumerate(presets):
            preset_combo.addItem(ps.get("name", f"Preset {i + 1}"), i)

        def _apply_preset(idx):
            if idx <= 0:
                return
            ps = presets[idx - 1]
            preset_values = ps.get("values", {})
            # Start from every control input port's descriptor default,
            # then overlay the preset's explicit values. This gives each
            # preset full coverage without requiring every port to be
            # listed — ports not in the preset snap back to their
            # default, matching standard DAW preset semantics.
            target: dict[str, float] = {}
            for port in desc.get("ports", []):
                if (port.get("type") == "control"
                        and port.get("role") == "input"):
                    pid = port.get("id")
                    if pid:
                        try:
                            target[pid] = float(port.get("default", 0.0))
                        except (TypeError, ValueError):
                            pass
            for port_id, val in preset_values.items():
                try:
                    target[port_id] = float(val)
                except (TypeError, ValueError):
                    continue
            # Push through the widget + on_change for each port.
            for port_id, fval in target.items():
                widget = _ctrl_widgets.get(port_id)
                if widget is None:
                    continue
                # Different widget classes handle silent setValue
                # differently (SmartFloatWidget is silent by design,
                # QComboBox/QCheckBox/QSpinBox emit on change). Block to
                # unify behavior, then drive on_change explicitly to
                # keep model + audio in sync.
                blocked = widget.blockSignals(True)
                try:
                    if isinstance(widget, QCheckBox):
                        widget.setChecked(fval > 0.5)
                    elif isinstance(widget, QComboBox):
                        widget.setCurrentIndex(
                            max(0, min(widget.count() - 1, int(round(fval)))))
                    elif isinstance(widget, QSpinBox):
                        widget.setValue(int(round(fval)))
                    elif hasattr(widget, "setValue"):
                        widget.setValue(fval)
                finally:
                    widget.blockSignals(blocked)
                on_change(node.node_id, port_id, fval)
            # Reset to placeholder so the combo doesn't misleadingly claim
            # the preset is still active after the user edits something.
            preset_combo.blockSignals(True)
            preset_combo.setCurrentIndex(0)
            preset_combo.blockSignals(False)

        preset_combo.currentIndexChanged.connect(_apply_preset)

        preset_label = QLabel("Preset:")
        preset_label.setStyleSheet("color: #aaa; font-size: 8px;")
        if use_two_col:
            # Put the preset control at the top of the left form; leave
            # the right form's top row to the first regular param.
            left_form.insertRow(0, preset_label, preset_combo)
        else:
            lay.insertRow(0, preset_label, preset_combo)

    return w


# ---------------------------------------------------------------------------
# Geometry / drawing helpers
# ---------------------------------------------------------------------------

def _bezier_path(p0: QPointF, p1: QPointF) -> QPainterPath:
    """Cubic bezier from p0 (output port) to p1 (input port or cursor)."""
    dx = abs(p1.x() - p0.x()) * 0.5 + 40
    path = QPainterPath(p0)
    path.cubicTo(
        QPointF(p0.x() + dx, p0.y()),
        QPointF(p1.x() - dx, p1.y()),
        p1,
    )
    return path


def _point_to_bezier_dist(pt: QPointF, p0: QPointF, p1: QPointF,
                           samples: int = 30) -> float:
    """Approximate minimum distance from pt to the bezier curve."""
    dx = abs(p1.x() - p0.x()) * 0.5 + 40
    best = math.inf
    for i in range(samples + 1):
        t = i / samples
        mt = 1 - t
        bx = (mt**3 * p0.x() +
              3 * mt**2 * t * (p0.x() + dx) +
              3 * mt * t**2 * (p1.x() - dx) +
              t**3 * p1.x())
        by = (mt**3 * p0.y() +
              3 * mt**2 * t * p0.y() +
              3 * mt * t**2 * p1.y() +
              t**3 * p1.y())
        d = math.hypot(pt.x() - bx, pt.y() - by)
        if d < best:
            best = d
    return best


def _wire_color(ptype: PortType) -> QColor:
    return C_PORT.get(ptype, C_WIRE)

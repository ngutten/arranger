"""Dragging a multi-node selection moves every selected node by the same delta."""
import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QEvent, QPointF, Qt  # noqa: E402
from PySide6.QtGui import QMouseEvent  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402


def test_multi_node_drag_moves_whole_selection():
    QApplication.instance() or QApplication([])
    from standalone.graph_editor import GraphModel
    from standalone.graph_editor.graph_model import GraphNode
    from standalone.graph_editor.node_canvas import NodeGraphCanvas
    m = GraphModel()
    for i in range(4):
        m.add_node(GraphNode(node_type='sine', node_id=f'n{i}', x=100 + i * 250, y=100))
    c = NodeGraphCanvas(m)
    c.resize(1400, 600)
    c.selected_nodes = {f'n{i}' for i in range(4)}
    before = {n.node_id: (n.x, n.y) for n in m.nodes}
    c._drag_node = m.get_node('n2')
    c._drag_offset = QPointF(10, 10)
    target = QPointF(before['n2'][0] + 60, before['n2'][1] + 40)   # +50, +30
    c.mouseMoveEvent(QMouseEvent(QEvent.MouseMove, c.scene_to_view(target),
                                 Qt.NoButton, Qt.LeftButton, Qt.NoModifier))
    moved = {n.node_id: (n.x - before[n.node_id][0], n.y - before[n.node_id][1])
             for n in m.nodes}
    assert set(moved.values()) == {(50.0, 30.0)}

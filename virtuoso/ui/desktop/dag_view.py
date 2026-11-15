"""Qt Graphics View interactive DAG panel for Virtuoso Desktop (M1b)."""

from typing import Any, Dict, List, Optional, Set
from PySide6.QtCore import Qt, Signal, QRectF, QPointF
from PySide6.QtGui import (
    QBrush,
    QColor,
    QFont,
    QPainter,
    QPainterPath,
    QPen,
    QPolygonF,
)
from PySide6.QtWidgets import (
    QGraphicsItem,
    QGraphicsPathItem,
    QGraphicsRectItem,
    QGraphicsScene,
    QGraphicsSimpleTextItem,
    QGraphicsView,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QVBoxLayout,
    QWidget,
)


class DagNodeItem(QGraphicsRectItem):
    """Interactive node representation in the PySide6 Graphics View DAG."""

    WIDTH = 190.0
    HEIGHT = 74.0

    STATUS_COLORS = {
        "queued": (QColor("#161e2e"), QColor("#475569"), QColor("#94a3b8"), "[-] QUEUED"),
        "ready": (QColor("#0c2d48"), QColor("#0284c7"), QColor("#38bdf8"), "[•] READY"),
        "running": (QColor("#083344"), QColor("#06b6d4"), QColor("#67e8f9"), "[>] RUNNING"),
        "review_pending": (QColor("#451a03"), QColor("#d97706"), QColor("#fde68a"), "[!] REVIEW_PENDING"),
        "accepted": (QColor("#064e3b"), QColor("#059669"), QColor("#6ee7b7"), "[✓] ACCEPTED"),
        "succeeded": (QColor("#064e3b"), QColor("#059669"), QColor("#6ee7b7"), "[✓] SUCCEEDED"),
        "completed": (QColor("#064e3b"), QColor("#059669"), QColor("#6ee7b7"), "[✓] COMPLETED"),
        "failed": (QColor("#450a0a"), QColor("#dc2626"), QColor("#fca5a5"), "[✕] FAILED"),
        "cancelled": (QColor("#1f2937"), QColor("#6b7280"), QColor("#9ca3af"), "[✕] CANCELLED"),
        "dependency_blocked": (QColor("#431407"), QColor("#ea580c"), QColor("#fdba74"), "[⊘] BLOCKED"),
        "missing": (QColor("#27272a"), QColor("#ef4444"), QColor("#f87171"), "[?] MISSING"),
    }

    def __init__(
        self,
        node_id: str,
        title: str,
        status: str,
        task_id: Optional[str] = None,
        agent: Optional[str] = None,
        attempt: Optional[int] = None,
        on_click_callback=None,
        parent=None,
    ) -> None:
        super().__init__(0, 0, self.WIDTH, self.HEIGHT, parent)
        self.node_id = str(node_id)
        self.task_id = str(task_id) if task_id else self.node_id
        self.title = str(title or node_id)
        self.status = str(status or "queued").lower()
        self.agent = str(agent or "-")
        self.attempt = attempt if attempt is not None else 0
        self.on_click_callback = on_click_callback
        self.is_selected = False

        self.setAcceptHoverEvents(True)
        self.setCursor(Qt.PointingHandCursor)

    def set_selected_state(self, selected: bool) -> None:
        if self.is_selected != selected:
            self.is_selected = selected
            self.update()

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.LeftButton:
            if self.on_click_callback:
                self.on_click_callback(self.task_id, self.node_id)
        super().mousePressEvent(event)

    def paint(self, painter: QPainter, option, widget=None) -> None:
        painter.setRenderHint(QPainter.Antialiasing, True)
        rect = self.rect()

        colors = self.STATUS_COLORS.get(
            self.status,
            (QColor("#f8f9fa"), QColor("#ced4da"), QColor("#212529"), f"[{self.status[:1].upper()}] {self.status.upper()}"),
        )
        bg_color, border_color, text_color, badge_text = colors

        # Selection highlighting
        if self.is_selected:
            pen = QPen(QColor("#38bdf8"), 2.5)
            fill = bg_color.lighter(120)
        else:
            if self.status == "missing":
                pen = QPen(border_color, 1.5, Qt.DashLine)
            else:
                pen = QPen(border_color, 1.5)
            fill = bg_color

        painter.setPen(pen)
        painter.setBrush(QBrush(fill))
        painter.drawRoundedRect(rect, 8.0, 8.0)

        # Status badge line
        painter.setFont(QFont("SansSerif", 8, QFont.Bold))
        painter.setPen(QPen(border_color.lighter(130)))
        painter.drawText(QRectF(rect.x() + 8, rect.y() + 6, rect.width() - 16, 16), Qt.AlignLeft, badge_text)

        # Title line
        painter.setFont(QFont("SansSerif", 9, QFont.Bold))
        painter.setPen(QPen(QColor("#f8fafc")))
        title_text = self.title
        if len(title_text) > 22:
            title_text = title_text[:20] + "…"
        painter.drawText(QRectF(rect.x() + 8, rect.y() + 26, rect.width() - 16, 20), Qt.AlignLeft, title_text)

        # Metadata line (Agent and Attempt)
        painter.setFont(QFont("SansSerif", 8))
        painter.setPen(QPen(QColor("#94a3b8")))
        meta_str = f"Ajan: {self.agent} | Deneme: {self.attempt}"
        painter.drawText(QRectF(rect.x() + 8, rect.y() + 48, rect.width() - 16, 18), Qt.AlignLeft, meta_str)


class DagEdgeItem(QGraphicsPathItem):
    """Directed connection edge between prerequisite and dependent DAG nodes."""

    def __init__(
        self,
        start_pt: QPointF,
        end_pt: QPointF,
        edge_type: str = "completion",
        is_highlighted: bool = False,
        parent=None,
    ) -> None:
        super().__init__(parent)
        self.edge_type = edge_type
        self.is_highlighted = is_highlighted
        self._construct_path(start_pt, end_pt)

    def _construct_path(self, p1: QPointF, p2: QPointF) -> None:
        path = QPainterPath()
        path.moveTo(p1)

        # Smooth cubic S-curve
        dx = max(30.0, (p2.x() - p1.x()) * 0.5)
        c1 = QPointF(p1.x() + dx, p1.y())
        c2 = QPointF(p2.x() - dx, p2.y())
        path.cubicTo(c1, c2, p2)

        # Arrowhead at p2
        arrow_size = 7.0
        arrow_p1 = QPointF(p2.x() - arrow_size * 1.5, p2.y() - arrow_size)
        arrow_p2 = QPointF(p2.x() - arrow_size * 1.5, p2.y() + arrow_size)
        arrow_path = QPainterPath()
        arrow_path.moveTo(p2)
        arrow_path.lineTo(arrow_p1)
        arrow_path.lineTo(arrow_p2)
        arrow_path.closeSubpath()

        path.addPath(arrow_path)
        self.setPath(path)

        color = QColor("#38bdf8") if self.is_highlighted else QColor("#475569")
        pen_width = 2.2 if self.is_highlighted else 1.5
        self.setPen(QPen(color, pen_width))
        self.setBrush(QBrush(color))


class DagGraphicsView(QGraphicsView):
    """QGraphicsView with smooth navigation and zoom capabilities."""

    def __init__(self, scene: QGraphicsScene, parent=None) -> None:
        super().__init__(scene, parent)
        self.setRenderHint(QPainter.Antialiasing, True)
        self.setRenderHint(QPainter.TextAntialiasing, True)
        self.setDragMode(QGraphicsView.ScrollHandDrag)
        self.setTransformationAnchor(QGraphicsView.AnchorUnderMouse)
        self.setResizeAnchor(QGraphicsView.AnchorViewCenter)
        self.setStyleSheet("background-color: #0b0f17; border: 1px solid #1f2937; border-radius: 8px;")

    def wheelEvent(self, event) -> None:
        zoom_in_factor = 1.15
        zoom_out_factor = 1 / zoom_in_factor
        if event.angleDelta().y() > 0:
            self.scale(zoom_in_factor, zoom_in_factor)
        else:
            self.scale(zoom_out_factor, zoom_out_factor)


class DagPanel(QWidget):
    """Complete visual DAG panel combining Qt Graphics View, banner alerts, and controls."""

    task_selected = Signal(str)

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.node_items: Dict[str, DagNodeItem] = {}
        self.selected_task_id: Optional[str] = None
        self.graph_data: Dict[str, Any] = {}

        self._init_ui()

    def _init_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(4)

        # Header controls
        header = QHBoxLayout()
        self.lbl_title = QLabel("<b>BAĞIMLILIK GRAFİĞİ (DAG)</b>", self)
        header.addWidget(self.lbl_title)

        self.lbl_stats = QLabel("", self)
        self.lbl_stats.setStyleSheet("color: #6c757d; font-size: 11px;")
        header.addWidget(self.lbl_stats)

        header.addStretch()

        self.btn_fit = QPushButton("Sığdır (Fit)", self)
        self.btn_fit.setMaximumHeight(24)
        self.btn_fit.clicked.connect(self.fit_view)
        header.addWidget(self.btn_fit)

        self.btn_zoom_in = QPushButton("+", self)
        self.btn_zoom_in.setMaximumWidth(28)
        self.btn_zoom_in.setMaximumHeight(24)
        self.btn_zoom_in.clicked.connect(lambda: self.view.scale(1.2, 1.2))
        header.addWidget(self.btn_zoom_in)

        self.btn_zoom_out = QPushButton("-", self)
        self.btn_zoom_out.setMaximumWidth(28)
        self.btn_zoom_out.setMaximumHeight(24)
        self.btn_zoom_out.clicked.connect(lambda: self.view.scale(0.8, 0.8))
        header.addWidget(self.btn_zoom_out)

        layout.addLayout(header)

        # Warning Banner (Cycles / Missing Nodes)
        self.warning_banner = QLabel("", self)
        self.warning_banner.setStyleSheet(
            "background-color: #78350f; color: #fef3c7; padding: 6px 12px; border-radius: 6px; font-weight: bold; border: 1px solid #92400e;"
        )
        self.warning_banner.setVisible(False)
        layout.addWidget(self.warning_banner)

        # Graphics Scene & View
        self.scene = QGraphicsScene(self)
        self.scene.setBackgroundBrush(QBrush(QColor("#0b0f17")))
        self.view = DagGraphicsView(self.scene, self)
        layout.addWidget(self.view)

    def set_graph_data(self, graph_data: Dict[str, Any]) -> None:
        """Render DAG deterministically from backend graph projection."""
        self.graph_data = graph_data or {}
        self.scene.clear()
        self.node_items.clear()
        self.warning_banner.setVisible(False)

        # Explicit error check (e.g. 403 authorization error or API/network error)
        if self.graph_data.get("error"):
            err_msg = str(self.graph_data["error"])
            self.lbl_stats.setText("(Hata)")
            self.warning_banner.setText(f"❌ {err_msg}")
            self.warning_banner.setStyleSheet(
                "background-color: #f8d7da; color: #842029; padding: 6px 10px; border-radius: 4px; font-weight: bold; border: 1px solid #f5c2c7;"
            )
            self.warning_banner.setVisible(True)

            err_item = QGraphicsSimpleTextItem(f"Bağımlılık grafiği yüklenemedi:\n{err_msg}")
            err_font = QFont("SansSerif", 11)
            err_font.setBold(True)
            err_item.setFont(err_font)
            err_item.setBrush(QBrush(QColor("#dc3545")))
            err_item.setPos(20, 40)
            self.scene.addItem(err_item)
            return

        # Restore default styling for warning banner if no error
        self.warning_banner.setStyleSheet(
            "background-color: #fff3cd; color: #664d03; padding: 4px 8px; border-radius: 4px; font-weight: bold; border: 1px solid #ffe69c;"
        )

        nodes = list(self.graph_data.get("nodes", []))
        edges = list(self.graph_data.get("edges", []))
        has_cycle = bool(self.graph_data.get("has_cycle"))
        missing_nodes = list(self.graph_data.get("missing_nodes", []))

        # Check empty plan
        if not nodes:
            self.lbl_stats.setText("(0 düğüm)")
            empty_item = QGraphicsSimpleTextItem("Bu projede henüz tanımlı bir görev bağımlılık grafiği bulunmuyor.")
            empty_font = QFont("SansSerif", 11)
            empty_font.setItalic(True)
            empty_item.setFont(empty_font)
            empty_item.setBrush(QBrush(QColor("#6c757d")))
            empty_item.setPos(20, 40)
            self.scene.addItem(empty_item)
            return

        self.lbl_stats.setText(f"({len(nodes)} düğüm, {len(edges)} bağlantı)")

        # Warnings for cycles or missing nodes
        warnings = []
        if has_cycle:
            warnings.append("⚠️ Planda döngüsel bağımlılık (cycle) tespit edildi!")
        if missing_nodes:
            warnings.append(f"⚠️ {len(missing_nodes)} adet eksik bağımlılık düğümü (missing node) referans edilmiş.")
        if warnings:
            self.warning_banner.setText("  |  ".join(warnings))
            self.warning_banner.setVisible(True)

        # Add missing placeholder nodes so edges are safely represented
        node_map = {
            (n.get("planned_task_id") or n.get("node_id") or n.get("task_id")): n
            for n in nodes
        }
        for mn in missing_nodes:
            if mn not in node_map:
                ghost_node = {
                    "node_id": mn,
                    "task_id": mn,
                    "title": f"[Eksik] {mn}",
                    "status": "missing",
                    "agent": "-",
                    "attempt": 0,
                }
                nodes.append(ghost_node)
                node_map[mn] = ghost_node

        # Compute deterministic topological layers
        layer_map = self._compute_layers(nodes, edges)

        # Group nodes by layer
        layers: Dict[int, List[Dict[str, Any]]] = {}
        for n in nodes:
            nid = n.get("planned_task_id") or n.get("node_id") or n.get("task_id")
            layer = layer_map.get(nid, 0)
            layers.setdefault(layer, []).append(n)

        # Position nodes deterministically
        x_spacing = 250.0
        y_spacing = 95.0
        start_x = 30.0
        start_y = 30.0

        node_positions: Dict[str, QPointF] = {}

        for layer_idx in sorted(layers.keys()):
            # Sort within layer deterministically
            layer_nodes = sorted(
                layers[layer_idx],
                key=lambda item: (
                    item.get("priority", 50),
                    str(item.get("node_key") or item.get("node_id")),
                ),
            )
            for row_idx, n in enumerate(layer_nodes):
                nid = str(n.get("planned_task_id") or n.get("node_id") or n.get("task_id"))
                task_id = str(n.get("linked_task_id") or n.get("task_id") or nid)
                title = str(n.get("title") or n.get("node_key") or nid)
                status = str(n.get("derived_status") or n.get("status") or "queued")
                agent = str(n.get("agent") or n.get("requested_agent") or "-")
                attempt = n.get("current_attempt") if n.get("current_attempt") is not None else n.get("attempt", 0)

                pos_x = start_x + layer_idx * x_spacing
                pos_y = start_y + row_idx * y_spacing

                node_item = DagNodeItem(
                    node_id=nid,
                    title=title,
                    status=status,
                    task_id=task_id,
                    agent=agent,
                    attempt=attempt,
                    on_click_callback=self._on_node_clicked,
                )
                node_item.setPos(pos_x, pos_y)
                self.scene.addItem(node_item)

                self.node_items[nid] = node_item
                self.node_items[task_id] = node_item
                node_positions[nid] = QPointF(pos_x, pos_y)
                node_positions[task_id] = QPointF(pos_x, pos_y)

        # Draw directed edges
        for edge in edges:
            src_id = str(edge.get("prerequisite") or edge.get("from_node"))
            dst_id = str(edge.get("dependent") or edge.get("to_node"))
            edge_type = str(edge.get("type") or "completion")

            if src_id in node_positions and dst_id in node_positions:
                p1 = QPointF(
                    node_positions[src_id].x() + DagNodeItem.WIDTH,
                    node_positions[src_id].y() + DagNodeItem.HEIGHT / 2,
                )
                p2 = QPointF(
                    node_positions[dst_id].x(),
                    node_positions[dst_id].y() + DagNodeItem.HEIGHT / 2,
                )
                edge_item = DagEdgeItem(p1, p2, edge_type=edge_type)
                self.scene.addItem(edge_item)

        # Restore selection if any
        if self.selected_task_id:
            self.select_node(self.selected_task_id)

        self.fit_view()

    def _compute_layers(self, nodes: List[Dict[str, Any]], edges: List[Dict[str, Any]]) -> Dict[str, int]:
        """Compute deterministic topological rank layers using Kahn's algorithm with cycle fallback."""
        all_ids = [
            str(n.get("planned_task_id") or n.get("node_id") or n.get("task_id"))
            for n in nodes
        ]
        in_degree: Dict[str, int] = {nid: 0 for nid in all_ids}
        adj: Dict[str, List[str]] = {nid: [] for nid in all_ids}

        for edge in edges:
            src = str(edge.get("prerequisite") or edge.get("from_node"))
            dst = str(edge.get("dependent") or edge.get("to_node"))
            if src in adj and dst in in_degree:
                adj[src].append(dst)
                in_degree[dst] += 1

        layer_map: Dict[str, int] = {}
        queue = [nid for nid, deg in in_degree.items() if deg == 0]
        for nid in queue:
            layer_map[nid] = 0

        visited = 0
        while queue:
            curr = queue.pop(0)
            visited += 1
            curr_layer = layer_map.get(curr, 0)
            for neighbor in adj.get(curr, []):
                in_degree[neighbor] -= 1
                layer_map[neighbor] = max(layer_map.get(neighbor, 0), curr_layer + 1)
                if in_degree[neighbor] == 0:
                    queue.append(neighbor)

        # For nodes in cycles or unreached, place them at max_layer + 1
        max_layer = max(layer_map.values()) if layer_map else 0
        for nid in all_ids:
            if nid not in layer_map:
                layer_map[nid] = max_layer + 1

        return layer_map

    def _on_node_clicked(self, task_id: str, node_id: str) -> None:
        self.select_node(task_id)
        self.task_selected.emit(task_id)

    def select_node(self, task_id: str) -> None:
        """Highlight the given task or node ID in the graph."""
        self.selected_task_id = str(task_id)
        target_item = self.node_items.get(str(task_id))
        for item in set(self.node_items.values()):
            item.set_selected_state(item is target_item)

    def fit_view(self) -> None:
        """Adjust view zoom to fit all items with padding."""
        rect = self.scene.itemsBoundingRect()
        if not rect.isEmpty():
            self.view.setSceneRect(rect.adjusted(-40, -40, 40, 40))
            self.view.fitInView(self.view.sceneRect(), Qt.KeepAspectRatio)

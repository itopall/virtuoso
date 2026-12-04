"""Qt Graphics View interactive DAG panel for Virtuoso Desktop V2 Orchestration Canvas."""

from typing import Any, Dict, List, Optional, Tuple, Union
from PySide6.QtCore import Qt, Signal, QRectF, QPointF
from PySide6.QtGui import (
    QBrush,
    QColor,
    QFont,
    QPainter,
    QPainterPath,
    QPen,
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

    WIDTH = 220.0
    HEIGHT = 88.0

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

    VALIDATION_BADGES = {
        "passed": (QColor("#065f46"), QColor("#10b981"), "🛡️ GEÇTİ"),
        "succeeded": (QColor("#065f46"), QColor("#10b981"), "🛡️ GEÇTİ"),
        "failed": (QColor("#7f1d1d"), QColor("#ef4444"), "🛡️ KALDI"),
        "error": (QColor("#7f1d1d"), QColor("#ef4444"), "🛡️ HATA"),
        "running": (QColor("#0e7490"), QColor("#06b6d4"), "🛡️ KONTROL"),
        "pending": (QColor("#78350f"), QColor("#f59e0b"), "🛡️ BEKLİYOR"),
        "not_configured": (QColor("#1e293b"), QColor("#64748b"), "🛡️ -"),
        "not_required": (QColor("#1e293b"), QColor("#64748b"), "🛡️ -"),
    }

    def __init__(
        self,
        node_id: str,
        title: str,
        status: str,
        task_id: Optional[str] = None,
        agent: Optional[str] = None,
        attempt: Optional[int] = None,
        validation_status: Optional[str] = None,
        delegations: Optional[List[Any]] = None,
        category: Optional[str] = None,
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
        self.validation_status = str(validation_status or "-").lower() if validation_status else "-"
        self.delegations = delegations or []
        self.category = str(category or "primary_task")
        self.on_click_callback = on_click_callback
        self.is_selected = False
        self.connected_edges: List["DagEdgeItem"] = []

        self.setAcceptHoverEvents(True)
        self.setCursor(Qt.PointingHandCursor)
        self.setFlag(QGraphicsItem.ItemIsMovable, True)
        self.setFlag(QGraphicsItem.ItemSendsGeometryChanges, True)
        self.setFlag(QGraphicsItem.ItemIsSelectable, True)

    def set_selected_state(self, selected: bool) -> None:
        if self.is_selected != selected:
            self.is_selected = selected
            self.update()
            for edge in self.connected_edges:
                edge.update_highlight()

    def itemChange(self, change, value):
        if change == QGraphicsItem.ItemPositionHasChanged:
            for edge in self.connected_edges:
                edge.update_position()
        return super().itemChange(change, value)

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
            (QColor("#161e2e"), QColor("#64748b"), QColor("#94a3b8"), f"[{self.status[:1].upper()}] {self.status.upper()}"),
        )
        bg_color, border_color, text_color, badge_text = colors

        # Selection highlighting with electric glow
        if self.is_selected:
            pen = QPen(QColor("#38bdf8"), 2.5)
            fill = bg_color.lighter(130)
        else:
            if self.status == "missing":
                pen = QPen(border_color, 1.5, Qt.DashLine)
            elif self.status == "running":
                pen = QPen(QColor("#06b6d4"), 2.0)
            else:
                pen = QPen(border_color, 1.4)
            fill = bg_color

        painter.setPen(pen)
        painter.setBrush(QBrush(fill))
        painter.drawRoundedRect(rect, 8.0, 8.0)

        # 1. Header Row: Status Badge (Left) & Validation Badge (Right)
        painter.setFont(QFont("SansSerif", 8, QFont.Bold))
        painter.setPen(QPen(border_color.lighter(130)))
        painter.drawText(QRectF(rect.x() + 8, rect.y() + 6, 120, 16), Qt.AlignLeft, badge_text)

        # Validation Badge
        val_badge = self.VALIDATION_BADGES.get(
            self.validation_status,
            (QColor("#1e293b"), QColor("#64748b"), f"🛡️ {self.validation_status.upper()}" if self.validation_status != "-" else "🛡️ -"),
        )
        val_text = val_badge[2]
        painter.setFont(QFont("SansSerif", 7, QFont.Bold))
        painter.setPen(QPen(val_badge[1]))
        painter.drawText(QRectF(rect.right() - 85, rect.y() + 6, 77, 16), Qt.AlignRight, val_text)

        # 2. Title Row (Task ID / Title)
        painter.setFont(QFont("SansSerif", 9, QFont.Bold))
        painter.setPen(QPen(QColor("#f8fafc")))
        title_text = self.title
        if len(title_text) > 26:
            title_text = title_text[:24] + "…"
        painter.drawText(QRectF(rect.x() + 8, rect.y() + 25, rect.width() - 16, 20), Qt.AlignLeft, title_text)

        # 3. Agent and Attempt Metadata Row
        painter.setFont(QFont("SansSerif", 8))
        painter.setPen(QPen(QColor("#94a3b8")))
        agent_str = self.agent if len(self.agent) <= 14 else self.agent[:12] + "…"
        meta_str = f"👤 {agent_str}  |  🔄 Deneme: {self.attempt}"
        painter.drawText(QRectF(rect.x() + 8, rect.y() + 47, rect.width() - 16, 16), Qt.AlignLeft, meta_str)

        # 4. Footer Sub-badge (Delegations / Task Category / Validation summary)
        painter.setFont(QFont("SansSerif", 7))
        if self.delegations:
            painter.setPen(QPen(QColor("#c084fc")))
            deleg_str = f"↳ Destek / Delegasyon ({len(self.delegations)})"
            painter.drawText(QRectF(rect.x() + 8, rect.y() + 66, rect.width() - 16, 16), Qt.AlignLeft, deleg_str)
        elif self.category == "support_task":
            painter.setPen(QPen(QColor("#a78bfa")))
            painter.drawText(QRectF(rect.x() + 8, rect.y() + 66, rect.width() - 16, 16), Qt.AlignLeft, "📌 Destek Görevi (Specialist)")
        else:
            painter.setPen(QPen(QColor("#64748b")))
            val_summary = f"Doğrulama: {self.validation_status.upper() if self.validation_status != '-' else 'Yok'}"
            painter.drawText(QRectF(rect.x() + 8, rect.y() + 66, rect.width() - 16, 16), Qt.AlignLeft, val_summary)


class DagEdgeItem(QGraphicsPathItem):
    """Directed connection edge between prerequisite and dependent DAG nodes."""

    def __init__(
        self,
        src: Union[DagNodeItem, QPointF],
        dst: Union[DagNodeItem, QPointF],
        edge_type: str = "completion",
        is_highlighted: bool = False,
        parent=None,
    ) -> None:
        super().__init__(parent)
        self.edge_type = edge_type
        self.is_highlighted = is_highlighted
        self.src_node: Optional[DagNodeItem] = src if isinstance(src, DagNodeItem) else None
        self.dst_node: Optional[DagNodeItem] = dst if isinstance(dst, DagNodeItem) else None
        self._static_p1: Optional[QPointF] = src if isinstance(src, QPointF) else None
        self._static_p2: Optional[QPointF] = dst if isinstance(dst, QPointF) else None

        if self.src_node:
            self.src_node.connected_edges.append(self)
        if self.dst_node:
            self.dst_node.connected_edges.append(self)

        self.update_position()

    def get_points(self) -> Tuple[QPointF, QPointF]:
        if self.src_node and self.dst_node:
            p1 = QPointF(
                self.src_node.pos().x() + self.src_node.rect().width(),
                self.src_node.pos().y() + self.src_node.rect().height() / 2,
            )
            p2 = QPointF(
                self.dst_node.pos().x(),
                self.dst_node.pos().y() + self.dst_node.rect().height() / 2,
            )
            return p1, p2
        return (self._static_p1 or QPointF(0, 0), self._static_p2 or QPointF(100, 100))

    def update_position(self) -> None:
        p1, p2 = self.get_points()
        self._construct_path(p1, p2)

    def update_highlight(self) -> None:
        selected = bool(
            (self.src_node and self.src_node.is_selected)
            or (self.dst_node and self.dst_node.is_selected)
        )
        if self.is_highlighted != selected:
            self.is_highlighted = selected
            self.update_position()

    def _construct_path(self, p1: QPointF, p2: QPointF) -> None:
        path = QPainterPath()
        path.moveTo(p1)

        # Smooth cubic S-curve
        dx = max(40.0, (p2.x() - p1.x()) * 0.5)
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

        if self.is_highlighted:
            color = QColor("#38bdf8")
            pen_width = 2.4
            pen_style = Qt.SolidLine
        else:
            if self.edge_type == "delegation":
                color = QColor("#8b5cf6")
                pen_width = 1.6
                pen_style = Qt.DashLine
            elif self.edge_type == "parent":
                color = QColor("#64748b")
                pen_width = 1.5
                pen_style = Qt.SolidLine
            else:
                color = QColor("#475569")
                pen_width = 1.5
                pen_style = Qt.SolidLine

        pen = QPen(color, pen_width, pen_style)
        self.setPen(pen)
        self.setBrush(QBrush(color))


class DagGraphicsView(QGraphicsView):
    """QGraphicsView with smooth navigation, zoom, pan, and grid canvas."""

    def __init__(self, scene: QGraphicsScene, parent=None) -> None:
        super().__init__(scene, parent)
        self.setRenderHint(QPainter.Antialiasing, True)
        self.setRenderHint(QPainter.TextAntialiasing, True)
        self.setDragMode(QGraphicsView.ScrollHandDrag)
        self.setTransformationAnchor(QGraphicsView.AnchorUnderMouse)
        self.setResizeAnchor(QGraphicsView.AnchorViewCenter)
        self.setStyleSheet("background-color: #090d16; border: 1px solid #1f2937; border-radius: 8px;")

    def wheelEvent(self, event) -> None:
        zoom_in_factor = 1.15
        zoom_out_factor = 1.0 / zoom_in_factor
        if event.angleDelta().y() > 0:
            self.scale(zoom_in_factor, zoom_in_factor)
        else:
            self.scale(zoom_out_factor, zoom_out_factor)

    def mouseDoubleClickEvent(self, event) -> None:
        if event.button() == Qt.LeftButton:
            item = self.itemAt(event.pos())
            if not item or isinstance(item, QGraphicsSimpleTextItem):
                if hasattr(self.parent(), "fit_view"):
                    self.parent().fit_view()
        super().mouseDoubleClickEvent(event)


class DagPanel(QWidget):
    """Complete interactive visual DAG orchestration panel combining Qt Graphics View and controls."""

    task_selected = Signal(str)
    refresh_requested = Signal()

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.node_items: Dict[str, DagNodeItem] = {}
        self.edge_items: List[DagEdgeItem] = []
        self.selected_task_id: Optional[str] = None
        self.graph_data: Dict[str, Any] = {}

        self._init_ui()

    def _init_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(4)

        # Header controls
        header = QHBoxLayout()
        header.setContentsMargins(4, 2, 4, 4)
        header.setSpacing(6)
        self.lbl_title = QLabel("<b>⚡ KANVAS</b>", self)
        self.lbl_title.setStyleSheet("color: #e2e8f0; font-size: 12px;")
        header.addWidget(self.lbl_title)

        self.lbl_stats = QLabel("", self)
        self.lbl_stats.setStyleSheet("color: #64748b; font-size: 11px;")
        header.addWidget(self.lbl_stats)

        header.addStretch()

        self.btn_refresh = QPushButton("⟳", self)
        self.btn_refresh.setMaximumHeight(26)
        self.btn_refresh.setToolTip("Görev durumlarını daemon API'den anlık güncelle")
        self.btn_refresh.clicked.connect(self.refresh_requested.emit)
        header.addWidget(self.btn_refresh)

        self.btn_auto_layout = QPushButton("⚡ Hizala", self)
        self.btn_auto_layout.setMaximumHeight(26)
        self.btn_auto_layout.setToolTip("Düğümleri bağımlılık sırasına göre otomatik hizala")
        self.btn_auto_layout.clicked.connect(self.auto_layout)
        header.addWidget(self.btn_auto_layout)

        self.btn_fit = QPushButton("⊡ Sığdır", self)
        self.btn_fit.setMaximumHeight(26)
        self.btn_fit.setToolTip("Tüm iş akışını ekrana sığdır")
        self.btn_fit.clicked.connect(self.fit_view)
        header.addWidget(self.btn_fit)

        self.btn_zoom_in = QPushButton("＋", self)
        self.btn_zoom_in.setMaximumWidth(28)
        self.btn_zoom_in.setMaximumHeight(26)
        self.btn_zoom_in.setToolTip("Yakınlaştır")
        self.btn_zoom_in.clicked.connect(lambda: self.view.scale(1.2, 1.2))
        header.addWidget(self.btn_zoom_in)

        self.btn_zoom_out = QPushButton("－", self)
        self.btn_zoom_out.setMaximumWidth(28)
        self.btn_zoom_out.setMaximumHeight(26)
        self.btn_zoom_out.setToolTip("Uzaklaştır")
        self.btn_zoom_out.clicked.connect(lambda: self.view.scale(0.8, 0.8))
        header.addWidget(self.btn_zoom_out)

        self.btn_zoom_reset = QPushButton("1:1", self)
        self.btn_zoom_reset.setMaximumWidth(32)
        self.btn_zoom_reset.setMaximumHeight(26)
        self.btn_zoom_reset.setToolTip("Varsayılan ölçeğe sıfırla")
        self.btn_zoom_reset.clicked.connect(self.reset_zoom)
        header.addWidget(self.btn_zoom_reset)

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
        self.scene.setBackgroundBrush(QBrush(QColor("#090d16")))
        self.view = DagGraphicsView(self.scene, self)
        layout.addWidget(self.view)

    def reset_zoom(self) -> None:
        self.view.resetTransform()
        self.fit_view()

    def set_graph_data(self, graph_data: Dict[str, Any]) -> None:
        """Render DAG deterministically from backend graph projection and live task state."""
        self.graph_data = graph_data or {}
        self.scene.clear()
        self.node_items.clear()
        self.edge_items.clear()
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
            err_item.setPos(30, 40)
            self.scene.addItem(err_item)
            return

        # Restore default styling for warning banner if no error
        self.warning_banner.setStyleSheet(
            "background-color: #78350f; color: #fef3c7; padding: 6px 12px; border-radius: 6px; font-weight: bold; border: 1px solid #92400e;"
        )

        nodes = list(self.graph_data.get("nodes", []))
        edges = list(self.graph_data.get("edges", []))
        has_cycle = bool(self.graph_data.get("has_cycle"))
        missing_nodes = list(self.graph_data.get("missing_nodes", []))

        # Check empty plan - show explanatory onboarding view
        if not nodes:
            self.lbl_stats.setText("(0 düğüm)")
            self._render_empty_state_view()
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
                    "validation_status": "-",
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
        x_spacing = 280.0
        y_spacing = 110.0
        start_x = 40.0
        start_y = 40.0

        for layer_idx in sorted(layers.keys()):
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

                val_raw = n.get("validation") or n.get("validation_status")
                val_status = "-"
                if isinstance(val_raw, dict):
                    val_status = val_raw.get("status") or "-"
                elif isinstance(val_raw, str):
                    val_status = val_raw

                delegations = n.get("delegations") or []
                category = n.get("category") or n.get("task_category") or "primary_task"

                pos_x = start_x + layer_idx * x_spacing
                pos_y = start_y + row_idx * y_spacing

                node_item = DagNodeItem(
                    node_id=nid,
                    title=title,
                    status=status,
                    task_id=task_id,
                    agent=agent,
                    attempt=attempt,
                    validation_status=val_status,
                    delegations=delegations,
                    category=category,
                    on_click_callback=self._on_node_clicked,
                )
                node_item.setPos(pos_x, pos_y)
                self.scene.addItem(node_item)

                self.node_items[nid] = node_item
                self.node_items[task_id] = node_item

        # Draw directed edges
        for edge in edges:
            src_id = str(edge.get("prerequisite") or edge.get("from_node"))
            dst_id = str(edge.get("dependent") or edge.get("to_node"))
            edge_type = str(edge.get("type") or "completion")

            src_item = self.node_items.get(src_id)
            dst_item = self.node_items.get(dst_id)

            if src_item and dst_item:
                edge_item = DagEdgeItem(src_item, dst_item, edge_type=edge_type)
                self.scene.addItem(edge_item)
                self.edge_items.append(edge_item)

        # Restore selection if any
        if self.selected_task_id:
            self.select_node(self.selected_task_id)

        self.fit_view()

    def _render_empty_state_view(self) -> None:
        """Render rich explanatory empty state when no nodes or tasks are present."""
        no_project = self.graph_data.get("project") is None and bool(self.graph_data.get("empty"))
        if no_project:
            title = "⚡ Proje Seçilmedi"
            subtitle = (
                "İş akışı grafiği proje bazında gösterilir.\n"
                "Grafiği görmek için üstteki 'Proje' menüsünden bir proje seçin."
            )
        else:
            title = "⚡ Bağımlılık Grafiği Boş (Henüz Görev Tanımlanmadı)"
            subtitle = (
                "Bu projede henüz bir görev veya iş akışı grafiği bulunmuyor.\n"
                "Kanvasta iş akışı oluşturmak için üst menüden '＋ Yeni Görev' butonunu kullanabilirsiniz."
            )

        card = QGraphicsRectItem(0, 0, 560, 240)
        card.setPos(40, 40)
        card.setBrush(QBrush(QColor("#111827")))
        card.setPen(QPen(QColor("#1f2937"), 1.5))
        self.scene.addItem(card)

        text_items = []

        # Title
        title_item = QGraphicsSimpleTextItem(title, card)
        title_font = QFont("SansSerif", 12, QFont.Bold)
        title_item.setFont(title_font)
        title_item.setBrush(QBrush(QColor("#38bdf8")))
        title_item.setPos(20, 20)
        text_items.append(title_item)

        # Subtitle
        sub_item = QGraphicsSimpleTextItem(subtitle, card)
        sub_font = QFont("SansSerif", 9)
        sub_item.setFont(sub_font)
        sub_item.setBrush(QBrush(QColor("#94a3b8")))
        sub_item.setPos(20, 55)
        text_items.append(sub_item)

        # Feature bullet points
        bullets = [
            "• Ana Görevler: Doğrudan başlatılır veya kuyruğa alınarak bağımsız yürütülür.",
            "• Bağımlı Görevler: Önkoşulları tamamlandığında otomatik hazır ('READY') duruma geçer.",
            "• Ajan & Doğrulama: Görevlerin ajan ataması, deneme sayıları ve test doğrulamaları canlı izlenir.",
            "• Delegasyon: Uzman ajan görevleri grafik üzerinde hiyerarşik bağlantılarla gösterilir.",
        ]
        y_off = 110
        for b in bullets:
            b_item = QGraphicsSimpleTextItem(b, card)
            b_font = QFont("SansSerif", 9)
            b_item.setFont(b_font)
            b_item.setBrush(QBrush(QColor("#cbd5e1")))
            b_item.setPos(20, y_off)
            text_items.append(b_item)
            y_off += 26

        # Size the card from the rendered text so no line escapes its border
        # (font metrics differ per platform/DPI; a fixed 560px card overflowed on X11).
        content_w = max(item.pos().x() + item.boundingRect().width() for item in text_items)
        content_h = max(item.pos().y() + item.boundingRect().height() for item in text_items)
        card_w = max(560.0, content_w + 20)
        card_h = max(240.0, content_h + 20)
        card.setRect(0, 0, card_w, card_h)

        scene_w = card_w + 80
        scene_h = card_h + 80
        self.scene.setSceneRect(0, 0, scene_w, scene_h)
        self.view.setSceneRect(0, 0, scene_w, scene_h)

    def auto_layout(self) -> None:
        """Deterministically recalculate layered positions for all nodes and refresh edges."""
        if not self.node_items:
            return

        unique_nodes = list(set(self.node_items.values()))

        edges = self.graph_data.get("edges", [])
        raw_nodes = [
            {"node_id": n.node_id, "task_id": n.task_id, "priority": 50}
            for n in unique_nodes
        ]
        layer_map = self._compute_layers(raw_nodes, edges)

        layers: Dict[int, List[DagNodeItem]] = {}
        for n in unique_nodes:
            layer = layer_map.get(n.node_id, 0)
            layers.setdefault(layer, []).append(n)

        x_spacing = 280.0
        y_spacing = 110.0
        start_x = 40.0
        start_y = 40.0

        for layer_idx in sorted(layers.keys()):
            layer_nodes = sorted(layers[layer_idx], key=lambda item: item.title)
            for row_idx, item in enumerate(layer_nodes):
                pos_x = start_x + layer_idx * x_spacing
                pos_y = start_y + row_idx * y_spacing
                item.setPos(pos_x, pos_y)

        for edge in self.edge_items:
            edge.update_position()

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

        for edge in self.edge_items:
            edge.update_highlight()

    def fit_view(self) -> None:
        """Adjust view zoom to fit all items with padding."""
        rect = self.scene.itemsBoundingRect()
        if not rect.isEmpty():
            self.view.setSceneRect(rect.adjusted(-50, -50, 50, 50))
            self.view.fitInView(self.view.sceneRect(), Qt.KeepAspectRatio)

"""Reviews, Approvals, Code Review Studio and Protected Publish view for Virtuoso Desktop V2."""

import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QColor, QFont
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QFrame,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QPushButton,
    QSizePolicy,
    QSplitter,
    QStackedWidget,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)


@dataclass
class DiffLine:
    """A single line within a diff hunk."""
    line_type: str  # 'context', 'add', 'delete', 'header'
    old_lineno: Optional[int]
    new_lineno: Optional[int]
    content: str


@dataclass
class DiffHunk:
    """A hunk block within a file diff."""
    header: str
    old_start: int
    old_count: int
    new_start: int
    new_count: int
    lines: List[DiffLine] = field(default_factory=list)


@dataclass
class DiffFile:
    """Parsed git diff representation for a single file."""
    path: str
    old_path: str = ""
    new_path: str = ""
    status: str = "modified"  # 'modified', 'added', 'deleted', 'renamed'
    is_binary: bool = False
    insertions: int = 0
    deletions: int = 0
    hunks: List[DiffHunk] = field(default_factory=list)
    raw_patch: str = ""


class DiffParser:
    """Parses standard Git unified diff patches safely and efficiently."""

    MAX_DISPLAY_LINES = 2500

    @classmethod
    def parse(cls, patch_text: str) -> Tuple[List[DiffFile], bool]:
        """Parse raw unified diff text into DiffFile objects.

        Returns (files_list, is_truncated).
        """
        if not patch_text or not patch_text.strip():
            return [], False

        is_truncated = "[DIFF TRUNCATED]" in patch_text

        files: List[DiffFile] = []
        # Split by 'diff --git ' while preserving delimiters
        raw_sections = patch_text.split("diff --git ")
        total_lines_counted = 0

        for sec in raw_sections:
            if not sec.strip():
                continue
            block = "diff --git " + sec
            block_lines = block.splitlines()

            # Parse file header
            first_line = block_lines[0]
            m = re.match(r"diff --git a/(.*?) b/(.*)", first_line)
            old_path = m.group(1) if m else ""
            new_path = m.group(2) if m else ""
            path = new_path or old_path or "unknown_file"

            is_binary = any("Binary files" in l or "GIT binary patch" in l for l in block_lines)

            status = "modified"
            if any("new file mode" in l for l in block_lines):
                status = "added"
            elif any("deleted file mode" in l for l in block_lines):
                status = "deleted"
            elif any("rename from" in l for l in block_lines):
                status = "renamed"

            diff_file = DiffFile(
                path=path,
                old_path=old_path,
                new_path=new_path,
                status=status,
                is_binary=is_binary,
                raw_patch=block,
            )

            if is_binary:
                files.append(diff_file)
                continue

            current_hunk: Optional[DiffHunk] = None
            old_no = 0
            new_no = 0

            for line in block_lines[1:]:
                total_lines_counted += 1
                if total_lines_counted > cls.MAX_DISPLAY_LINES:
                    is_truncated = True
                    break

                if line.startswith("@@"):
                    # Hunk header: @@ -old_start,old_count +new_start,new_count @@
                    hunk_match = re.match(r"@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@(.*)", line)
                    if hunk_match:
                        old_start = int(hunk_match.group(1))
                        old_count = int(hunk_match.group(2) or 1)
                        new_start = int(hunk_match.group(3))
                        new_count = int(hunk_match.group(4) or 1)
                        old_no = old_start
                        new_no = new_start
                        current_hunk = DiffHunk(
                            header=line,
                            old_start=old_start,
                            old_count=old_count,
                            new_start=new_start,
                            new_count=new_count,
                        )
                        diff_file.hunks.append(current_hunk)
                    continue

                if current_hunk is None:
                    # Metadata lines before first hunk (index, ---, +++)
                    continue

                if line.startswith("+"):
                    diff_file.insertions += 1
                    current_hunk.lines.append(DiffLine(
                        line_type="add",
                        old_lineno=None,
                        new_lineno=new_no,
                        content=line[1:],
                    ))
                    new_no += 1
                elif line.startswith("-"):
                    diff_file.deletions += 1
                    current_hunk.lines.append(DiffLine(
                        line_type="delete",
                        old_lineno=old_no,
                        new_lineno=None,
                        content=line[1:],
                    ))
                    old_no += 1
                elif line.startswith(" "):
                    current_hunk.lines.append(DiffLine(
                        line_type="context",
                        old_lineno=old_no,
                        new_lineno=new_no,
                        content=line[1:],
                    ))
                    old_no += 1
                    new_no += 1
                elif line.startswith("\\"):
                    # e.g. \ No newline at end of file
                    continue

            files.append(diff_file)
            if is_truncated:
                break

        return files, is_truncated


class DiffSideBySideTable(QTableWidget):
    """Side-by-side git diff viewer with synchronized scrolling, gutters, and color highlighting."""

    def __init__(self, parent=None) -> None:
        super().__init__(0, 4, parent)
        self.setHorizontalHeaderLabels(["Eski #", "Eski İçerik (Silinen / Değişen)", "Yeni #", "Yeni İçerik (Eklenen / Değişen)"])
        self._init_style()

    def _init_style(self) -> None:
        self.setShowGrid(False)
        self.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.verticalHeader().setVisible(False)
        self.verticalHeader().setDefaultSectionSize(20)

        header = self.horizontalHeader()
        header.setStretchLastSection(True)
        header.setSectionResizeMode(0, QHeaderView.Fixed)
        header.resizeSection(0, 52)
        header.setSectionResizeMode(1, QHeaderView.Stretch)
        header.setSectionResizeMode(2, QHeaderView.Fixed)
        header.resizeSection(2, 52)
        header.setSectionResizeMode(3, QHeaderView.Stretch)

        self.setStyleSheet("""
            QTableWidget {
                background-color: #0b0f19;
                color: #e2e8f0;
                border: 1px solid #1f2937;
                font-family: "JetBrains Mono", Consolas, "DejaVu Sans Mono", monospace;
                font-size: 11px;
            }
            QHeaderView::section {
                background-color: #111827;
                color: #94a3b8;
                font-weight: bold;
                padding: 4px;
                border: 1px solid #1f2937;
                font-size: 10px;
            }
            QTableWidget::item:selected {
                background-color: #1e3a8a;
            }
        """)

    def render_files_diff(self, files: List[DiffFile]) -> None:
        """Populate table with aligned side-by-side rows from diff files."""
        self.setRowCount(0)
        self.setUpdatesEnabled(False)
        font = QFont("monospace", 10)
        font.setStyleHint(QFont.Monospace)

        # Predefined theme colors
        c_bg_normal = QColor("#0b0f19")
        c_bg_hunk = QColor("#1e1b4b")
        c_bg_del = QColor("#450a0a")
        c_bg_add = QColor("#064e3b")
        c_bg_blank = QColor("#111827")

        c_fg_normal = QColor("#e2e8f0")
        c_fg_hunk = QColor("#93c5fd")
        c_fg_del = QColor("#fca5a5")
        c_fg_add = QColor("#86efac")
        c_fg_lineno_del = QColor("#ef4444")
        c_fg_lineno_add = QColor("#10b981")
        c_fg_lineno_ctx = QColor("#64748b")

        row = 0
        for diff_file in files:
            if diff_file.is_binary:
                continue

            # File banner row
            self.insertRow(row)
            banner_item = QTableWidgetItem(f"📄  {diff_file.path}  (+{diff_file.insertions}, -{diff_file.deletions})")
            banner_item.setFont(font)
            banner_item.setBackground(QColor("#1e293b"))
            banner_item.setForeground(QColor("#38bdf8"))
            for col in range(4):
                item = QTableWidgetItem() if col > 0 else banner_item
                item.setBackground(QColor("#1e293b"))
                item.setFlags(Qt.ItemIsEnabled | Qt.ItemIsSelectable)
                self.setItem(row, col, item)
            row += 1

            for hunk in diff_file.hunks:
                # Hunk header row
                self.insertRow(row)
                h_item0 = QTableWidgetItem("@@")
                h_item0.setTextAlignment(Qt.AlignCenter)
                h_item0.setForeground(c_fg_hunk)
                h_item0.setBackground(c_bg_hunk)
                self.setItem(row, 0, h_item0)

                h_item1 = QTableWidgetItem(hunk.header)
                h_item1.setFont(font)
                h_item1.setForeground(c_fg_hunk)
                h_item1.setBackground(c_bg_hunk)
                self.setItem(row, 1, h_item1)

                h_item2 = QTableWidgetItem("@@")
                h_item2.setTextAlignment(Qt.AlignCenter)
                h_item2.setForeground(c_fg_hunk)
                h_item2.setBackground(c_bg_hunk)
                self.setItem(row, 2, h_item2)

                h_item3 = QTableWidgetItem(hunk.header)
                h_item3.setFont(font)
                h_item3.setForeground(c_fg_hunk)
                h_item3.setBackground(c_bg_hunk)
                self.setItem(row, 3, h_item3)
                row += 1

                # Align hunk lines side-by-side
                del_buffer: List[DiffLine] = []
                add_buffer: List[DiffLine] = []

                def flush_buffers():
                    nonlocal row, del_buffer, add_buffer
                    count = max(len(del_buffer), len(add_buffer))
                    for i in range(count):
                        dl = del_buffer[i] if i < len(del_buffer) else None
                        al = add_buffer[i] if i < len(add_buffer) else None

                        self.insertRow(row)

                        # Left side (Deletions / Old)
                        if dl:
                            it_num = QTableWidgetItem(str(dl.old_lineno))
                            it_num.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
                            it_num.setForeground(c_fg_lineno_del)
                            it_num.setBackground(c_bg_del)

                            it_txt = QTableWidgetItem(f"- {dl.content}")
                            it_txt.setFont(font)
                            it_txt.setForeground(c_fg_del)
                            it_txt.setBackground(c_bg_del)
                        else:
                            it_num = QTableWidgetItem("")
                            it_num.setBackground(c_bg_blank)
                            it_txt = QTableWidgetItem("")
                            it_txt.setBackground(c_bg_blank)

                        # Right side (Additions / New)
                        if al:
                            it_rnum = QTableWidgetItem(str(al.new_lineno))
                            it_rnum.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
                            it_rnum.setForeground(c_fg_lineno_add)
                            it_rnum.setBackground(c_bg_add)

                            it_rtxt = QTableWidgetItem(f"+ {al.content}")
                            it_rtxt.setFont(font)
                            it_rtxt.setForeground(c_fg_add)
                            it_rtxt.setBackground(c_bg_add)
                        else:
                            it_rnum = QTableWidgetItem("")
                            it_rnum.setBackground(c_bg_blank)
                            it_rtxt = QTableWidgetItem("")
                            it_rtxt.setBackground(c_bg_blank)

                        for it in (it_num, it_txt, it_rnum, it_rtxt):
                            it.setFlags(Qt.ItemIsEnabled | Qt.ItemIsSelectable)

                        self.setItem(row, 0, it_num)
                        self.setItem(row, 1, it_txt)
                        self.setItem(row, 2, it_rnum)
                        self.setItem(row, 3, it_rtxt)
                        row += 1

                    del_buffer.clear()
                    add_buffer.clear()

                for line in hunk.lines:
                    if line.line_type == "delete":
                        del_buffer.append(line)
                    elif line.line_type == "add":
                        add_buffer.append(line)
                    elif line.line_type == "context":
                        flush_buffers()
                        self.insertRow(row)

                        it_num = QTableWidgetItem(str(line.old_lineno))
                        it_num.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
                        it_num.setForeground(c_fg_lineno_ctx)
                        it_num.setBackground(c_bg_normal)

                        it_txt = QTableWidgetItem(f"  {line.content}")
                        it_txt.setFont(font)
                        it_txt.setForeground(c_fg_normal)
                        it_txt.setBackground(c_bg_normal)

                        it_rnum = QTableWidgetItem(str(line.new_lineno))
                        it_rnum.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
                        it_rnum.setForeground(c_fg_lineno_ctx)
                        it_rnum.setBackground(c_bg_normal)

                        it_rtxt = QTableWidgetItem(f"  {line.content}")
                        it_rtxt.setFont(font)
                        it_rtxt.setForeground(c_fg_normal)
                        it_rtxt.setBackground(c_bg_normal)

                        for it in (it_num, it_txt, it_rnum, it_rtxt):
                            it.setFlags(Qt.ItemIsEnabled | Qt.ItemIsSelectable)

                        self.setItem(row, 0, it_num)
                        self.setItem(row, 1, it_txt)
                        self.setItem(row, 2, it_rnum)
                        self.setItem(row, 3, it_rtxt)
                        row += 1

                flush_buffers()

        self.setUpdatesEnabled(True)


class DiffUnifiedTable(QTableWidget):
    """Unified git diff viewer with line numbers and full line highlights."""

    def __init__(self, parent=None) -> None:
        super().__init__(0, 3, parent)
        self.setHorizontalHeaderLabels(["Eski #", "Yeni #", "Değişiklik / İçerik"])
        self._init_style()

    def _init_style(self) -> None:
        self.setShowGrid(False)
        self.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.verticalHeader().setVisible(False)
        self.verticalHeader().setDefaultSectionSize(20)

        header = self.horizontalHeader()
        header.setStretchLastSection(True)
        header.setSectionResizeMode(0, QHeaderView.Fixed)
        header.resizeSection(0, 52)
        header.setSectionResizeMode(1, QHeaderView.Fixed)
        header.resizeSection(1, 52)
        header.setSectionResizeMode(2, QHeaderView.Stretch)

        self.setStyleSheet("""
            QTableWidget {
                background-color: #0b0f19;
                color: #e2e8f0;
                border: 1px solid #1f2937;
                font-family: "JetBrains Mono", Consolas, "DejaVu Sans Mono", monospace;
                font-size: 11px;
            }
            QHeaderView::section {
                background-color: #111827;
                color: #94a3b8;
                font-weight: bold;
                padding: 4px;
                border: 1px solid #1f2937;
                font-size: 10px;
            }
            QTableWidget::item:selected {
                background-color: #1e3a8a;
            }
        """)

    def render_files_diff(self, files: List[DiffFile]) -> None:
        """Populate table with unified diff rows."""
        self.setRowCount(0)
        self.setUpdatesEnabled(False)
        font = QFont("monospace", 10)
        font.setStyleHint(QFont.Monospace)

        c_bg_normal = QColor("#0b0f19")
        c_bg_hunk = QColor("#1e1b4b")
        c_bg_del = QColor("#450a0a")
        c_bg_add = QColor("#064e3b")

        c_fg_normal = QColor("#e2e8f0")
        c_fg_hunk = QColor("#93c5fd")
        c_fg_del = QColor("#fca5a5")
        c_fg_add = QColor("#86efac")
        c_fg_lineno_del = QColor("#ef4444")
        c_fg_lineno_add = QColor("#10b981")
        c_fg_lineno_ctx = QColor("#64748b")

        row = 0
        for diff_file in files:
            if diff_file.is_binary:
                continue

            # File banner row
            self.insertRow(row)
            b_item = QTableWidgetItem(f"📄  {diff_file.path}  (+{diff_file.insertions}, -{diff_file.deletions})")
            b_item.setFont(font)
            b_item.setBackground(QColor("#1e293b"))
            b_item.setForeground(QColor("#38bdf8"))
            for col in range(3):
                it = QTableWidgetItem() if col > 0 else b_item
                it.setBackground(QColor("#1e293b"))
                it.setFlags(Qt.ItemIsEnabled | Qt.ItemIsSelectable)
                self.setItem(row, col, it)
            row += 1

            for hunk in diff_file.hunks:
                # Hunk header row
                self.insertRow(row)
                h0 = QTableWidgetItem("@@")
                h0.setTextAlignment(Qt.AlignCenter)
                h0.setForeground(c_fg_hunk)
                h0.setBackground(c_bg_hunk)
                h0.setFlags(Qt.ItemIsEnabled | Qt.ItemIsSelectable)
                self.setItem(row, 0, h0)

                h1 = QTableWidgetItem("@@")
                h1.setTextAlignment(Qt.AlignCenter)
                h1.setForeground(c_fg_hunk)
                h1.setBackground(c_bg_hunk)
                h1.setFlags(Qt.ItemIsEnabled | Qt.ItemIsSelectable)
                self.setItem(row, 1, h1)

                h2 = QTableWidgetItem(hunk.header)
                h2.setFont(font)
                h2.setForeground(c_fg_hunk)
                h2.setBackground(c_bg_hunk)
                h2.setFlags(Qt.ItemIsEnabled | Qt.ItemIsSelectable)
                self.setItem(row, 2, h2)
                row += 1

                for line in hunk.lines:
                    self.insertRow(row)
                    if line.line_type == "delete":
                        it0 = QTableWidgetItem(str(line.old_lineno or ""))
                        it0.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
                        it0.setForeground(c_fg_lineno_del)
                        it0.setBackground(c_bg_del)

                        it1 = QTableWidgetItem("")
                        it1.setBackground(c_bg_del)

                        it2 = QTableWidgetItem(f"- {line.content}")
                        it2.setFont(font)
                        it2.setForeground(c_fg_del)
                        it2.setBackground(c_bg_del)
                    elif line.line_type == "add":
                        it0 = QTableWidgetItem("")
                        it0.setBackground(c_bg_add)

                        it1 = QTableWidgetItem(str(line.new_lineno or ""))
                        it1.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
                        it1.setForeground(c_fg_lineno_add)
                        it1.setBackground(c_bg_add)

                        it2 = QTableWidgetItem(f"+ {line.content}")
                        it2.setFont(font)
                        it2.setForeground(c_fg_add)
                        it2.setBackground(c_bg_add)
                    else:
                        it0 = QTableWidgetItem(str(line.old_lineno or ""))
                        it0.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
                        it0.setForeground(c_fg_lineno_ctx)
                        it0.setBackground(c_bg_normal)

                        it1 = QTableWidgetItem(str(line.new_lineno or ""))
                        it1.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
                        it1.setForeground(c_fg_lineno_ctx)
                        it1.setBackground(c_bg_normal)

                        it2 = QTableWidgetItem(f"  {line.content}")
                        it2.setFont(font)
                        it2.setForeground(c_fg_normal)
                        it2.setBackground(c_bg_normal)

                    for it in (it0, it1, it2):
                        it.setFlags(Qt.ItemIsEnabled | Qt.ItemIsSelectable)

                    self.setItem(row, 0, it0)
                    self.setItem(row, 1, it1)
                    self.setItem(row, 2, it2)
                    row += 1

        self.setUpdatesEnabled(True)


# Workspace review actions (#112). They mirror the daemon's preconditions in
# CoordinationService.revalidate_workspace / snapshot_workspace so a button is
# offered only when the daemon would accept it; the daemon still decides.
_REVIEW_OPEN_STATUSES = {"pending", "in_review"}
_VALIDATION_PROGRESS_STATUSES = {"passed", "not_required"}
WORKSPACE_ACTION_TIPS = {
    "revalidate": "Doğrulama hattını bu workspace üzerinde yeniden çalıştırır.",
    "snapshot": "Doğrulanmış workspace'i değişmez bir snapshot commit'i olarak dondurur.",
}


def workspace_action_state(task_detail: Dict[str, Any]) -> Dict[str, Tuple[bool, str]]:
    """``{"revalidate"|"snapshot": (enabled, tooltip)}`` for a loaded task detail."""
    workspace = task_detail.get("workspace")
    if not isinstance(workspace, dict) or not workspace.get("workspace_id"):
        reason = "Bu görevin workspace kaydı yok."
        return {"revalidate": (False, reason), "snapshot": (False, reason)}
    review = task_detail.get("review")
    review = review if isinstance(review, dict) else {}
    validation = task_detail.get("validation")
    validation = validation if isinstance(validation, dict) else {}
    if workspace.get("snapshot_commit") or review.get("snapshot_commit"):
        reason = "Snapshot zaten alındı; yeniden doğrulama ve yeni snapshot yapılamaz."
        return {"revalidate": (False, reason), "snapshot": (False, reason)}

    if str(workspace.get("status") or "").lower() != "completed":
        revalidate = (False, "Workspace henüz tamamlanmadı.")
    elif str(review.get("status") or "").lower() not in _REVIEW_OPEN_STATUSES:
        revalidate = (False, "Yalnızca bekleyen bir inceleme yeniden doğrulanabilir.")
    else:
        revalidate = (True, WORKSPACE_ACTION_TIPS["revalidate"])

    if str(validation.get("status") or "").lower() in _VALIDATION_PROGRESS_STATUSES:
        snapshot = (True, WORKSPACE_ACTION_TIPS["snapshot"])
    else:
        snapshot = (False, "Snapshot için doğrulamanın geçmiş olması gerekir.")
    return {"revalidate": revalidate, "snapshot": snapshot}


class ReviewStudioPanel(QWidget):
    """Integrated Code Review Studio combining file list, validation & snapshot metadata, and diff viewer."""

    revalidate_requested = Signal()
    snapshot_requested = Signal()

    _ACTION_LABELS = {
        "revalidate": ("Yeniden doğrula", "Doğrulanıyor…"),
        "snapshot": ("Snapshot al", "Alınıyor…"),
    }

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self._task_detail: Dict[str, Any] = {}
        self._busy_action: Optional[str] = None
        self.all_files: List[DiffFile] = []
        self.current_filtered_files: List[DiffFile] = []
        self.selected_file_index: int = 0  # 0 is All Files
        self.is_truncated: bool = False
        self._init_ui()

    def _init_ui(self) -> None:
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(6)

        main_splitter = QSplitter(Qt.Horizontal, self)
        main_splitter.setHandleWidth(4)

        # ========================================================
        # LEFT PANEL: Changed Files & Validation / Snapshot Card
        # ========================================================
        left_widget = QWidget(self)
        left_layout = QVBoxLayout(left_widget)
        left_layout.setContentsMargins(4, 4, 4, 4)
        left_layout.setSpacing(8)

        # 1. Changed Files Section
        lbl_files_title = QLabel("<b>DEĞİŞEN DOSYALAR</b>", left_widget)
        lbl_files_title.setStyleSheet("color: #94a3b8; font-size: 11px;")
        left_layout.addWidget(lbl_files_title)

        self.txt_filter = QLineEdit(left_widget)
        self.txt_filter.setPlaceholderText("🔍 Dosya filtrele...")
        self.txt_filter.setStyleSheet("""
            QLineEdit {
                background-color: #1e293b;
                color: #f1f5f9;
                border: 1px solid #334155;
                border-radius: 4px;
                padding: 4px 8px;
                font-size: 11px;
            }
        """)
        self.txt_filter.textChanged.connect(self._on_filter_changed)
        left_layout.addWidget(self.txt_filter)

        self.file_list = QListWidget(left_widget)
        self.file_list.setStyleSheet("""
            QListWidget {
                background-color: #0b0f19;
                border: 1px solid #1f2937;
                border-radius: 6px;
                color: #e2e8f0;
                font-size: 11px;
            }
            QListWidget::item {
                padding: 6px 8px;
                border-bottom: 1px solid #111827;
            }
            QListWidget::item:selected {
                background-color: #1e293b;
                border-left: 3px solid #3b82f6;
                color: #60a5fa;
                font-weight: bold;
            }
        """)
        self.file_list.currentRowChanged.connect(self._on_file_selected)
        left_layout.addWidget(self.file_list, 3)

        # 2. Validation & Snapshot Details Card
        val_group = QGroupBox("DOĞRULAMA (VALIDATION) VE SNAPSHOT", left_widget)
        val_group.setStyleSheet("""
            QGroupBox {
                border: 1px solid #1f2937;
                border-radius: 6px;
                margin-top: 8px;
                font-weight: bold;
                font-size: 10px;
                color: #94a3b8;
                padding-top: 10px;
            }
            QGroupBox::title {
                subcontrol-origin: margin;
                left: 10px;
                padding: 0 4px;
            }
        """)
        val_layout = QVBoxLayout(val_group)
        val_layout.setContentsMargins(8, 8, 8, 8)
        val_layout.setSpacing(6)

        self.lbl_val_badge = QLabel("DOĞRULAMA: BİLGİ YOK", val_group)
        self.lbl_val_badge.setStyleSheet("background-color: #1e293b; color: #94a3b8; font-weight: bold; padding: 4px 8px; border-radius: 4px; font-size: 11px;")
        val_layout.addWidget(self.lbl_val_badge)

        self.lbl_snapshot = QLabel("Snapshot: –", val_group)
        self.lbl_snapshot.setStyleSheet("color: #cbd5e1; font-size: 11px; font-family: monospace;")
        self.lbl_snapshot.setTextInteractionFlags(Qt.TextSelectableByMouse)
        val_layout.addWidget(self.lbl_snapshot)

        self.lbl_base_rev = QLabel("Base Rev: –", val_group)
        self.lbl_base_rev.setStyleSheet("color: #94a3b8; font-size: 10px;")
        val_layout.addWidget(self.lbl_base_rev)

        self.lbl_branch = QLabel("Branch: –", val_group)
        self.lbl_branch.setStyleSheet("color: #94a3b8; font-size: 10px;")
        val_layout.addWidget(self.lbl_branch)

        # Workspace review actions: rerun validation, then freeze the snapshot.
        # Stacked full-width: the card is often only ~230px wide.
        ws_actions = QVBoxLayout()
        ws_actions.setSpacing(4)
        action_qss = (
            "QPushButton { background-color: #1e293b; color: #e2e8f0; border: 1px solid #334155;"
            " border-radius: 4px; padding: 5px 6px; font-size: 11px; font-weight: 600; }"
            "QPushButton:hover:enabled { background-color: #334155; }"
            "QPushButton:disabled { color: #64748b; border-color: #1f2937; }"
        )
        self.btn_revalidate = QPushButton(self._ACTION_LABELS["revalidate"][0], val_group)
        self.btn_revalidate.clicked.connect(self.revalidate_requested.emit)
        self.btn_snapshot = QPushButton(self._ACTION_LABELS["snapshot"][0], val_group)
        self.btn_snapshot.clicked.connect(self.snapshot_requested.emit)
        for btn in (self.btn_revalidate, self.btn_snapshot):
            btn.setStyleSheet(action_qss)
            btn.setEnabled(False)
            btn.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
            ws_actions.addWidget(btn)
        val_layout.addLayout(ws_actions)
        self._apply_workspace_actions()

        lbl_checks_header = QLabel("Doğrulama Adımları:", val_group)
        lbl_checks_header.setStyleSheet("color: #64748b; font-size: 10px; font-weight: bold;")
        val_layout.addWidget(lbl_checks_header)

        self.checks_table = QTableWidget(0, 3, val_group)
        self.checks_table.setHorizontalHeaderLabels(["Kontrol", "Sonuç", "Kod"])
        self.checks_table.setShowGrid(False)
        self.checks_table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.checks_table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.checks_table.verticalHeader().setVisible(False)
        self.checks_table.verticalHeader().setDefaultSectionSize(18)
        self.checks_table.horizontalHeader().setStretchLastSection(False)
        self.checks_table.horizontalHeader().setSectionResizeMode(0, QHeaderView.Stretch)
        self.checks_table.horizontalHeader().setSectionResizeMode(1, QHeaderView.Fixed)
        self.checks_table.resizeColumnToContents(1)
        self.checks_table.horizontalHeader().setSectionResizeMode(2, QHeaderView.Fixed)
        self.checks_table.resizeColumnToContents(2)
        self.checks_table.setStyleSheet("""
            QTableWidget {
                background-color: #0b0f19;
                border: 1px solid #1f2937;
                color: #e2e8f0;
                font-size: 10px;
            }
            QHeaderView::section {
                background-color: #111827;
                color: #94a3b8;
                border: 1px solid #1f2937;
                font-size: 9px;
            }
        """)
        val_layout.addWidget(self.checks_table, 2)

        left_layout.addWidget(val_group, 2)
        main_splitter.addWidget(left_widget)

        # ========================================================
        # RIGHT PANEL: Diff Viewer (Toolbar + Stacked Views)
        # ========================================================
        right_widget = QWidget(self)
        right_layout = QVBoxLayout(right_widget)
        right_layout.setContentsMargins(4, 4, 4, 4)
        right_layout.setSpacing(6)

        # 1. Truncated Warning Banner (Hidden by default)
        self.banner_truncated = QFrame(right_widget)
        self.banner_truncated.setStyleSheet("background-color: #78350f; border: 1px solid #d97706; border-radius: 4px; padding: 6px;")
        banner_layout = QHBoxLayout(self.banner_truncated)
        banner_layout.setContentsMargins(4, 2, 4, 2)
        lbl_warn = QLabel("⚠️ <b>Büyük Değişiklik Uyarısı:</b> Bellek ve arayüz güvenliği için diff kesildi (en fazla 2500 satır gösterilmektedir).", self.banner_truncated)
        lbl_warn.setStyleSheet("color: #fef3c7; font-size: 11px;")
        banner_layout.addWidget(lbl_warn)
        self.banner_truncated.setVisible(False)
        right_layout.addWidget(self.banner_truncated)

        # 2. Diff Toolbar
        diff_toolbar = QFrame(right_widget)
        diff_toolbar.setStyleSheet("background-color: #111827; border: 1px solid #1f2937; border-radius: 6px; padding: 4px 8px;")
        dt_layout = QHBoxLayout(diff_toolbar)
        dt_layout.setContentsMargins(4, 2, 4, 2)

        self.lbl_current_file = QLabel("<b>Tüm Değişiklikler</b>", diff_toolbar)
        self.lbl_current_file.setStyleSheet("color: #f8fafc; font-size: 12px;")
        dt_layout.addWidget(self.lbl_current_file)

        self.lbl_diff_stats = QLabel("", diff_toolbar)
        self.lbl_diff_stats.setStyleSheet("color: #94a3b8; font-size: 11px; margin-left: 8px;")
        dt_layout.addWidget(self.lbl_diff_stats)

        dt_layout.addStretch()

        # View mode selector
        lbl_mode = QLabel("Görünüm:", diff_toolbar)
        lbl_mode.setStyleSheet("color: #94a3b8; font-size: 11px;")
        dt_layout.addWidget(lbl_mode)

        self.btn_mode_side_by_side = QPushButton("⊞ Yan Yana (Side-by-Side)", diff_toolbar)
        self.btn_mode_side_by_side.setCheckable(True)
        self.btn_mode_side_by_side.setChecked(True)
        self.btn_mode_side_by_side.setStyleSheet("""
            QPushButton {
                background-color: #1e293b;
                color: #e2e8f0;
                border: 1px solid #334155;
                padding: 4px 10px;
                border-radius: 4px;
                font-size: 11px;
            }
            QPushButton:checked {
                background-color: #2563eb;
                color: white;
                font-weight: bold;
                border-color: #3b82f6;
            }
        """)
        self.btn_mode_side_by_side.clicked.connect(lambda: self._set_diff_view_mode("side_by_side"))
        dt_layout.addWidget(self.btn_mode_side_by_side)

        self.btn_mode_unified = QPushButton("☰ Birleşik (Unified)", diff_toolbar)
        self.btn_mode_unified.setCheckable(True)
        self.btn_mode_unified.setChecked(False)
        self.btn_mode_unified.setStyleSheet("""
            QPushButton {
                background-color: #1e293b;
                color: #e2e8f0;
                border: 1px solid #334155;
                padding: 4px 10px;
                border-radius: 4px;
                font-size: 11px;
            }
            QPushButton:checked {
                background-color: #2563eb;
                color: white;
                font-weight: bold;
                border-color: #3b82f6;
            }
        """)
        self.btn_mode_unified.clicked.connect(lambda: self._set_diff_view_mode("unified"))
        dt_layout.addWidget(self.btn_mode_unified)

        dt_layout.addSpacing(12)

        self.chk_word_wrap = QCheckBox("Metni Kaydır (Wrap)", diff_toolbar)
        self.chk_word_wrap.setStyleSheet("color: #cbd5e1; font-size: 11px;")
        self.chk_word_wrap.toggled.connect(self._toggle_word_wrap)
        dt_layout.addWidget(self.chk_word_wrap)

        right_layout.addWidget(diff_toolbar)

        # 3. Stacked Diff Views (Side-by-Side, Unified, Binary Card, Empty Card)
        self.diff_stack = QStackedWidget(right_widget)

        # Page 0: Side-by-Side Table
        self.side_by_side_table = DiffSideBySideTable(self.diff_stack)
        self.diff_stack.addWidget(self.side_by_side_table)

        # Page 1: Unified Table
        self.unified_table = DiffUnifiedTable(self.diff_stack)
        self.diff_stack.addWidget(self.unified_table)

        # Page 2: Binary File Card
        self.binary_card = QFrame(self.diff_stack)
        self.binary_card.setStyleSheet("background-color: #0b0f19; border: 1px solid #1f2937; border-radius: 8px;")
        bc_layout = QVBoxLayout(self.binary_card)
        bc_layout.setAlignment(Qt.AlignCenter)
        lbl_bin_icon = QLabel("📦", self.binary_card)
        lbl_bin_icon.setStyleSheet("font-size: 42px;")
        lbl_bin_icon.setAlignment(Qt.AlignCenter)
        bc_layout.addWidget(lbl_bin_icon)
        lbl_bin_title = QLabel("<b>İkili Dosya Değişikliği (Binary File)</b>", self.binary_card)
        lbl_bin_title.setStyleSheet("font-size: 16px; color: #f8fafc;")
        lbl_bin_title.setAlignment(Qt.AlignCenter)
        bc_layout.addWidget(lbl_bin_title)
        self.lbl_bin_desc = QLabel("Bu dosya ikili biçimde olduğu için metin tabanlı git diff gösterilemez.", self.binary_card)
        self.lbl_bin_desc.setStyleSheet("color: #94a3b8; font-size: 12px;")
        self.lbl_bin_desc.setAlignment(Qt.AlignCenter)
        bc_layout.addWidget(self.lbl_bin_desc)
        self.diff_stack.addWidget(self.binary_card)

        # Page 3: Empty State Card
        self.empty_card = QFrame(self.diff_stack)
        self.empty_card.setStyleSheet("background-color: #0b0f19; border: 1px solid #1f2937; border-radius: 8px;")
        ec_layout = QVBoxLayout(self.empty_card)
        ec_layout.setAlignment(Qt.AlignCenter)
        lbl_emp_icon = QLabel("ℹ️", self.empty_card)
        lbl_emp_icon.setStyleSheet("font-size: 42px;")
        lbl_emp_icon.setAlignment(Qt.AlignCenter)
        ec_layout.addWidget(lbl_emp_icon)
        lbl_emp_title = QLabel("<b>Değişiklik Bulunmuyor</b>", self.empty_card)
        lbl_emp_title.setStyleSheet("font-size: 16px; color: #f8fafc;")
        lbl_emp_title.setAlignment(Qt.AlignCenter)
        ec_layout.addWidget(lbl_emp_title)
        self.lbl_emp_desc = QLabel("Bu görevde veya çalışma alanında henüz Git diff kaydı oluşmamış.", self.empty_card)
        self.lbl_emp_desc.setStyleSheet("color: #94a3b8; font-size: 12px;")
        self.lbl_emp_desc.setAlignment(Qt.AlignCenter)
        ec_layout.addWidget(self.lbl_emp_desc)
        self.diff_stack.addWidget(self.empty_card)

        right_layout.addWidget(self.diff_stack, 1)
        main_splitter.addWidget(right_widget)

        main_splitter.setStretchFactor(0, 1)
        main_splitter.setStretchFactor(1, 3)
        layout.addWidget(main_splitter)
        self._refresh_diff_display()

    def _set_diff_view_mode(self, mode: str) -> None:
        if mode == "side_by_side":
            self.btn_mode_side_by_side.setChecked(True)
            self.btn_mode_unified.setChecked(False)
        else:
            self.btn_mode_side_by_side.setChecked(False)
            self.btn_mode_unified.setChecked(True)
        self._refresh_diff_display()

    def _toggle_word_wrap(self, checked: bool) -> None:
        self.side_by_side_table.setWordWrap(checked)
        self.unified_table.setWordWrap(checked)

    def set_data(self, task_detail: Dict[str, Any], raw_patch: str) -> None:
        """Load task details, validation info, and parse unified diff."""
        # 1. Parse Diff
        self.all_files, self.is_truncated = DiffParser.parse(raw_patch)
        self.banner_truncated.setVisible(self.is_truncated)

        # 2. Update Validation & Snapshot
        self._update_validation_panel(task_detail)

        # 3. Populate File List
        self._rebuild_file_list()

    def set_workspace_action_busy(self, action: Optional[str]) -> None:
        """Mark ``action`` running (both buttons off) or, with ``None``, idle again."""
        self._busy_action = action
        self._apply_workspace_actions()

    def _apply_workspace_actions(self) -> None:
        state = workspace_action_state(self._task_detail)
        buttons = {"revalidate": self.btn_revalidate, "snapshot": self.btn_snapshot}
        for action, btn in buttons.items():
            idle_label, busy_label = self._ACTION_LABELS[action]
            enabled, tip = state[action]
            if self._busy_action is not None:
                enabled = False
                tip = "Önceki işlem sürüyor."
            btn.setText(busy_label if self._busy_action == action else idle_label)
            btn.setEnabled(enabled)
            btn.setToolTip(tip)

    def _update_validation_panel(self, task_detail: Dict[str, Any]) -> None:
        self._task_detail = task_detail if isinstance(task_detail, dict) else {}
        self._apply_workspace_actions()
        workspace = task_detail.get("workspace") or {}
        val = task_detail.get("validation") or {}

        # Snapshot info
        snapshot_commit = workspace.get("snapshot_commit") or "–"
        base_rev = workspace.get("base_revision") or "–"
        branch = workspace.get("branch") or "–"

        self.lbl_snapshot.setText(f"Snapshot: <b>{snapshot_commit}</b>")
        self.lbl_base_rev.setText(f"Base Rev: {base_rev}")
        self.lbl_branch.setText(f"Branch: {branch}")

        # Validation status
        val_status = str(val.get("status") or "none").lower()
        if val_status == "passed":
            self.lbl_val_badge.setText("● DOĞRULAMA: GEÇTİ (PASSED)")
            self.lbl_val_badge.setStyleSheet("background-color: #064e3b; color: #86efac; font-weight: bold; padding: 4px 8px; border-radius: 4px; font-size: 11px;")
        elif val_status == "failed":
            self.lbl_val_badge.setText("✕ DOĞRULAMA: BAŞARISIZ (FAILED)")
            self.lbl_val_badge.setStyleSheet("background-color: #450a0a; color: #fca5a5; font-weight: bold; padding: 4px 8px; border-radius: 4px; font-size: 11px;")
        elif val_status in ("running", "pending"):
            self.lbl_val_badge.setText("⏳ DOĞRULAMA: BEKLENİYOR / ÇALIŞIYOR")
            self.lbl_val_badge.setStyleSheet("background-color: #78350f; color: #fef3c7; font-weight: bold; padding: 4px 8px; border-radius: 4px; font-size: 11px;")
        else:
            self.lbl_val_badge.setText("– DOĞRULAMA KAYDI YOK")
            self.lbl_val_badge.setStyleSheet("background-color: #1e293b; color: #94a3b8; font-weight: bold; padding: 4px 8px; border-radius: 4px; font-size: 11px;")

        # Checks table
        checks = val.get("checks") or []
        self.checks_table.setRowCount(0)
        for i, chk in enumerate(checks):
            self.checks_table.insertRow(i)
            name = chk.get("name") or chk.get("check") or f"Check #{i+1}"
            chk_status = str(chk.get("status", "passed")).upper()
            exit_code = str(chk.get("exit_code", 0))

            it_name = QTableWidgetItem(name)
            it_status = QTableWidgetItem(chk_status)
            if chk_status == "PASSED":
                it_status.setForeground(QColor("#10b981"))
            elif chk_status == "FAILED":
                it_status.setForeground(QColor("#ef4444"))
            else:
                it_status.setForeground(QColor("#eab308"))

            it_code = QTableWidgetItem(exit_code)
            it_code.setTextAlignment(Qt.AlignCenter)

            for it in (it_name, it_status, it_code):
                it.setFlags(Qt.ItemIsEnabled | Qt.ItemIsSelectable)

            self.checks_table.setItem(i, 0, it_name)
            self.checks_table.setItem(i, 1, it_status)
            self.checks_table.setItem(i, 2, it_code)

    def _rebuild_file_list(self) -> None:
        self.file_list.blockSignals(True)
        self.file_list.clear()

        query = self.txt_filter.text().strip().lower()
        if not query:
            self.current_filtered_files = list(self.all_files)
        else:
            self.current_filtered_files = [f for f in self.all_files if query in f.path.lower()]

        if not self.all_files:
            item = QListWidgetItem("ℹ️ Değişen dosya yok")
            item.setFlags(Qt.NoItemFlags)
            self.file_list.addItem(item)
            self.file_list.blockSignals(False)
            self._refresh_diff_display()
            return

        # Item 0: All Files
        total_ins = sum(f.insertions for f in self.all_files)
        total_del = sum(f.deletions for f in self.all_files)
        all_item = QListWidgetItem(f"📄  Tüm Değişiklikler ({len(self.all_files)} dosya, +{total_ins}, -{total_del})")
        self.file_list.addItem(all_item)

        # File items
        status_badges = {
            "modified": ("[M]", "#38bdf8"),
            "added": ("[A]", "#4ade80"),
            "deleted": ("[D]", "#f87171"),
            "renamed": ("[R]", "#fbbf24"),
        }

        for f in self.current_filtered_files:
            badge, color = status_badges.get(f.status, ("[M]", "#38bdf8"))
            if f.is_binary:
                text = f"📦 {badge} {f.path} (İkili)"
            else:
                text = f"{badge} {f.path}  (+{f.insertions}, -{f.deletions})"
            item = QListWidgetItem(text)
            self.file_list.addItem(item)

        self.file_list.blockSignals(False)
        self.file_list.setCurrentRow(0)
        self.selected_file_index = 0
        self._refresh_diff_display()

    def _on_filter_changed(self, text: str) -> None:
        self._rebuild_file_list()

    def _on_file_selected(self, row: int) -> None:
        if row < 0:
            return
        self.selected_file_index = row
        self._refresh_diff_display()

    def _refresh_diff_display(self) -> None:
        if not self.all_files:
            self.lbl_current_file.setText("<b>Değişiklik Bulunmuyor</b>")
            self.lbl_diff_stats.setText("")
            self.diff_stack.setCurrentIndex(3)  # Empty Card
            return

        is_side_by_side = self.btn_mode_side_by_side.isChecked()

        if self.selected_file_index == 0:
            # All Files
            files_to_render = [f for f in self.all_files if not f.is_binary]
            total_ins = sum(f.insertions for f in files_to_render)
            total_del = sum(f.deletions for f in files_to_render)
            self.lbl_current_file.setText(f"<b>Tüm Değişiklikler</b> ({len(self.all_files)} dosya)")
            self.lbl_diff_stats.setText(f"<font color='#10b981'>+{total_ins}</font> <font color='#ef4444'>-{total_del}</font>")

            if not files_to_render and any(f.is_binary for f in self.all_files):
                self.diff_stack.setCurrentIndex(2)  # Binary
                return

            if is_side_by_side:
                self.side_by_side_table.render_files_diff(files_to_render)
                self.diff_stack.setCurrentIndex(0)
            else:
                self.unified_table.render_files_diff(files_to_render)
                self.diff_stack.setCurrentIndex(1)
        else:
            file_idx = self.selected_file_index - 1
            if file_idx < 0 or file_idx >= len(self.current_filtered_files):
                return
            target_file = self.current_filtered_files[file_idx]

            self.lbl_current_file.setText(f"<b>{target_file.path}</b>")
            if target_file.is_binary:
                self.lbl_diff_stats.setText("<font color='#fbbf24'>İkili Dosya</font>")
                self.lbl_bin_desc.setText(f"Dosya: <code>{target_file.path}</code> ikili biçimdedir.")
                self.diff_stack.setCurrentIndex(2)  # Binary
            else:
                self.lbl_diff_stats.setText(f"<font color='#10b981'>+{target_file.insertions}</font> <font color='#ef4444'>-{target_file.deletions}</font>")
                if is_side_by_side:
                    self.side_by_side_table.render_files_diff([target_file])
                    self.diff_stack.setCurrentIndex(0)
                else:
                    self.unified_table.render_files_diff([target_file])
                    self.diff_stack.setCurrentIndex(1)


class ReviewsView(QWidget):
    """Studio Reviews View unifying code diff review, validation evidence, PR analysis, and protected publish."""

    accept_requested = Signal()
    rework_requested = Signal()
    reject_requested = Signal()
    publish_requested = Signal()
    refresh_requested = Signal()
    revalidate_requested = Signal()
    snapshot_requested = Signal()
    task_selected = Signal(str)

    def __init__(self, pr_panel: QWidget, parent=None) -> None:
        super().__init__(parent)
        self.pr_panel = pr_panel
        self.current_task_id: Optional[str] = None
        self.current_project: Optional[str] = None
        self._init_ui()

    def _init_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(10, 10, 10, 10)
        layout.setSpacing(8)

        # 1. Top Review Decisions Bar
        top_bar = QFrame(self)
        top_bar.setStyleSheet("background-color: #111827; border: 1px solid #1f2937; border-radius: 8px; padding: 6px 12px;")
        top_layout = QHBoxLayout(top_bar)
        top_layout.setContentsMargins(4, 4, 4, 4)

        self.lbl_title = QLabel("<b>🔍 REVIEW STUDIO — KOD VE DOĞRULAMA İNCELEMESİ</b>", self)
        top_layout.addWidget(self.lbl_title)

        top_layout.addSpacing(16)
        self.lbl_review_info = QLabel("Görev Seçimi: Bekleniyor", self)
        self.lbl_review_info.setStyleSheet("color: #94a3b8;")
        top_layout.addWidget(self.lbl_review_info)

        top_layout.addStretch()

        self.btn_accept = QPushButton("✓ Kabul Et (Accept)", self)
        self.btn_accept.setStyleSheet("QPushButton:enabled { background-color: #059669; color: white; font-weight: bold; padding: 6px 14px; }")
        self.btn_accept.setEnabled(False)
        self.btn_accept.clicked.connect(self.accept_requested.emit)
        top_layout.addWidget(self.btn_accept)

        self.btn_rework = QPushButton("↺ Rework İste", self)
        self.btn_rework.setStyleSheet("QPushButton:enabled { background-color: #d97706; color: white; font-weight: bold; padding: 6px 14px; }")
        self.btn_rework.setEnabled(False)
        self.btn_rework.clicked.connect(self.rework_requested.emit)
        top_layout.addWidget(self.btn_rework)

        self.btn_reject = QPushButton("✕ Reddet", self)
        self.btn_reject.setStyleSheet("QPushButton:enabled { background-color: #dc2626; color: white; padding: 6px 14px; }")
        self.btn_reject.setEnabled(False)
        self.btn_reject.clicked.connect(self.reject_requested.emit)
        top_layout.addWidget(self.btn_reject)

        self.btn_publish = QPushButton("🚀 Yayınla... (Publish)", self)
        self.btn_publish.setStyleSheet("QPushButton:enabled { background-color: #1d4ed8; color: white; font-weight: bold; padding: 6px 14px; }")
        self.btn_publish.setEnabled(False)
        self.btn_publish.clicked.connect(self.publish_requested.emit)
        top_layout.addWidget(self.btn_publish)

        self.btn_refresh = QPushButton("⟳", self)
        self.btn_refresh.setToolTip("Yenile")
        self.btn_refresh.setStyleSheet("background-color: #1e293b; color: #cbd5e1; padding: 6px 10px; font-weight: bold;")
        self.btn_refresh.clicked.connect(self.refresh_requested.emit)
        top_layout.addWidget(self.btn_refresh)

        layout.addWidget(top_bar)

        # 2. Safety notice banner (Rule 7: Human in the loop, no auto publish on accept)
        notice = QLabel(
            "<b>ℹ️ Human-in-the-Loop & Ayrık Yayınlama İlkesi:</b> Görevi kabul etmek (Accept) asla hedef dala otomatik yayınlama yapmaz. "
            "Yayınlama işlemi (Publish), bağımsız preflight kontrolleri ve operatör onayı gerektirir.",
            self,
        )
        notice.setStyleSheet("background-color: #161e2e; color: #94a3b8; padding: 6px 10px; border-radius: 4px; font-size: 11px;")
        layout.addWidget(notice)

        # 3. Sub Tabs: Studio Diff View (Tab 0) & PR Advisory Panel (Tab 1)
        self.sub_tabs = QTabWidget(self)
        self.sub_tabs.setStyleSheet("""
            QTabWidget::pane {
                border: 1px solid #1f2937;
                background-color: #0b0f19;
            }
            QTabBar::tab {
                background-color: #111827;
                color: #94a3b8;
                padding: 6px 14px;
                border: 1px solid #1f2937;
                border-bottom: none;
                margin-right: 2px;
                font-size: 11px;
            }
            QTabBar::tab:selected {
                background-color: #1e293b;
                color: #38bdf8;
                font-weight: bold;
                border-top: 2px solid #38bdf8;
            }
        """)

        # Tab 0: Code Review Studio
        self.studio_panel = ReviewStudioPanel(self)
        self.studio_panel.revalidate_requested.connect(self.revalidate_requested.emit)
        self.studio_panel.snapshot_requested.connect(self.snapshot_requested.emit)
        self.sub_tabs.addTab(self.studio_panel, "📝 Kod İnceleme && Diff")

        # Tab 1: PR & Advisory Reviews
        self.sub_tabs.addTab(self.pr_panel, "🔀 PR && Danışman İncelemeleri")

        layout.addWidget(self.sub_tabs, 1)

    def load_task_review(self, task_detail: Dict[str, Any], raw_patch: str = "") -> None:
        """Load task details and raw unified patch into the review studio."""
        state = task_detail.get("state", task_detail)
        task_id = state.get("id") or "-"
        project = state.get("project") or "-"
        status = str(state.get("status") or "-").lower().strip()

        self.current_task_id = task_id
        self.current_project = project

        is_review_pending = status == "review_pending" or status.endswith(".review_pending")
        publish_na = task_detail.get("publish_status") == "publish_not_applicable_read_only"
        self.set_review_actions_enabled(
            is_review_pending, task_id, publish_not_applicable=publish_na
        )

        # Update studio panel
        self.studio_panel.set_data(task_detail, raw_patch)

        # Forward task filter to pr_panel
        if hasattr(self.pr_panel, "filter_by_task"):
            self.pr_panel.filter_by_task(task_id)

    def set_review_actions_enabled(
        self,
        is_review_pending: bool,
        task_id: Optional[str] = None,
        *,
        publish_not_applicable: bool = False,
    ) -> None:
        """Enable or disable canonical review decision buttons."""
        self.btn_accept.setEnabled(is_review_pending)
        self.btn_rework.setEnabled(is_review_pending)
        self.btn_reject.setEnabled(is_review_pending)
        if publish_not_applicable:
            self.btn_publish.setEnabled(False)
            self.btn_publish.setToolTip("Read-only task: nothing to publish")
        else:
            self.btn_publish.setEnabled(bool(task_id and task_id != "-"))
            self.btn_publish.setToolTip("")
        if task_id and task_id != "-":
            status_text = "REVIEW_PENDING (Onay Bekliyor)" if is_review_pending else "Tamamlandı / İncelendi"
            self.lbl_review_info.setText(f"Görev: <b>{task_id}</b> ({status_text})")
        else:
            self.lbl_review_info.setText("Görev Seçimi: Bekleniyor")

    # Delegate helper methods to preserve full backward compatibility with tests
    def filter_by_task(self, task_id: Optional[str]) -> None:
        if hasattr(self.pr_panel, "filter_by_task"):
            self.pr_panel.filter_by_task(task_id)

    def set_pr_data(self, pr_data: Dict[str, Any]) -> None:
        if hasattr(self.pr_panel, "set_pr_data"):
            self.pr_panel.set_pr_data(pr_data)

    def set_connection_status(self, is_connected: bool, error_message: str = "") -> None:
        if hasattr(self.pr_panel, "set_connection_status"):
            self.pr_panel.set_connection_status(is_connected, error_message)

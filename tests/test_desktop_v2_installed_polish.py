"""Regressions for visual defects found during installed Desktop V2 verification (#166).

Covers: literal '&' in mnemonic-aware widgets, decision buttons keeping compact
padding while disabled, DAG empty-state card sizing / no-project message,
programmatic session reselection not echoing a task jump, and the sessions
header no longer embedding the full task id.
"""

import os
import re
import sys
import unittest

if not os.environ.get("QT_QPA_PLATFORM"):
    os.environ["QT_QPA_PLATFORM"] = "offscreen"

from PySide6.QtWidgets import QApplication, QGraphicsRectItem, QGraphicsSimpleTextItem

sys.path.insert(0, os.path.dirname(__file__))
from qt_cleanup import dispose_widget  # noqa: E402

from virtuoso.ui.desktop.agents_view import AgentsView  # noqa: E402
from virtuoso.ui.desktop.dag_view import DagPanel  # noqa: E402
from virtuoso.ui.desktop.execution_view import ExecutionSessionsList  # noqa: E402
from virtuoso.ui.desktop.sessions_view import SessionsPanel  # noqa: E402

TASK_ID = "task_063bdc65be5e463888a3642af9a7491f"
DESKTOP_DIR = os.path.join(os.path.dirname(__file__), "..", "virtuoso", "ui", "desktop")

# Constructors and calls whose text Qt parses for '&' mnemonics.
_MNEMONIC_CALL = re.compile(
    r'(?:QPushButton|QToolButton|QGroupBox|QCheckBox|QRadioButton|addTab|insertTab|setTabText)'
    r'\(\s*(?:[\w.]+,\s*)?"([^"]*)"'
)


def _task(task_id=TASK_ID, project="proj"):
    return {"id": task_id, "state": {"id": task_id, "project": project, "status": "succeeded", "agent": "codex", "attempt": 1}}


def _has_bare_ampersand(text: str) -> bool:
    return "&" in text.replace("&&", "")


class InstalledPolishTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def _keep(self, widget):
        self.addCleanup(dispose_widget, widget)
        return widget

    def test_desktop_sources_escape_ampersand_mnemonics(self):
        offenders = []
        for name in sorted(os.listdir(DESKTOP_DIR)):
            if not name.endswith(".py"):
                continue
            with open(os.path.join(DESKTOP_DIR, name), encoding="utf-8") as fh:
                for lineno, line in enumerate(fh, 1):
                    for label in _MNEMONIC_CALL.findall(line):
                        if _has_bare_ampersand(label):
                            offenders.append(f"{name}:{lineno}: {label!r}")
        self.assertEqual(offenders, [], "unescaped '&' renders as a mnemonic underscore")

    def test_agent_center_texts_escape_ampersand_mnemonics(self):
        # AgentsView adopts the sessions panel as a tab; disposing the view frees both.
        view = self._keep(AgentsView(SessionsPanel(), None, auto_probe=False))
        self.assertFalse(_has_bare_ampersand(view.btn_refresh.text()))
        for i in range(view.tabs.count()):
            self.assertFalse(_has_bare_ampersand(view.tabs.tabText(i)), view.tabs.tabText(i))

    def _empty_state_card(self, panel):
        cards = [i for i in panel.scene.items() if isinstance(i, QGraphicsRectItem) and i.parentItem() is None]
        self.assertTrue(cards)
        return cards[0]

    def test_dag_empty_state_card_contains_all_text(self):
        panel = self._keep(DagPanel())
        panel.set_graph_data({"project": "proj", "nodes": [], "edges": []})
        card = self._empty_state_card(panel)
        for child in card.childItems():
            if isinstance(child, QGraphicsSimpleTextItem):
                right = child.pos().x() + child.boundingRect().width()
                self.assertLessEqual(right, card.rect().width(), f"text overflows card: {child.text()[:40]!r}")
        self.assertTrue(panel.scene.sceneRect().contains(card.mapRectToScene(card.rect())))

    def test_dag_empty_state_without_project_asks_to_select_one(self):
        panel = self._keep(DagPanel())
        panel.set_graph_data({"project": None, "nodes": [], "edges": [], "empty": True})
        texts = [i.text() for i in panel.scene.items() if isinstance(i, QGraphicsSimpleTextItem)]
        self.assertTrue(any("Proje Seçilmedi" in t for t in texts))
        self.assertFalse(any("Bu projede henüz" in t for t in texts))

    def test_dag_empty_state_with_project_keeps_no_task_message(self):
        panel = self._keep(DagPanel())
        panel.set_graph_data({"project": "proj", "nodes": [], "edges": [], "empty": True})
        texts = [i.text() for i in panel.scene.items() if isinstance(i, QGraphicsSimpleTextItem)]
        self.assertTrue(any("Bu projede henüz" in t for t in texts))
        self.assertFalse(any("Proje Seçilmedi" in t for t in texts))

    def test_session_list_refresh_does_not_reemit_selection(self):
        lst = self._keep(ExecutionSessionsList())
        emitted = []
        lst.session_selected.connect(lambda p, t: emitted.append(t))
        lst.update_sessions(tasks=[_task()])
        emitted.clear()
        lst.select_task(TASK_ID)
        lst.update_sessions(tasks=[_task()])
        self.assertEqual(emitted, [], "programmatic reselection must not emit session_selected")
        self.assertEqual(lst.list_widget.currentItem().data(0x0100)["task_id"], TASK_ID)

    def test_sessions_header_uses_short_task_filter(self):
        panel = self._keep(SessionsPanel())
        panel.filter_by_task(TASK_ID)
        panel.set_sessions([])
        self.assertNotIn(TASK_ID, panel.lbl_title.text())
        self.assertIn("task_063bdc65", panel.lbl_task_filter.text())
        self.assertIn(TASK_ID, panel.lbl_task_filter.toolTip())

    def test_decision_buttons_keep_compact_padding_when_disabled(self):
        path = os.path.join(DESKTOP_DIR, "main_window.py")
        with open(path, encoding="utf-8") as fh:
            source = fh.read()
        for name in ("btn_accept", "btn_rework", "btn_reject"):
            match = re.search(rf'self\.{name}\.setStyleSheet\("([^"]*)"\)', source)
            if match is None:
                self.fail(f"{name} has no inline style sheet")
            style = match.group(1)
            # Padding must sit on the base selector, not only on :enabled,
            # or a disabled button falls back to the global padding and clips.
            self.assertRegex(style, r"QPushButton \{[^}]*padding", name)


if __name__ == "__main__":
    unittest.main()

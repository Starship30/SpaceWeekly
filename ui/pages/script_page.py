"""Step 2 — ScriptPage: News script editor and Launch roundup script editor."""
from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QDialog,
    QFormLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QMenu,
    QPushButton,
    QStackedWidget,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from i18n import tr
from services import launch_roundup as roundup
from ui.component import configure_table
from ui.theme import WORKSPACE_GAP


class ScriptPage(QWidget):
    """Script editing step switching cleanly between News and Launch Roundup."""

    update_names_requested = Signal()

    def __init__(self, news, roundup_ctrl, parent=None):
        super().__init__(parent)
        self.news = news
        self.roundup = roundup_ctrl

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        self._build_roundup_toolbars()

        self.stack = QStackedWidget()
        self.stack.addWidget(self.news.script_page)
        self.stack.addWidget(self.roundup.script_page)
        outer.addWidget(self.stack, 1)

    def _build_roundup_toolbars(self) -> None:
        r = self.roundup
        layout = r.script_page.layout()
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(WORKSPACE_GAP)

        top = QHBoxLayout()
        top.addWidget(QLabel("目标时长"))
        top.addWidget(r.target)
        generate = r._button(top, "生成综述", r._generate_all)
        generate.setObjectName("PrimaryButton")

        more = QPushButton("稿件操作")
        menu = QMenu(more)
        for label, fn in [
            ("只重写选中段", r._generate_one),
            ("打开草稿", r._open),
            ("保存草稿", r._save),
            ("写作规则", r._writing_rules),
        ]:
            menu.addAction(label, lambda _=False, action=fn: r._guard(action))
        more.setMenu(menu)
        top.addWidget(more)

        plan = QPushButton("任务编排")
        plan.setObjectName("TextButton")
        plan.clicked.connect(self.plan_tasks)
        top.addWidget(plan)

        self.name_update_button = QPushButton("更新稿件名称")
        self.name_update_button.clicked.connect(self.update_names_requested.emit)
        self.name_update_button.hide()
        top.addWidget(self.name_update_button)
        top.addStretch(1)
        layout.insertLayout(0, top)

        bottom = QHBoxLayout()
        for label, fn in [
            ("上移", lambda: r._move_segment(-1)),
            ("下移", lambda: r._move_segment(1)),
            ("添加段落", r._add_segment),
            ("口播整理", r._organize_selected),
        ]:
            r._button(bottom, label, fn)

        options = QPushButton("段落操作")
        seg_menu = QMenu(options)
        seg_menu.addAction("AI 润色口播", lambda: r._guard(r._polish_selected))
        seg_menu.addAction("删除选中段", lambda: r._guard(r._remove_segment))
        seg_menu.addAction("查看段落出处", r._segment_sources)
        options.setMenu(seg_menu)
        bottom.addWidget(options)
        bottom.addStretch(1)
        layout.addLayout(bottom)

        for label in r.script_page.findChildren(QLabel):
            label.setWordWrap(True)
        r.reading_input_label.setText("最终 TTS 输入（日期、编号和发音规则处理后）")
        r.reading_preview.show()
        r.reading_input_label.show()
        r.script_origin.setMaximumHeight(45)

        details = QWidget()
        form = QFormLayout(details)
        form.addRow(tr("production.formal_names"), r.names)
        form.addRow(tr("production.task_ids"), r.ids)
        details.hide()
        layout.addWidget(details)

        toggle = QPushButton(tr("production.paragraph_details"))
        toggle.setCheckable(True)
        toggle.toggled.connect(details.setVisible)
        toggle.setObjectName("TextButton")
        toggle.setMaximumWidth(200)
        layout.addWidget(toggle)

    def plan_tasks(self) -> None:
        r = self.roundup
        if r.worker:
            return
        dialog = QDialog(self)
        dialog.setWindowTitle("重点、分组与顺序")
        dialog.resize(780, 480)
        layout = QVBoxLayout(dialog)
        table = QTableWidget(0, 4)
        configure_table(table)
        table.setHorizontalHeaderLabels(["纳入", "重点", "任务名称", "分组"])
        table.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        layout.addWidget(table)

        def render():
            table.setRowCount(len(r.draft["selection"]))
            items = {i["ll2_id"]: i for i in r.draft["snapshot"]["items"]}
            for row, s in enumerate(r.draft["selection"]):
                for col, value in enumerate(["", "", roundup.display_names(items[s["id"]])["name"], s["group"]]):
                    cell = QTableWidgetItem(value)
                    if col < 2:
                        cell.setCheckState(
                            Qt.CheckState.Checked if s["included" if col == 0 else "featured"] else Qt.CheckState.Unchecked
                        )
                    if col == 2:
                        cell.setFlags(cell.flags() & ~Qt.ItemFlag.ItemIsEditable)
                    table.setItem(row, col, cell)

        def store():
            for row, s in enumerate(r.draft["selection"]):
                s.update(
                    included=table.item(row, 0).checkState() == Qt.CheckState.Checked,
                    featured=table.item(row, 1).checkState() == Qt.CheckState.Checked,
                    group=table.item(row, 3).text(),
                )
            r.draft["focus_mode"] = "manual"

        def move(direction):
            row = table.currentRow()
            if 0 <= row + direction < table.rowCount() and row >= 0:
                store()
                rows = r.draft["selection"]
                rows[row], rows[row + direction] = rows[row + direction], rows[row]
                render()
                table.setCurrentCell(row + direction, 2)

        render()
        actions = QHBoxLayout()
        for label, fn in [
            ("上移", lambda: move(-1)),
            ("下移", lambda: move(1)),
            ("按资料推荐重点", lambda: (store(), roundup.recommend(r.draft), render())),
            ("关联本地素材", lambda: (r.tasks.setCurrentCell(table.currentRow(), 2), r._associate())),
        ]:
            button = QPushButton(label)
            button.clicked.connect(fn)
            actions.addWidget(button)
        layout.addLayout(actions)
        done = QPushButton("完成")
        done.clicked.connect(dialog.accept)
        layout.addWidget(done)
        dialog.exec()
        store()
        r._show_tasks()

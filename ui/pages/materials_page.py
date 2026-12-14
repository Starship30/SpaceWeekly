"""Step 1 — MaterialsPage: news sources, launch missions & details, and feed configuration."""
from html import escape

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QPixmap
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMenu,
    QPushButton,
    QScrollArea,
    QSplitter,
    QVBoxLayout,
    QWidget,
)

from i18n import tr
from services import launch_roundup as roundup
from ui.component import ContentBrowser, EmptyStateCard, SegmentedTabs, detail_icon, launch_badge
from ui.theme import CARD_PADDING, CONTROL_GAP, WORKSPACE_GAP


def _wrap_scroll(widget: QWidget) -> QScrollArea:
    widget.setMinimumSize(0, 0)
    area = QScrollArea()
    area.setWidgetResizable(True)
    area.setFrameShape(QFrame.Shape.NoFrame)
    area.setWidget(widget)
    return area


class MaterialsPage(QWidget):
    """Materials step: News list, Launch list + detail inspector, and Sources setup."""

    tab_changed = Signal(int)
    refresh_names_requested = Signal()
    inspect_requested = Signal(object)
    checkpoint_requested = Signal()
    changed = Signal()

    def __init__(self, news, roundup_ctrl, feed_panel, dashboard, theme, guard, parent=None):
        super().__init__(parent)
        self.news = news
        self.roundup = roundup_ctrl
        self.feed_panel = feed_panel
        self.dashboard = dashboard
        self.theme = theme
        self._guard = guard
        self.material_edits: dict[str, dict[str, str]] = {}
        self._detail_id: str | None = None
        self._narrow_tasks: bool | None = None

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        self.tabs = SegmentedTabs()
        self.tabs.addTab(self.news.data_page, tr("production.news_short"))
        self._setup_launch_tab()
        self.tabs.addTab(self.roundup.data_page, tr("production.launches_short"))

        setup = QSplitter()
        self.feed_panel.setMaximumWidth(16777215)
        setup.addWidget(self.feed_panel)
        setup.addWidget(self.dashboard)
        setup.setStretchFactor(1, 1)
        self.dashboard.setMinimumSize(0, 0)
        for area in self.dashboard.findChildren(QScrollArea):
            area.setMinimumWidth(0)
        self.dashboard.start_button.setText(tr("production.collect_news"))
        self.tabs.addTab(setup, "来源配置")
        self.tabs.currentChanged.connect(self.tab_changed.emit)
        outer.addWidget(self.tabs, 1)

    def _setup_launch_tab(self) -> None:
        r = self.roundup
        self.launch_details = ContentBrowser()
        self.launch_details.setOpenExternalLinks(True)
        page_layout = r.data_page.layout()
        page_layout.setContentsMargins(0, 0, 0, 0)
        page_layout.setSpacing(10)

        dates = page_layout.itemAt(0).layout()
        dates.setContentsMargins(5, 0, 0, 0)
        dates.setSpacing(11)
        self.launch_date_hint = QLabel()
        self.launch_date_hint.setObjectName("MutedText")
        dates.insertWidget(0, self.launch_date_hint)

        self.complete_launch_materials_button = r.refresh_button
        more = QPushButton("更多")
        more.setMinimumWidth(86)
        menu = QMenu(more)
        for label, action in [
            ("刷新发射列表（联网）", r._refresh),
            ("重新补全本任务", r._recheck_materials),
            ("同步名称与资料", self.refresh_names_requested.emit),
            (
                "统计与资料缺口",
                lambda: self.inspect_requested.emit(
                    dict(统计=roundup.statistics(r.draft), 采集=r.draft["snapshot"].get("reason", ""))
                ),
            ),
        ]:
            menu.addAction(label, lambda _=False, fn=action: self._guard(fn))
        more.setMenu(menu)
        dates.addWidget(more)

        # Right-hand detail panel
        detail = QWidget()
        detail.setObjectName("CardPanel")
        detail.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        detail.setAccessibleName("任务详情")
        layout = QVBoxLayout(detail)
        layout.setContentsMargins(CARD_PADDING, CARD_PADDING, CARD_PADDING, CARD_PADDING)
        layout.setSpacing(CONTROL_GAP)

        header = QHBoxLayout()
        self.launch_title = QLabel()
        self.launch_title.setObjectName("SectionTitle")
        self.launch_title.setWordWrap(True)
        self.launch_title.setTextInteractionFlags(
            Qt.TextInteractionFlag.LinksAccessibleByMouse | Qt.TextInteractionFlag.LinksAccessibleByKeyboard
        )
        self.launch_title.linkActivated.connect(self._edit_current_launch_name)
        header.addWidget(self.launch_title, 1)

        self.launch_status = QLabel()
        self.launch_status.setObjectName("StatusBadge")
        self.launch_status.setAlignment(Qt.AlignmentFlag.AlignCenter)
        header.addWidget(self.launch_status, 0, Qt.AlignmentFlag.AlignTop)
        layout.addLayout(header)

        self.launch_name_controls = QWidget()
        name_row = QHBoxLayout(self.launch_name_controls)
        name_row.setContentsMargins(0, 0, 0, 0)
        self.launch_name_edit = QLineEdit()
        self.launch_name_edit.setPlaceholderText("本期任务名称（可直接修改）")
        self.launch_name_edit.setObjectName("LaunchNameEdit")
        name_row.addWidget(self.launch_name_edit, 1)
        self.save_launch_name_button = QPushButton(tr("production.save_name"))
        self.save_launch_name_button.setObjectName("SaveLaunchName")
        self.save_launch_name_button.setAutoDefault(False)
        self.save_launch_name_button.clicked.connect(lambda: self._guard(self.save_launch_name))
        name_row.addWidget(self.save_launch_name_button)
        self.launch_name_edit.returnPressed.connect(lambda: self._guard(self.save_launch_name))
        self.launch_name_controls.hide()
        layout.addWidget(self.launch_name_controls)
        self.launch_name_edit.textEdited.connect(self._stage_launch_name)

        body = QWidget()
        self.launch_detail_body = body
        card = QVBoxLayout(body)
        card.setContentsMargins(0, 0, 0, 0)
        card.setSpacing(10)

        self.launch_time = QLabel()
        self.launch_rocket = QLabel()
        self.launch_meta_icons = []
        for field in (self.launch_time, self.launch_rocket):
            row = QHBoxLayout()
            row.setSpacing(10)
            icon = QLabel()
            icon.setFixedSize(24, 24)
            self.launch_meta_icons.append(icon)
            row.addWidget(icon, 0, Qt.AlignmentFlag.AlignTop)
            field.setObjectName("MutedText")
            field.setTextFormat(Qt.TextFormat.PlainText)
            field.setWordWrap(True)
            row.addWidget(field, 1)
            card.addLayout(row)

        card.addSpacing(4)
        self.launch_summary_title = QLabel("任务简介")
        self.launch_summary_title.setObjectName("SectionTitle")
        card.addWidget(self.launch_summary_title)
        self.launch_summary = QLabel()
        self.launch_summary.setObjectName("MutedText")
        self.launch_summary.setTextFormat(Qt.TextFormat.PlainText)
        self.launch_summary.setWordWrap(True)
        card.addWidget(self.launch_summary)

        r.before_task_edit = self.checkpoint_requested.emit
        r.task_edited.connect(self._launch_name_saved)

        actions = QHBoxLayout()
        full = QPushButton("编辑本期内容")
        full.clicked.connect(lambda: self._guard(self.edit_launch_content))
        actions.addWidget(full)
        evidence = QPushButton(tr("production.show_evidence"))
        evidence.setObjectName("TextButton")
        evidence.setAutoDefault(False)
        evidence.clicked.connect(lambda: self._guard(self.show_task_evidence))
        actions.addWidget(evidence)
        self.launch_detail_actions = (full, evidence)
        actions.addStretch(1)

        for child in (actions, self.launch_details):
            divider = QFrame()
            divider.setObjectName("LaunchDetailDivider")
            divider.setFixedHeight(1)
            card.addWidget(divider)
            if child is actions:
                card.addLayout(actions)
            else:
                card.addWidget(child)

        layout.addWidget(body)
        layout.addStretch(1)

        summary = page_layout.takeAt(1).widget()
        page_layout.removeWidget(r.tasks)
        list_area = QWidget()
        left = QVBoxLayout(list_area)
        left.setContentsMargins(0, 0, 0, 0)
        left.setSpacing(8)
        left.addWidget(summary)
        self.launch_empty_card = EmptyStateCard(
            "当前统计区间暂无发射记录",
            "可点击右上角「补全中文资料」，或通过「更多 → 刷新发射列表（联网）」拉取本期发射任务。",
            "刷新发射列表（联网）",
            lambda: self._guard(r._refresh),
        )
        self.launch_empty_card.hide()
        left.addWidget(self.launch_empty_card)
        left.addWidget(r.tasks, 1)

        split = QSplitter()
        split.setHandleWidth(16)
        split.addWidget(list_area)
        detail_scroll = _wrap_scroll(detail)
        detail_scroll.setObjectName("LaunchDetailScroll")
        detail_scroll.setMinimumWidth(270)
        details_area = QWidget()
        right = QVBoxLayout(details_area)
        right.setContentsMargins(0, 15, 0, 0)
        right.addWidget(detail_scroll)
        split.addWidget(details_area)
        split.setStretchFactor(0, 5)
        split.setStretchFactor(1, 3)
        split.setSizes([790, 488])
        split.setChildrenCollapsible(False)
        page_layout.insertWidget(1, split, 1)

        r.tasks.setObjectName("LaunchTasks")
        for column in (1, 3, 4, 6, 7, 8, 9, 10, 11):
            r.tasks.setColumnHidden(column, True)
        hdr = r.tasks.horizontalHeader()
        visible_cols = (0, 2, 12, 5, 13)
        for column in visible_cols:
            hdr.moveSection(hdr.visualIndex(column), visible_cols.index(column))
        hdr.setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        hdr.setMinimumSectionSize(36)
        r.task_column_sizes = self.update_task_column_sizes
        self.update_task_column_sizes()
        r.tasks.horizontalHeaderItem(2).setText("任务名称")
        r.tasks.currentCellChanged.connect(lambda *_: self.update_launch_detail())

    def set_date_span(self, span: list[str] | None) -> None:
        if span:
            self.launch_date_hint.setText(f"统计区间：{span[0]} 至 {span[1]}（北京时间）")
        else:
            self.launch_date_hint.setText("")

    def show_task_evidence(self) -> None:
        if not self._detail_id:
            return
        item = next(i for i in self.roundup.draft["snapshot"]["items"] if i["ll2_id"] == self._detail_id)
        names = roundup.display_names(item)
        from translator.dictionary import load_dictionary

        terms = {
            k: v
            for k, v in load_dictionary().items()
            if k in [item.get(f) for f in ("english_name", "rocket", "site_name", "pad_name")]
        }
        self.inspect_requested.emit(
            dict(
                原始名称=item["english_name"],
                名称对应=names,
                核对状态=roundup.material_status(item),
                词典条目=terms,
                原始资料=item,
            )
        )

    def edit_launch_content(self) -> None:
        if not self._detail_id:
            raise ValueError("请选择要编辑的任务")
        from ui.launch_edit_dialog import LaunchEditDialog

        item = next(i for i in self.roundup.draft["snapshot"]["items"] if i["ll2_id"] == self._detail_id)
        LaunchEditDialog(self.parentWidget() or self, item).exec()

    def _stage_launch_name(self, text: str) -> None:
        if self._detail_id:
            self.material_edits.setdefault(self._detail_id, {})["name"] = text

    def _edit_current_launch_name(self, _link: str) -> None:
        if self.launch_name_edit.isEnabled():
            self.launch_name_controls.show()
            self.launch_name_edit.setFocus()
            self.launch_name_edit.selectAll()

    def save_launch_name(self) -> None:
        if not self._detail_id:
            raise ValueError("请选择要修改的任务")
        if not self.roundup.edit_task_field(self._detail_id, "name", self.launch_name_edit.text().strip()):
            self._launch_name_saved(self._detail_id)

    def _launch_name_saved(self, identifier: str) -> None:
        self.material_edits.pop(identifier, None)
        self.launch_name_controls.hide()
        self.update_launch_detail()
        self.changed.emit()

    def update_launch_detail(self) -> None:
        row = self.roundup.tasks.currentRow()
        has_rows = bool(self.roundup.draft["selection"])
        self.launch_empty_card.setVisible(not has_rows)
        if row < 0 or row >= len(self.roundup.draft["selection"]):
            self._detail_id = None
            self.launch_title.setText("请选择一项发射任务" if has_rows else "暂无发射任务")
            self.launch_title.setToolTip("")
            self.launch_details.clear()
            self.launch_status.hide()
            self.launch_detail_body.hide()
            self.launch_name_controls.hide()
            self.launch_name_edit.clear()
            self.launch_name_edit.setEnabled(False)
            self.save_launch_name_button.setEnabled(False)
            for button in self.launch_detail_actions:
                button.setEnabled(False)
                button.setToolTip("请先在左侧列表选择一项发射任务")
            return

        self.launch_status.show()
        self.launch_detail_body.show()
        for button in self.launch_detail_actions:
            button.setEnabled(True)
            button.setToolTip("")
        identifier = self.roundup.draft["selection"][row]["id"]
        item = next(i for i in self.roundup.draft["snapshot"]["items"] if i["ll2_id"] == identifier)
        names = roundup.display_names(item)
        if self._detail_id != identifier:
            self.launch_name_controls.hide()
        self.launch_name_edit.setEnabled(self.roundup.worker is None)
        self.save_launch_name_button.setEnabled(self.roundup.worker is None)
        self.launch_name_edit.setText(self.material_edits.get(identifier, {}).get("name", names["name"]))

        from services.roundup_style import event_result
        from utils.time import format_datetime

        self._detail_id = identifier
        colors = self.theme.theme.colors
        self.launch_title.setText(
            f'<a href="rename" style="color:{colors["text"]};text-decoration:none">{escape(names["name"])}</a>'
        )
        self.launch_title.setToolTip("点击修改本期任务名称\n原文：" + item["english_name"])
        label, state = launch_badge(event_result(item, self.roundup.draft))
        self.launch_status.setProperty("badgeState", state)
        self.launch_status.style().unpolish(self.launch_status)
        self.launch_status.style().polish(self.launch_status)
        self.launch_status.setText(label)
        self.launch_time.setText("发射时间\n" + (format_datetime(names.get("net", ""), "Asia/Shanghai")[:16] or "待确认"))
        self.launch_rocket.setText("火箭  " + (names["rocket"] or "待确认"))
        for icon, key in zip(self.launch_meta_icons, ("time", "rocket")):
            icon.setPixmap(QPixmap.fromImage(detail_icon(key, colors["text_subtle"])))
        translated = names.get("description_translation") if not names["summary"] else ""
        self.launch_summary_title.setText("任务简介 · AI 参考译文" if translated else "任务简介")
        self.launch_summary.setText((names["summary"] or translated or "暂无已核实的中文简介。")[:400])
        self.launch_summary.setToolTip("双击表格名称或按 F2 修改。原始名称和资料可在完整出处中查看。")
        orbit = roundup.event_context(item, self.roundup.draft)["orbit"]
        quantity = "待确认" if names["payload_count"] is None else str(names["payload_count"])
        facts = (
            ("location", "发射地点", names["location"], True),
            ("agency", "机构", names["provider"] + "（" + (names["organization_type"] or "类型待核对") + "）", False),
            ("payload", "载荷", names["payload"] or "缺少对应载荷名称", True),
            ("count", "数量", f"{quantity}（{names['quantity_source']}）", False),
            ("orbit", "目标轨道", orbit or "待补充", True),
        )
        rows = []
        for key, title, value, stacked in facts:
            self.launch_details.set_icon(key, detail_icon(key, colors["text_subtle"]))
            separator = "<br>" if stacked else " · "
            rows.append(
                f'<tr><td width="34" valign="top"><img src="detail:{key}"></td>'
                f'<td valign="middle"><b>{title}</b>{separator}{escape(value or "待补充")}</td></tr>'
            )
        self.launch_details.setHtml(
            f'<table cellspacing="0" cellpadding="5" width="100%" style="color:{colors["text_muted"]}">'
            + "".join(rows)
            + "</table>"
        )

    def update_task_column_sizes(self, width: int | None = None) -> None:
        table = self.roundup.tasks
        small = (width if width is not None else self.width()) < 1100
        header = table.horizontalHeader()
        header.setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        for column, col_width in (
            (0, 36 if small else 58),
            (12, 82 if small else 154),
            (5, 92 if small else 164),
            (13, 56 if small else 106),
        ):
            table.setColumnWidth(column, col_width)
        table.horizontalHeaderItem(5).setText("时间" if small else roundup.timezone_label(self.roundup.draft))
        table.horizontalHeaderItem(13).setText("结果" if small else "发射结果")
        blocked = table.blockSignals(True)
        for row in range(table.rowCount()):
            cell = table.item(row, 5)
            if cell:
                cell.setText(cell.toolTip()[5:16] if small else cell.toolTip()[:16])
        table.blockSignals(blocked)

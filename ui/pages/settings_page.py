"""SettingsPage: single-layer left navigation for AI, Rules, Voice, Cache, Appearance, and Advanced."""
import json

from PySide6.QtCore import QSize, Qt, Signal
from PySide6.QtWidgets import (
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QStackedWidget,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from config import app_version
from i18n import tr
from ui.component import configure_table
from ui.theme import CARD_PADDING, CONTROL_GAP, WORKSPACE_GAP
from ui.widgets.combo_box import RoundedComboBox as QComboBox


def _wrap_scroll(widget: QWidget) -> QScrollArea:
    widget.setMinimumSize(0, 0)
    area = QScrollArea()
    area.setWidgetResizable(True)
    area.setFrameShape(QFrame.Shape.NoFrame)
    area.setWidget(widget)
    return area


class SettingsPage(QWidget):
    """Flat left-sidebar settings page composing preferences, rules, voice setup, cache, and tools."""

    apply_preferences_requested = Signal()
    apply_rules_requested = Signal()
    save_voice_requested = Signal()
    open_terms_requested = Signal()
    launch_test_requested = Signal()
    diagnostics_requested = Signal()
    align_roundup_requested = Signal()
    alignment_settings_changed = Signal()
    voice_rules_changed = Signal()

    def __init__(self, workspace, preferences, rules, roundup_ctrl, workspace_tooltip_fn, guard, parent=None):
        super().__init__(parent)
        self.preferences = preferences
        self.rules = rules
        self.roundup = roundup_ctrl
        self._workspace_tooltip_fn = workspace_tooltip_fn
        self._guard = guard

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(WORKSPACE_GAP)

        body = QHBoxLayout()
        body.setContentsMargins(0, 0, 0, 0)
        body.setSpacing(14)

        self.settings_nav = QListWidget()
        self.settings_nav.setObjectName("SettingsNav")
        self.settings_nav.setFixedWidth(164)
        self.settings_nav.setSpacing(6)
        self.settings_nav.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.settings_stack = QStackedWidget()

        self.preferences.hide()
        self.preferences.workspace_button.show()

        # Voice & TTS settings form
        self.voice_settings = self.roundup.voice_page
        voice_form = self.roundup.voice_form
        voice_form.addRow(tr("display.timezone"), self.preferences.display_timezone_combo)
        voice_form.addRow(tr("production.translate_launches"), self.preferences.aerospace_translation_check)
        voice_form.addRow(tr("production.translation_mode"), self.preferences.aerospace_translation_mode_combo)

        r = self.roundup
        r.align_python = QLineEdit()
        r.align_model = QLineEdit()
        r.align_device = QLineEdit("cpu")
        r.align_language = QComboBox()
        r.align_language.addItems(
            ["Chinese", "English", "Cantonese", "Japanese", "Korean", "French", "German", "Italian", "Portuguese", "Russian", "Spanish"]
        )
        r.align_timeout = QSpinBox()
        r.align_timeout.setRange(10, 3600)
        r.align_timeout.setValue(600)
        for widget in (r.align_python, r.align_model, r.align_device, r.align_language, r.align_timeout):
            signal = (
                widget.textChanged
                if isinstance(widget, QLineEdit)
                else widget.currentTextChanged
                if isinstance(widget, QComboBox)
                else widget.valueChanged
            )
            signal.connect(lambda *_: self.alignment_settings_changed.emit())

        self.roundup._show_draft()
        self._build_pronunciation_editor(voice_form)

        from ui.voice_setup_panel import VoiceSetupPanel

        self.voice_setup = VoiceSetupPanel(workspace, self.voice_settings)

        from ui.cache_maintenance_panel import CacheMaintenancePanel

        self.maintenance = CacheMaintenancePanel(workspace)

        from ui.update_panel import UpdatePanel

        self.updates = UpdatePanel(workspace)

        ai_network = QWidget()
        ai_network_box = QVBoxLayout(ai_network)
        ai_network_box.setContentsMargins(0, 0, 8, 24)
        ai_network_box.setSpacing(WORKSPACE_GAP)
        ai_network_box.addWidget(self.preferences.ai_page)
        ai_network_box.addWidget(self.preferences.network_page)
        ai_network_box.addStretch(1)

        general = QWidget()
        general_box = QVBoxLayout(general)
        general_box.setContentsMargins(0, 0, 8, 24)
        general_box.setSpacing(WORKSPACE_GAP)
        general_box.addWidget(self.preferences.appearance_page)
        general_box.addWidget(self.preferences.about_page)
        general_box.addWidget(self.updates)
        general_box.addStretch(1)

        advanced = QWidget()
        advanced_box = QVBoxLayout(advanced)
        advanced_box.setContentsMargins(0, 0, 8, 24)
        advanced_box.setSpacing(WORKSPACE_GAP)
        advanced_box.addWidget(self.preferences.advanced_page)

        tools_card = QWidget()
        tools_card.setObjectName("CardPanel")
        tools_card.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        tools_layout = QVBoxLayout(tools_card)
        tools_layout.setContentsMargins(CARD_PADDING, CARD_PADDING, CARD_PADDING, CARD_PADDING)
        tools_layout.setSpacing(CONTROL_GAP)
        tools_title = QLabel("词典与诊断工具")
        tools_title.setObjectName("SectionTitle")
        tools_layout.addWidget(tools_title)
        tools_row = QHBoxLayout()
        self._btn("术语词典", self.open_terms_requested.emit, tools_row)
        self._btn("测试发射数据", self.launch_test_requested.emit, tools_row)
        self._btn("查看诊断", self.diagnostics_requested.emit, tools_row)
        self._btn(
            "工作区路径",
            lambda: QMessageBox.information(self, "当前工作区", self._workspace_tooltip_fn()),
            tools_row,
        )
        tools_row.addStretch(1)
        tools_layout.addLayout(tools_row)
        advanced_box.addWidget(tools_card)
        advanced_box.addStretch(1)

        sections = [
            ("AI 与搜索", _wrap_scroll(ai_network)),
            ("写作规则", _wrap_scroll(self.rules)),
            ("语音与配音", _wrap_scroll(self.voice_setup)),
            ("素材与缓存", self.maintenance),
            ("外观与关于", _wrap_scroll(general)),
            ("高级选项", _wrap_scroll(advanced)),
        ]
        for title, widget in sections:
            item = QListWidgetItem(title)
            item.setSizeHint(QSize(148, 42))
            self.settings_nav.addItem(item)
            self.settings_stack.addWidget(widget)

        self.settings_nav.currentRowChanged.connect(self.settings_stack.setCurrentIndex)
        self.settings_nav.setCurrentRow(0)
        body.addWidget(self.settings_nav)
        body.addWidget(self.settings_stack, 1)
        layout.addLayout(body, 1)

        footer_bar = QWidget()
        footer_bar.setObjectName("SettingsFooter")
        actions = QHBoxLayout(footer_bar)
        actions.setContentsMargins(0, 12, 0, 0)
        actions.addStretch(1)
        self.apply_button = self._btn("production.apply_settings", self.apply_preferences_requested.emit, actions, True)
        self.rules_button = self._btn("production.apply_rules", self.apply_rules_requested.emit, actions, True)
        self.voice_button = self._btn("production.save_voice", self.save_voice_requested.emit, actions, True)

        def show_actions(index: int) -> None:
            has_action = index in (0, 1, 2, 4, 5)
            footer_bar.setVisible(has_action)
            self.apply_button.setVisible(index in (0, 4, 5))
            self.rules_button.setVisible(index == 1)
            self.voice_button.setVisible(index == 2)

        self.settings_nav.currentRowChanged.connect(show_actions)
        show_actions(0)
        layout.addWidget(footer_bar)

    def _btn(self, key: str, slot, layout: QHBoxLayout, primary: bool = False) -> QPushButton:
        button = QPushButton(tr(key))
        button.setAutoDefault(False)
        if primary:
            button.setObjectName("PrimaryButton")
        button.clicked.connect(lambda _=False: self._guard(slot))
        layout.addWidget(button)
        return button

    def _build_pronunciation_editor(self, form: QFormLayout) -> None:
        r = self.roundup
        advanced = QWidget()
        advanced_form = QFormLayout(advanced)
        for label, widget in [
            ("强制对齐环境", r.align_python),
            ("对齐模型目录", r.align_model),
            ("对齐设备", r.align_device),
            ("对齐语言", r.align_language),
            ("对齐超时（秒）", r.align_timeout),
        ]:
            advanced_form.addRow(label, widget)
        align = QPushButton("对齐整稿")
        align.clicked.connect(lambda: self._guard(self.align_roundup_requested.emit))
        advanced_form.addRow("", align)
        advanced_form.addRow("高级 JSON 导入 / 导出", r.pronunciations)
        advanced_form.addRow("段间停顿（秒）", r.pause)
        advanced_form.addRow("无音频预览时长", r.preview_seconds)

        toggle = QPushButton("高级选项（对齐环境与底层参数）")
        toggle.setCheckable(True)
        toggle.toggled.connect(advanced.setVisible)
        toggle.setObjectName("TextButton")

        self.pronunciation_table = QTableWidget(0, 2)
        configure_table(self.pronunciation_table)
        self.pronunciation_table.setHorizontalHeaderLabels(["原文", "读法"])
        self.pronunciation_table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        self.pronunciation_table.setMinimumHeight(130)
        form.addRow("发音替换", self.pronunciation_table)

        add = QPushButton("添加读法")
        add.clicked.connect(lambda: self.pronunciation_table.insertRow(self.pronunciation_table.rowCount()))
        remove = QPushButton("删除选中读法")
        actions = QHBoxLayout()
        actions.addWidget(add)
        actions.addWidget(remove)
        actions.addStretch(1)
        form.addRow(actions)
        form.addRow(toggle)
        form.addRow(advanced)
        advanced.hide()

        def read() -> None:
            try:
                rules = json.loads(r.pronunciations.toPlainText())
            except ValueError:
                return
            if not isinstance(rules, dict):
                return
            self.pronunciation_table.blockSignals(True)
            self.pronunciation_table.setRowCount(len(rules))
            for row, (source, value) in enumerate(rules.items()):
                self.pronunciation_table.setItem(row, 0, QTableWidgetItem(source))
                self.pronunciation_table.setItem(row, 1, QTableWidgetItem(value))
            self.pronunciation_table.blockSignals(False)

        def store() -> None:
            rules = {}
            for row in range(self.pronunciation_table.rowCount()):
                source = self.pronunciation_table.item(row, 0)
                value = self.pronunciation_table.item(row, 1)
                if source and source.text().strip() and value:
                    rules[source.text().strip()] = value.text()
            r.pronunciations.blockSignals(True)
            r.pronunciations.setPlainText(json.dumps(rules, ensure_ascii=False, indent=2))
            r.pronunciations.blockSignals(False)
            r._voice_changed()
            self.voice_rules_changed.emit()

        r.pronunciations.textChanged.connect(read)
        self.pronunciation_table.itemChanged.connect(store)
        read()

        def remove_rule() -> None:
            row = self.pronunciation_table.currentRow()
            if row >= 0:
                self.pronunciation_table.removeRow(row)
                store()

        remove.clicked.connect(remove_rule)

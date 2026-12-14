"""Step 4 — ExportPage: Complete MP4 export, quick preview, Word/Markdown export, and output list."""
from PySide6.QtCore import Qt, QUrl, Signal
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QCheckBox,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QPushButton,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from i18n import tr
from ui.component import EmptyStateCard
from ui.theme import CARD_PADDING, CONTROL_GAP, WORKSPACE_GAP


class ExportPage(QWidget):
    """Export step: edition summary, output folder, MP4 export, Word/Markdown, and results."""

    review_script_requested = Signal()
    go_materials_requested = Signal()
    configure_voice_requested = Signal()
    choose_output_requested = Signal()
    export_complete_requested = Signal()
    preview_episode_requested = Signal()
    open_output_requested = Signal()
    export_docs_requested = Signal()
    history_toggled = Signal(bool)
    output_changed = Signal()

    def __init__(self, settings, guard, parent=None):
        super().__init__(parent)
        self._guard = guard

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 0, 8, 20)
        layout.setSpacing(WORKSPACE_GAP)

        # 1. Edition summary & voice readiness card
        review = QWidget()
        review.setObjectName("CardPanel")
        review.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        review_box = QVBoxLayout(review)
        review_box.setContentsMargins(CARD_PADDING, CARD_PADDING, CARD_PADDING, CARD_PADDING)
        review_box.setSpacing(CONTROL_GAP)
        self.export_hint = QLabel()
        self.export_hint.setObjectName("SectionTitle")
        self.export_hint.setWordWrap(True)
        review_box.addWidget(self.export_hint)

        scope_row = QHBoxLayout()
        self.export_contents = QLabel()
        self.export_contents.setWordWrap(True)
        scope_row.addWidget(self.export_contents, 1)
        review_btn = self._btn("production.review_script", self.review_script_requested.emit, scope_row)
        review_btn.setObjectName("TextButton")
        review_box.addLayout(scope_row)

        self.export_voice_row = QWidget()
        self.export_voice_row.setProperty("formGroup", True)
        voice_row = QHBoxLayout(self.export_voice_row)
        voice_row.setContentsMargins(0, 0, 0, 0)
        self.export_voice_state = QLabel()
        voice_row.addWidget(self.export_voice_state, 1)
        voice_btn = self._btn("production.configure_voice", self.configure_voice_requested.emit, voice_row)
        voice_btn.setObjectName("TextButton")
        review_box.addWidget(self.export_voice_row)
        self.empty_scope_card = EmptyStateCard(
            "当前尚未勾选任何新闻或发射内容",
            "请先返回「资料」或「稿件」页选择本期要播报的内容，再回来一键导出整期视频。",
            "前往资料页",
            self.go_materials_requested.emit,
        )
        self.empty_scope_card.hide()
        review_box.addWidget(self.empty_scope_card)
        layout.addWidget(review)

        # 2. Output destination & export actions card
        output = QWidget()
        output.setObjectName("CardPanel")
        output.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        output_box = QVBoxLayout(output)
        output_box.setContentsMargins(CARD_PADDING, CARD_PADDING, CARD_PADDING, CARD_PADDING)
        output_box.setSpacing(CONTROL_GAP)

        path_row = QHBoxLayout()
        path_label = QLabel(tr("video.output"))
        path_row.addWidget(path_label)
        self.output_edit = QLineEdit(settings.output_dir)
        self.output_edit.editingFinished.connect(self.output_changed.emit)
        path_row.addWidget(self.output_edit, 1)
        path_label.setBuddy(self.output_edit)
        self._btn("production.choose_output", self.choose_output_requested.emit, path_row)
        output_box.addLayout(path_row)

        primary_actions = QHBoxLayout()
        self.complete_export_button = self._btn("导出本期视频", self.export_complete_requested.emit, primary_actions, True)
        self.episode_preview_button = self._btn("预览本期（含配音）", self.preview_episode_requested.emit, primary_actions)
        open_btn = self._btn("production.open_output", self.open_output_requested.emit, primary_actions)
        open_btn.setObjectName("TextButton")
        primary_actions.addStretch(1)
        output_box.addLayout(primary_actions)

        self.news_formats = QWidget()
        self.news_formats.setProperty("formGroup", True)
        formats = QVBoxLayout(self.news_formats)
        formats.setContentsMargins(0, 0, 0, 0)
        docs_toggle = QPushButton("导出文稿（Word / Markdown）")
        docs_toggle.setObjectName("TextButton")
        docs_toggle.setCheckable(True)
        formats.addWidget(docs_toggle, 0, Qt.AlignmentFlag.AlignLeft)

        documents = QWidget()
        documents.setProperty("formGroup", True)
        form = QFormLayout(documents)
        self.word_check = QCheckBox("")
        self.word_check.setChecked(settings.export_word)
        self.markdown_check = QCheckBox("")
        self.markdown_check.setChecked(settings.export_markdown)
        form.addRow("Word 文档", self.word_check)
        form.addRow("Markdown 文稿", self.markdown_check)
        doc_actions = QHBoxLayout()
        self.export_news_button = self._btn("导出所选文稿", self.export_docs_requested.emit, doc_actions)
        doc_actions.addStretch(1)
        form.addRow(doc_actions)
        documents.hide()
        formats.addWidget(documents)
        docs_toggle.toggled.connect(documents.setVisible)
        output_box.addWidget(self.news_formats)
        layout.addWidget(output)

        # 3. Output results list card
        results = QWidget()
        results.setObjectName("CardPanel")
        results.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        results_box = QVBoxLayout(results)
        results_box.setContentsMargins(CARD_PADDING, CARD_PADDING, CARD_PADDING, CARD_PADDING)
        results_bar = QHBoxLayout()
        self.result_title = QLabel("本期成果")
        self.result_title.setObjectName("SectionTitle")
        results_bar.addWidget(self.result_title, 1)
        self.history_toggle = QPushButton("查看历史成果")
        self.history_toggle.setCheckable(True)
        self.history_toggle.toggled.connect(self.history_toggled.emit)
        results_bar.addWidget(self.history_toggle)
        results_box.addLayout(results_bar)

        self.output_files = QListWidget()
        self.output_files.setProperty("flat", True)
        self.output_files.itemDoubleClicked.connect(
            lambda item: QDesktopServices.openUrl(QUrl.fromLocalFile(item.data(Qt.ItemDataRole.UserRole)))
        )
        self.output_hint = QLabel()
        self.output_hint.setObjectName("MutedText")
        results_box.addWidget(self.output_hint)
        results_box.addWidget(self.output_files, 1)
        layout.addWidget(results, 1)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setWidget(page)
        outer.addWidget(scroll, 1)

    def _btn(self, key: str, slot, layout: QHBoxLayout, primary: bool = False) -> QPushButton:
        button = QPushButton(tr(key))
        button.setAutoDefault(False)
        if primary:
            button.setObjectName("PrimaryButton")
        button.clicked.connect(lambda _=False: self._guard(slot))
        layout.addWidget(button)
        return button

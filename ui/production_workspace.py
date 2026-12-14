"""ProductionWorkspace: pure main shell composing WorkspaceController and 5 native pages."""
from html import escape
import json
import logging
from pathlib import Path
import re

from PySide6.QtCore import QPointF, QSize, Qt, Signal
from PySide6.QtGui import QPainter, QPen, QPolygonF
from PySide6.QtWidgets import (
    QApplication,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QMenu,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QSizePolicy,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from config import app_version
from i18n import tr
from resources import resource_path, workspace_path
from services.episode import includes_news
from ui.component import WorkflowNavDelegate
from ui.launch_roundup_dialog import LaunchRoundupDialog
from ui.news_workspace import NewsWorkspace
from ui.pages.export_page import ExportPage
from ui.pages.materials_page import MaterialsPage
from ui.pages.media_page import MediaPage
from ui.pages.script_page import ScriptPage
from ui.pages.settings_page import SettingsPage
from ui.prompt_studio_dialog import PromptStudioDialog
from ui.settings_dialog import SettingsDialog
from ui.theme import PAGE_MARGIN, WORKSPACE_GAP
from ui.video_download_dialog import VideoDownloadDialog
from ui.video_intro_dialog import VideoIntroDialog
from ui.widgets.combo_box import RoundedComboBox as QComboBox
from ui.widgets.dashboard_panel import DashboardPanel
from ui.widgets.feed_panel import FeedPanel
from ui.widgets.log_panel import LogPanel
from ui.workspace_controller import WorkspaceController

WORKFLOW_PAGES = ("materials", "script", "media", "export")
STEP_GUIDES = (
    "第 1 步：采集并勾选本期要播报的新闻与发射任务，完成后点击右下角「下一步」进入稿件页。",
    "第 2 步：让 AI 生成或手动微调口播稿与摘要，确认无误后点击「下一步」进行配音与画面预览。",
    "第 3 步：试听并生成配音、预览画面与配乐，满意后点击「下一步」导出整期视频。",
    "第 4 步：核对本期内容与输出目录，点击「导出本期视频」一键合成带配音和字幕的 MP4。",
)


class TaskSummary(QLabel):
    def setText(self, text: str) -> None:
        self.setToolTip(text)
        compact = text.splitlines()[0] if text else ""
        if compact.startswith("已导出："):
            compact = "导出完成，可在导出页打开成果。"
        elif any(tag in compact for tag in ("分页完整", "参考译文", "确认状态分开显示", "未联网")):
            count = re.search(r"(\d+)\s*[条项个]", compact)
            prefix = "发射资料已更新" if ("发射" in compact or "资料" in compact) else "数据已更新"
            compact = f"{prefix}（{count.group(1)} 条）· 详情见日志" if count else f"{prefix} · 详情见日志"
        elif re.search(r"Traceback|HTTPS?ConnectionPool|HTTPError|NameResolutionError|WinError|No such file", compact):
            compact = (
                "采集不完整，请重试联网刷新；详情见任务与日志。"
                if "采集" in compact or "刷新" in compact
                else "操作未完成，详情见任务与日志。"
            )
        super().setText(compact if len(compact) <= 150 else compact[:147] + "…")


class EditionPeriodButton(QPushButton):
    def __init__(self) -> None:
        super().__init__()
        self.full_text = self.short_text = ""
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.setMinimumWidth(140)

    def set_caption(self, full: str, short: str) -> None:
        self.full_text, self.short_text = full, short
        self.setMaximumWidth(max(150, self.fontMetrics().horizontalAdvance(full) + 55))
        self._fit_caption()

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._fit_caption()

    def _fit_caption(self) -> None:
        metrics = self.fontMetrics()
        width = max(0, self.width() - 49)
        text = self.full_text if metrics.horizontalAdvance(self.full_text) <= width else self.short_text
        self.setText(metrics.elidedText(text, Qt.TextElideMode.ElideRight, width))

    def paintEvent(self, event) -> None:
        super().paintEvent(event)
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        pen = QPen(self.palette().buttonText().color(), 1.4)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
        painter.setPen(pen)
        x, y = self.width() - 25, self.height() / 2
        painter.drawPolyline(QPolygonF([QPointF(x - 4, y - 2), QPointF(x, y + 2), QPointF(x + 4, y - 2)]))


class ProductionWorkspace(QWidget):
    """Main production shell: header, 4-step workflow nav, 5 native pages, footer, and inspector."""

    close_ready = Signal()
    settings_applied = Signal()
    workspace_requested = Signal(str)
    update_ready = Signal()
    uninstall_ready = Signal()

    def __init__(self, settings, feeds, theme, parent=None) -> None:
        super().__init__(parent)
        self.setObjectName("ProductionWorkspace")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.theme = theme
        self._last_page = 0
        self._last_diagnostic = None
        self.controller = WorkspaceController(self, settings)

        # Persistent child components (embedded natively, zero runtime widget surgery)
        self.feed_panel = FeedPanel(feeds)
        self.dashboard = DashboardPanel(settings, embedded=True)
        self.news = NewsWorkspace(self)
        self.roundup = LaunchRoundupDialog(settings, self, embedded=True)
        self.news.voice_settings = self.roundup.voice_settings
        self.news.in_edition = lambda article: includes_news(self.controller.episode, article)
        self.intro = VideoIntroDialog(Path(settings.output_dir) / "video-cards", embedded=True)
        self.downloads = VideoDownloadDialog(workspace_path() or Path(settings.output_dir).parent, [], embedded=True)
        self.preferences = SettingsDialog(settings, embedded=True)
        self.preferences._model_timer.stop()
        self.rules = PromptStudioDialog(settings, embedded=True)

        self._build()
        self._connect()
        self.controller.start()

    # ── Shell Construction ───────────────────────────────────────────────────

    def button(self, key: str, action, layout: QHBoxLayout, primary: bool = False) -> QPushButton:
        btn = QPushButton(tr(key))
        btn.setProperty("productionKey", key)
        btn.setAutoDefault(False)
        if primary:
            btn.setObjectName("PrimaryButton")
        btn.clicked.connect(lambda _=False: self.guard(action))
        layout.addWidget(btn)
        return btn

    def guard(self, action) -> None:
        try:
            action()
        except (OSError, ValueError, KeyError, RuntimeError, TypeError) as error:
            self.task_text.setText(str(error))
            logging.getLogger(__name__).warning("%s", error)

    def _build(self) -> None:
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        # 1. Top Header
        top = QWidget()
        top.setObjectName("ProductionHeader")
        header = QHBoxLayout(top)
        header.setContentsMargins(28, 12, 25, 12)
        header.setSpacing(17)

        self.workspace_label = QLabel()
        self.workspace_label.setToolTip(str(workspace_path() or Path(self.controller.settings.output_dir).parent))

        self.edition_button = QPushButton()
        self.edition_button.setFlat(True)
        self.edition_button.setObjectName("EditionTitle")
        self.edition_button.setMaximumWidth(220)
        self.edition_button.clicked.connect(self._edit_title)
        header.addWidget(self.edition_button)
        header.addSpacing(18)

        self.dashboard.report_title_line.setMaximumWidth(220)
        header.addWidget(self.dashboard.report_title_line)
        self.dashboard.report_title_line.hide()
        self.dashboard.report_title_line.editingFinished.connect(self._finish_title)

        self.content = QComboBox()
        self.content.addItem(tr("production.news"), "news")
        self.content.addItem(tr("production.roundup"), "roundup")

        self.period = EditionPeriodButton()
        self.period.setObjectName("EditionPeriod")
        self.period.setAutoDefault(False)
        self.period.clicked.connect(lambda: self.guard(self.controller.edit_episode))
        header.addWidget(self.period, 1)
        header.addStretch()

        self.save_button = self.button("production.save", self.controller.save, header)
        self.settings_button = self.button("settings", self.show_settings, header)
        self.settings_button.setCheckable(True)
        more = QPushButton(tr("production.more"))
        menu = QMenu(more)
        menu.addAction(tr("production.workspace"), self.controller.choose_workspace)
        menu.addAction(tr("production.open_edition"), lambda: self.guard(self.controller.open_edition))
        more.setMenu(menu)
        header.addWidget(more)
        for action in (self.save_button, self.settings_button, more):
            action.setProperty("headerAction", True)
        outer.addWidget(top)

        # 2. Body: Left Navigation + Main Content
        body = QHBoxLayout()
        body.setContentsMargins(0, 0, 0, 0)
        body.setSpacing(0)

        self.navigation = QListWidget()
        self.navigation.setObjectName("ProductionNav")
        self.navigation.setFixedWidth(208)
        self.navigation.setItemDelegate(WorkflowNavDelegate(self.navigation))
        self.navigation.setMouseTracking(True)
        self.navigation.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        for key in WORKFLOW_PAGES:
            item = QListWidgetItem(tr("production." + key))
            item.setSizeHint(QSize(208, 72))
            self.navigation.addItem(item)
        body.addWidget(self.navigation)

        content_box = QVBoxLayout()
        content_box.setContentsMargins(PAGE_MARGIN, PAGE_MARGIN, PAGE_MARGIN, 16)
        content_box.setSpacing(WORKSPACE_GAP)

        page_header = QHBoxLayout()
        title_box = QVBoxLayout()
        title_box.setContentsMargins(0, 0, 0, 0)
        title_box.setSpacing(2)
        self.page_title = QLabel(tr("production.materials"))
        self.page_title.setObjectName("PageTitle")
        title_box.addWidget(self.page_title)
        self.step_guide = QLabel(STEP_GUIDES[0])
        self.step_guide.setObjectName("MutedText")
        self.step_guide.setWordWrap(True)
        title_box.addWidget(self.step_guide)
        page_header.addLayout(title_box, 1)
        page_header.addWidget(self.content, 0, Qt.AlignmentFlag.AlignTop)
        content_box.addLayout(page_header)

        # 5 Native Pages
        self.pages = QStackedWidget()
        self.materials_page = MaterialsPage(self.news, self.roundup, self.feed_panel, self.dashboard, self.theme, self.guard, self)
        self.script_page = ScriptPage(self.news, self.roundup, self)
        self.media_page = MediaPage(self.news, self.roundup, self.intro, self.downloads, self.controller.episode, self.guard, self)
        self.export_page = ExportPage(self.controller.settings, self.guard, self)
        self.settings_page = SettingsPage(self, self.preferences, self.rules, self.roundup, self.workspace_label.toolTip, self.guard, self)

        for page in (self.materials_page, self.script_page, self.media_page, self.export_page, self.settings_page):
            self.pages.addWidget(page)
        content_box.addWidget(self.pages, 1)
        body.addLayout(content_box, 1)
        outer.addLayout(body, 1)

        # Wire clean component callbacks
        self.roundup.hide()
        self.roundup.tabs.hide()
        self.roundup.inspect_data = self.inspect
        self.roundup.open_rules = self.open_rules
        self.roundup.export_directory = lambda: self.export_page.output_edit.text().strip()
        self.roundup.request_voice_setup = self.show_voice_settings
        self.roundup.voice_setup_busy = lambda: self.settings_page.voice_setup.worker is not None
        self.intro.edition_scope = self.controller.export_scope
        self.preferences.open_rules = self.open_rules
        self.preferences.open_workspace = self.controller.choose_workspace
        self.preferences.discover_models = lambda: self.guard(lambda: self.controller.start_diagnostic("models"))
        self.preferences.check_connection = lambda: self.guard(lambda: self.controller.start_diagnostic("connection"))
        for component in (self.roundup, self.intro, self.downloads, self.preferences, self.rules):
            component.inline_error = lambda message: self.task_text.setText(str(message))

        # 3. Collapsible Inspector, Log Panel, and Footer
        self._build_inspector(outer)
        self.log = LogPanel()
        self.log.setMaximumHeight(180)
        self.log.hide()
        self.log.apply_theme(self.theme)
        outer.addWidget(self.log)

        footer = QWidget()
        footer.setObjectName("ProductionFooter")
        strip = QHBoxLayout(footer)
        strip.setContentsMargins(26, 10, 26, 10)
        strip.setSpacing(12)
        status_dot = QLabel()
        status_dot.setObjectName("WorkflowStatusDot")
        status_dot.setFixedSize(17, 17)
        strip.addWidget(status_dot)
        self.task_text = TaskSummary(tr("ready"))
        self.task_text.setObjectName("MutedText")
        self.task_text.setWordWrap(True)
        self.task_text.setMaximumHeight(65)
        strip.addWidget(self.task_text, 1)
        self.task_progress = QProgressBar()
        self.task_progress.setMaximumWidth(150)
        self.task_progress.hide()
        strip.addWidget(self.task_progress)
        self.cancel_tasks = self.button("production.cancel_tasks", self.controller.cancel_all, strip)
        self.cancel_tasks.setObjectName("TextButton")
        self.last_diagnostic_button = self.button("查看诊断", lambda: self.inspect(self._last_diagnostic), strip)
        self.last_diagnostic_button.setObjectName("TextButton")
        self.last_diagnostic_button.hide()
        self.log_toggle = QPushButton(tr("production.show_log"))
        self.log_toggle.setCheckable(True)
        self.log_toggle.setObjectName("TextButton")
        strip.addWidget(self.log_toggle)
        self.previous_button = self.button("production.previous_step", self.previous_step, strip)
        self.next_button = self.button("production.next_step", self.next_step, strip, True)
        outer.addWidget(footer)

        self.log_toggle.toggled.connect(self.log.setVisible)
        self.navigation.setCurrentRow(0)
        self.pages.setCurrentIndex(0)

    def _build_inspector(self, layout: QVBoxLayout) -> None:
        self.inspector = QWidget()
        box = QVBoxLayout(self.inspector)
        row = QHBoxLayout()
        row.addWidget(QLabel("详细资料与诊断"), 1)
        self.button("复制诊断", lambda: QApplication.clipboard().setText(self.inspector_text.toPlainText()), row)
        self.button("关闭", self.inspector.hide, row)
        box.addLayout(row)
        self.inspector_text = QPlainTextEdit()
        self.inspector_text.setReadOnly(True)
        box.addWidget(self.inspector_text)
        self.inspector.setMaximumHeight(230)
        self.inspector.hide()
        layout.addWidget(self.inspector)

    # ── Signal Wiring ────────────────────────────────────────────────────────

    def _connect(self) -> None:
        c = self.controller
        self.theme.theme_changed.connect(self.materials_page.update_launch_detail)
        self.navigation.currentRowChanged.connect(self.pages.setCurrentIndex)
        self.navigation.currentRowChanged.connect(self._navigated)
        self.content.currentIndexChanged.connect(c.apply_mode)

        # MaterialsPage
        self.materials_page.tab_changed.connect(self._materials_changed)
        self.materials_page.refresh_names_requested.connect(lambda: self.guard(c.refresh_names))
        self.materials_page.inspect_requested.connect(self.inspect)
        self.materials_page.checkpoint_requested.connect(c.checkpoint)
        self.materials_page.changed.connect(self._on_material_saved)
        self.dashboard.start_requested.connect(lambda: self.guard(c.start_news_collect))
        self.dashboard.edit_episode_requested.connect(lambda: self.guard(c.edit_episode))
        self.dashboard.settings_changed.connect(c.notify_changed)
        self.feed_panel.feeds_changed.connect(c.notify_changed)
        for ctrl in (self.dashboard.date_mode_combo, self.dashboard.launch_range_combo):
            ctrl.currentIndexChanged.connect(c.remember_source_dates)
        for ctrl in (
            self.dashboard.start_date_edit,
            self.dashboard.end_date_edit,
            self.dashboard.launch_start_date_edit,
            self.dashboard.launch_end_date_edit,
        ):
            ctrl.dateChanged.connect(c.remember_source_dates)

        # News & Roundup controllers
        self.news.collect_requested.connect(lambda: self.guard(c.start_news_collect))
        self.news.write_requested.connect(lambda: self.guard(c.start_news_write))
        self.news.changed.connect(c.notify_changed)
        self.news.changed.connect(c.sync_news_voice)
        self.news.article_changed.connect(c.sync_news_voice)
        self.news.oral_modified.connect(c.sync_edited_news_oral)
        self.news.narration_requested.connect(lambda: self.guard(c.propose_news_voice))
        self.news.retry_requested.connect(lambda: self.guard(c.retry_news_narrations))
        self.news.voice_requested.connect(self.open_news_voice)
        self.news.diagnostic_requested.connect(self.inspect_news_failure)
        self.news.image_requested.connect(lambda article, options: self.guard(lambda: c.start_news_image(article, options)))

        self.roundup.job_changed.connect(c.poll)
        self.roundup.job_changed.connect(self.materials_page.update_launch_detail)
        self.roundup.job_changed.connect(lambda: c.stop_preview() if self.roundup.worker is not None else None)
        self.roundup.draft_changed.connect(c.notify_changed)
        self.roundup.segment_list.currentRowChanged.connect(c.on_roundup_voice_selection_changed)
        self.roundup.preview_ready.connect(c.on_audio_preview_ready)
        self.roundup.sample_ready.connect(c.on_voice_sample_ready)
        self.roundup.tts_state_changed.connect(
            lambda msg: self.task_text.setText(msg) if c.worker and c.worker_kind.startswith("voice_") else None
        )

        # ScriptPage
        self.script_page.update_names_requested.connect(lambda: self.guard(c.update_script_names))

        # MediaPage
        mp = self.media_page
        mp.tab_changed.connect(self._media_changed)
        mp.configure_voice_requested.connect(self.show_voice_settings)
        mp.voice_sample_requested.connect(c.voice_sample)
        mp.voice_segment_changed.connect(c.on_voice_selected)
        mp.listen_requested.connect(c.listen_roundup)
        mp.synthesize_requested.connect(c.synthesize_media)
        mp.voice_text_changed.connect(c.edit_voice_text)
        mp.preview_requested.connect(c.request_visible_preview)
        mp.preview_toggle_requested.connect(c.toggle_preview)
        mp.preview_seek_requested.connect(c.seek_preview)
        mp.preview_seek_begin.connect(c.begin_preview_seek)
        mp.preview_seek_end.connect(c.end_preview_seek)
        mp.preview_image_clicked.connect(c.browse_launch_preview)
        mp.jump_task_requested.connect(c.jump_task)
        mp.show_sync_requested.connect(c.show_sync)
        mp.show_shots_requested.connect(c.show_shot_settings)
        mp.regenerate_audio_requested.connect(lambda: c.news_audio(force=True) if c.mode == "news" else self.roundup._audio_one())
        mp.music_panel.changed.connect(lambda changes: self.guard(lambda: c.update_music(changes)))
        mp.music_panel.audition_started.connect(c.stop_preview)
        mp.music_panel.mix_requested.connect(lambda: self.guard(c.listen_mix))
        mp.music_panel.failed.connect(lambda msg: self.task_text.setText(msg))

        # ExportPage
        ep = self.export_page
        ep.review_script_requested.connect(self._review_export_scope)
        ep.go_materials_requested.connect(lambda: self.navigation.setCurrentRow(0))
        ep.configure_voice_requested.connect(self.show_voice_settings)
        ep.choose_output_requested.connect(c.choose_output)
        ep.export_complete_requested.connect(c.export_complete)
        ep.preview_episode_requested.connect(lambda: c.export_complete(preview=True))
        ep.open_output_requested.connect(c.open_output)
        ep.export_docs_requested.connect(c.start_news_export)
        ep.history_toggled.connect(lambda _: c.refresh_files())
        ep.output_changed.connect(c.notify_changed)

        # SettingsPage
        sp = self.settings_page
        sp.apply_preferences_requested.connect(c.apply_preferences)
        sp.apply_rules_requested.connect(c.apply_rules)
        sp.save_voice_requested.connect(self.roundup._save_voice)
        sp.open_terms_requested.connect(c.open_terms)
        sp.launch_test_requested.connect(lambda: c.start_diagnostic("launch"))
        sp.diagnostics_requested.connect(lambda: self.inspect(dict(version=app_version(), tasks=[r[:3] for r in c.task_rows()])))
        sp.align_roundup_requested.connect(c.align_roundup)
        sp.alignment_settings_changed.connect(c.on_alignment_settings_changed)
        sp.voice_rules_changed.connect(c.voice_refresh)
        sp.voice_setup.changed.connect(c.poll)
        self.preferences.accepted.connect(lambda: self.guard(c.apply_preferences))
        self.rules.accepted.connect(lambda: self.guard(c.apply_rules))

    # ── Navigation & Shell Helpers ───────────────────────────────────────────

    def _on_material_saved(self) -> None:
        self.controller._frame_key = self.controller._timeline_key = None
        self.controller.notify_changed()

    def _materials_changed(self, index: int) -> None:
        self.inspector.hide()
        if index in (0, 1):
            self.content.setCurrentIndex(index)

    def _media_changed(self, index: int) -> None:
        self.inspector.hide()
        if index == 0:
            self.controller.refresh_visible_voice()
        if index != 0:
            self.controller.release_preview()
        if index == 2:
            self.controller.sync_download_tasks()

    def media_route(self, index: int) -> None:
        if index > 2:
            index = 2
        unchanged = self.navigation.currentRow() == 2 and self.media.currentIndex() == index
        self.navigation.setCurrentRow(2)
        self.media.setCurrentIndex(index)
        if unchanged and index == 0:
            self.controller.refresh_visible_voice()
        if index == 2:
            self.controller.sync_download_tasks()

    def open_rules(self) -> None:
        self.show_settings()
        self.settings_page.settings_nav.setCurrentRow(1)
        from services.prompt_manager import PROMPT_TYPES

        self.rules.type_list.setCurrentRow(PROMPT_TYPES.index("roundup") if self.controller.mode == "roundup" else 0)

    def show_settings(self) -> None:
        self.navigation.blockSignals(True)
        self.navigation.setCurrentRow(-1)
        self.navigation.blockSignals(False)
        self.pages.setCurrentIndex(4)
        self._navigated(-1)
        self.page_title.setText(tr("settings"))

    def show_voice_settings(self) -> None:
        self.show_settings()
        self.settings_page.settings_nav.setCurrentRow(2)

    def show_about(self) -> None:
        self.show_settings()
        self.settings_page.settings_nav.setCurrentRow(4)

    def _navigated(self, index: int) -> None:
        self.inspector.hide()
        self.settings_button.setChecked(index < 0)
        if index != 2:
            self.controller.release_preview()
            self.intro._stop_preview()
        if index >= 0:
            self._last_page = index
            self.page_title.setText(self.navigation.item(index).text())
            self.step_guide.setText(STEP_GUIDES[index])
            self.step_guide.show()
        else:
            self.step_guide.setText("配置 AI 模型、写作规则、本地语音环境与缓存维护。")
            self.step_guide.show()
        if index == 0 and not self.controller._restoring and self.materials.currentIndex() < 2:
            self.materials.setCurrentIndex(self.content.currentIndex())
        if index == 1 and self.controller.mode == "news" and not self.controller._restoring:
            self.news.refresh_voice()
        if index == 2:
            self.controller.refresh_visible_voice()
        if index == 3:
            self.controller.refresh_files()
            self.controller.update_export_checks()
        self._workflow_navigation()

    def previous_step(self) -> None:
        index = self.navigation.currentRow()
        if index < 0:
            self.navigation.setCurrentRow(self._last_page)
        elif index > 0:
            self.navigation.setCurrentRow(index - 1)

    def next_step(self) -> None:
        index = self.navigation.currentRow()
        if index == 1:
            self.media.setCurrentIndex(0)
        if 0 <= index < len(WORKFLOW_PAGES) - 1:
            self.navigation.setCurrentRow(index + 1)

    def _workflow_navigation(self) -> None:
        index = self.navigation.currentRow()
        self.content.setVisible(index in (0, 1, 2))
        self.content.setAccessibleName(tr("production.content_mode"))
        self.previous_button.setVisible(index != 0)
        self.previous_button.setText(tr("production.return_to_workflow" if index < 0 else "production.previous_step"))
        has_next = 0 <= index < len(WORKFLOW_PAGES) - 1
        self.next_button.setVisible(has_next)
        if has_next:
            self.next_button.setText(tr("production.next_step") + "  ·  " + self.navigation.item(index + 1).text())

    def _review_export_scope(self) -> None:
        news_has = bool(self.news.selected_articles())
        launches_has = bool(self.controller.launch_count())
        if news_has != launches_has:
            self.content.setCurrentIndex(0 if news_has else 1)
        self.navigation.setCurrentRow(1)

    def open_news_voice(self, identifier: str) -> None:
        self.content.setCurrentIndex(self.content.findData("news"))
        if self.news.select_article(identifier):
            self.media_route(0)

    def inspect(self, value) -> None:
        self.inspector_text.setPlainText(json.dumps(value, ensure_ascii=False, indent=2, default=str))
        self.inspector.show()

    def record_diagnostic(self, value) -> None:
        self._last_diagnostic = value
        self.last_diagnostic_button.show()
        self.log.append_text(json.dumps(value, ensure_ascii=False, default=str))

    def inspect_news_failure(self, failure: dict) -> None:
        self.inspect(failure)
        if not failure.get("诊断"):
            return
        path = Path(failure["诊断"]).resolve()
        if not path.is_relative_to(resource_path("logs", "ai_raw").resolve()):
            return
        try:
            with path.open(encoding="utf-8") as stream:
                self.inspector_text.appendPlainText("\n" + stream.read(100000))
        except (OSError, ValueError):
            pass

    def _edit_title(self) -> None:
        self.edition_button.hide()
        self.dashboard.report_title_line.show()
        self.dashboard.report_title_line.setFocus()
        self.dashboard.report_title_line.selectAll()

    def _finish_title(self) -> None:
        self.dashboard.report_title_line.hide()
        self.edition_button.show()
        self.controller.update_header()

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        small = self.width() < 1100
        if hasattr(self, "materials_page") and small != self.materials_page._narrow_tasks:
            self.materials_page._narrow_tasks = small
            self.materials_page.update_task_column_sizes(self.width())

    def retranslate(self) -> None:
        self.controller.apply_mode()

    # ── Thin Compatibility Facade (for MainWindow, sub-panels, and tests) ────

    @property
    def settings(self): return self.controller.settings
    @settings.setter
    def settings(self, value): self.controller.settings = value
    @property
    def episode(self): return self.controller.episode
    @episode.setter
    def episode(self, value): self.controller.episode = value
    @property
    def mode(self): return self.controller.mode
    @property
    def worker(self): return self.controller.worker
    @property
    def timer(self): return self.controller.timer
    @property
    def _pending_leave(self): return self.controller._pending_leave
    @_pending_leave.setter
    def _pending_leave(self, value): self.controller._pending_leave = value
    @property
    def _discard(self): return self.controller._discard
    @_discard.setter
    def _discard(self, value): self.controller._discard = value
    @property
    def _frame_key(self): return self.controller._frame_key
    @_frame_key.setter
    def _frame_key(self, value): self.controller._frame_key = value
    @property
    def _timeline_key(self): return self.controller._timeline_key
    @_timeline_key.setter
    def _timeline_key(self, value): self.controller._timeline_key = value
    @property
    def preview_player(self): return getattr(self.controller, "preview_player", None)
    @property
    def materials(self): return self.materials_page.tabs
    @property
    def media(self): return self.media_page.tabs
    @property
    def settings_nav(self): return self.settings_page.settings_nav
    @property
    def updates(self): return self.settings_page.updates
    @property
    def maintenance(self): return self.settings_page.maintenance
    @property
    def voice_setup(self): return self.settings_page.voice_setup

    def save(self): return self.controller.save()
    def checkpoint(self): return self.controller.checkpoint()
    def content_state(self, *, for_poll=False): return self.controller.content_state(for_poll=for_poll)
    def snapshot(self): return self.controller.snapshot()
    def task_rows(self): return self.controller.task_rows()
    @property
    def results(self): return self.controller.results
    def busy(self): return self.controller.busy()
    def cancel_all(self): return self.controller.cancel_all()
    def request_leave(self, target="close", *, cancel_running=False): return self.controller.request_leave(target, cancel_running=cancel_running)
    def start_news_write(self): return self.controller.start_news_write()
    def start_news_collect(self): return self.controller.start_news_collect()
    def open_output(self): return self.controller.open_output()
    def import_legacy(self): return self.controller.import_legacy()
    def media_draft(self): return self.controller.media_draft()
    def align_roundup(self, identifier=None): return self.controller.align_roundup(identifier)
    def audition_sync(self, identifier, start, end): return self.controller.audition_sync(identifier, start, end)
    def _release_preview(self): return self.controller.release_preview()
    def _stop_preview(self): return self.controller.stop_preview()
    def _voice_refresh(self): return self.controller.voice_refresh()
    def _launch_detail(self): return self.materials_page.update_launch_detail()
    def _changed(self, *_): return self.controller.notify_changed()
    def _poll(self, *, initialize=False): return self.controller.poll(initialize=initialize)

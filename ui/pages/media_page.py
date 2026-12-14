"""Step 3 — MediaPage: Voice synthesis, synchronized frame preview, music, opener, and downloads."""
from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QCheckBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QMenu,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSlider,
    QSplitter,
    QVBoxLayout,
    QWidget,
)

from i18n import tr
from ui.component import AspectPreview, SegmentedTabs
from ui.music_panel import MusicPanel
from ui.theme import WORKSPACE_GAP
from ui.widgets.combo_box import RoundedComboBox as QComboBox


def _wrap_scroll(widget: QWidget) -> QScrollArea:
    widget.setMinimumSize(0, 0)
    area = QScrollArea()
    area.setWidgetResizable(True)
    area.setFrameShape(QFrame.Shape.NoFrame)
    area.setWidget(widget)
    return area


class MediaPage(QWidget):
    """Voice & Visuals step: persistent TTS/preview workspace, Opener editor, and Video downloads."""

    tab_changed = Signal(int)
    configure_voice_requested = Signal()
    voice_sample_requested = Signal()
    voice_segment_changed = Signal(int)
    listen_requested = Signal()
    synthesize_requested = Signal()
    voice_text_changed = Signal()
    preview_requested = Signal()
    preview_toggle_requested = Signal()
    preview_seek_requested = Signal()
    preview_seek_begin = Signal()
    preview_seek_end = Signal()
    preview_image_clicked = Signal(object)
    jump_task_requested = Signal(object)
    show_sync_requested = Signal()
    show_shots_requested = Signal()
    regenerate_audio_requested = Signal()

    def __init__(self, news, roundup_ctrl, intro, downloads, episode, guard, parent=None):
        super().__init__(parent)
        self.news = news
        self.roundup = roundup_ctrl
        self.intro = intro
        self.downloads = downloads
        self._guard = guard

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        self.tabs = SegmentedTabs()
        self._build_voice_tab(episode)
        self.tabs.addTab(_wrap_scroll(self.intro), tr("video.intro"))
        self.tabs.addTab(_wrap_scroll(self.downloads), tr("video_download.title"))
        self.tabs.currentChanged.connect(self.tab_changed.emit)
        outer.addWidget(self.tabs, 1)

    def _btn(self, key: str, slot, layout: QHBoxLayout, primary: bool = False) -> QPushButton:
        button = QPushButton(tr(key))
        button.setAutoDefault(False)
        if primary:
            button.setObjectName("PrimaryButton")
        button.clicked.connect(lambda _=False: self._guard(slot))
        layout.addWidget(button)
        return button

    def _build_voice_tab(self, episode) -> None:
        r = self.roundup
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 0, 8, 20)
        layout.setSpacing(WORKSPACE_GAP)

        setup_row = QHBoxLayout()
        self.voice_status = QLabel()
        self.voice_status.setObjectName("MutedText")
        self.voice_status.setWordWrap(True)
        setup_row.addWidget(self.voice_status)
        self._btn("production.configure_voice", self.configure_voice_requested.emit, setup_row)
        setup_row.addWidget(QLabel("音色"))
        r.speaker.setMaximumWidth(160)
        setup_row.addWidget(r.speaker)
        self.voice_sample_button = self._btn("试听音色", self.voice_sample_requested.emit, setup_row)
        setup_row.addStretch(1)
        layout.addLayout(setup_row)

        self.voice_segments = QComboBox()
        self.voice_segments.currentIndexChanged.connect(self.voice_segment_changed.emit)
        self.voice_segments.setObjectName("VoiceSegments")
        self.voice_segments.view().setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.voice_segments.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.voice_segments.setMinimumWidth(144)
        self.voice_scope = QLabel()
        self.voice_scope.setObjectName("MutedText")
        self.voice_scope.setBuddy(self.voice_segments)

        row = QHBoxLayout()
        row.addWidget(self.voice_scope)
        row.addWidget(self.voice_segments, 1)
        self.listen_button = self._btn("production.listen", self.listen_requested.emit, row)
        self.speech_button = self._btn("production.synthesize", self.synthesize_requested.emit, row, True)
        layout.addLayout(row)

        img_row = QHBoxLayout()
        self.voice_image_use = QCheckBox("使用本条配图")
        self.voice_image_use.setToolTip("取消后预览和导出不使用配图；可在资料页更换或导入自行找到的图片。")
        self.voice_image_use.toggled.connect(
            lambda enabled: self.news.set_image_use(self.news.current_article(), enabled)
        )
        img_row.addWidget(self.voice_image_use)
        self.voice_image_menu = QPushButton("管理画面素材")
        images = QMenu(self.voice_image_menu)
        images.addAction("读取或重试配图", lambda: self.news.request_image({}, article=self.news.current_article()))
        images.addAction(
            "选择候选图片",
            lambda: self._guard(lambda: self.news.choose_candidate(article=self.news.current_article())),
        )
        images.addAction("添加本地图片（可多选）", lambda: self.news.import_image(article=self.news.current_article()))
        images.addAction("选择已保存图片和顺序", lambda: self.news.edit_gallery(article=self.news.current_article()))
        images.addAction("添加本地视频", lambda: self.news.import_video(article=self.news.current_article()))
        images.addAction("剪裁视频（I / O）", lambda: self.news.trim_video(article=self.news.current_article()))
        images.addAction(
            "移除本条视频",
            lambda: self.news.request_image(dict(remove_video=True), article=self.news.current_article()),
        )
        self.voice_image_menu.setMenu(images)
        img_row.addWidget(self.voice_image_menu)
        img_row.addStretch(1)
        layout.addLayout(img_row)

        self.music_panel = MusicPanel()
        self.music_panel.set_edition(episode)
        layout.addWidget(self.music_panel)

        split = QSplitter()
        split.setChildrenCollapsible(False)

        text_pane = QWidget()
        left = QVBoxLayout(text_pane)
        left.setContentsMargins(0, 0, 0, 0)
        text_label = QLabel("口播文本")
        text_label.setObjectName("SectionTitle")
        left.addWidget(text_label)
        self.voice_text = QPlainTextEdit()
        left.addWidget(self.voice_text, 1)
        text_label.setBuddy(self.voice_text)
        self.voice_text.setToolTip("这里编辑口播；实际 TTS 输入在稿件页“最终朗读”下方预览。")
        self.voice_text.textChanged.connect(self.voice_text_changed.emit)
        self.play_state = QLabel()
        self.play_state.setWordWrap(True)
        left.addWidget(self.play_state)
        split.addWidget(text_pane)

        view_pane = QWidget()
        right = QVBoxLayout(view_pane)
        right.setContentsMargins(0, 0, 0, 0)
        preview_label = QLabel("画面预览")
        preview_label.setObjectName("SectionTitle")
        right.addWidget(preview_label)
        self.frame = AspectPreview(tr("production.preview_hint"))
        self.frame.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.frame.setMinimumSize(240, 135)
        self.frame.setObjectName("ProductionPreview")
        self.frame.setWordWrap(True)
        self.frame.image_clicked.connect(lambda pt: self._guard(lambda: self.preview_image_clicked.emit(pt)))
        right.addWidget(self.frame, 1)

        self.preview_slider = QSlider(Qt.Orientation.Horizontal)
        self.preview_slider.setObjectName("VideoPreviewSlider")
        self.preview_slider.setAccessibleName("整期音画预览位置")
        self.preview_slider.setEnabled(False)
        self.preview_slider.valueChanged.connect(lambda *_: self._guard(self.preview_seek_requested.emit))
        self.preview_slider.sliderPressed.connect(self.preview_seek_begin.emit)
        self.preview_slider.sliderReleased.connect(lambda: self._guard(self.preview_seek_end.emit))
        right.addWidget(self.preview_slider)

        time_row = QHBoxLayout()
        self.preview_clock = QLabel()
        self.preview_clock.setWordWrap(True)
        self.preview_clock.setObjectName("MutedText")
        time_row.addWidget(self.preview_clock, 1)
        self.preview_tasks = QComboBox()
        self.preview_tasks.setMinimumWidth(100)
        self.preview_tasks.setMaximumWidth(220)
        self.preview_tasks.activated.connect(
            lambda index: self._guard(lambda: self.jump_task_requested.emit(self.preview_tasks.itemData(index)))
        )
        time_row.addWidget(self.preview_tasks)
        right.addLayout(time_row)

        actions = QHBoxLayout()
        self.preview_button = self._btn("production.preview", self.preview_requested.emit, actions)
        self.preview_play = QPushButton("播放画面")
        self.preview_play.clicked.connect(lambda: self._guard(self.preview_toggle_requested.emit))
        actions.addWidget(self.preview_play)
        self.sync_button = QPushButton("同步与画面")
        sync_menu = QMenu(self.sync_button)
        sync_menu.addAction("同步校准", lambda: self._guard(self.show_sync_requested.emit))
        sync_menu.addAction("镜头编排（高级）", lambda: self._guard(self.show_shots_requested.emit))
        sync_menu.addAction("重新生成本条配音", lambda: self._guard(self.regenerate_audio_requested.emit))
        self.sync_button.setMenu(sync_menu)
        actions.addWidget(self.sync_button)
        actions.addStretch()
        right.addLayout(actions)

        split.addWidget(view_pane)
        split.setStretchFactor(0, 2)
        split.setStretchFactor(1, 3)
        split.setSizes([320, 600])
        layout.addWidget(split, 1)

        self.tabs.addTab(_wrap_scroll(page), tr("production.roundup_voice"))

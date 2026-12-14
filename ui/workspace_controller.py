"""State, persistence, worker orchestration, and preview controller for ProductionWorkspace."""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from dataclasses import replace
from datetime import date, datetime
from html import escape
import json
from math import ceil
from pathlib import Path
import time
from uuid import uuid4

from PySide6.QtCore import QDate, QObject, QTimer, Qt, QUrl
from PySide6.QtGui import QDesktopServices, QImage, QPixmap
from PySide6.QtWidgets import (
    QDialog,
    QDialogButtonBox,
    QDoubleSpinBox,
    QFileDialog,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QSpinBox,
)

from i18n import tr
from models.news import news_id
from resources import resource_path, workspace_path
from services import launch_roundup as roundup
from services.cancellation import TaskCancelledError
from services.episode import (
    DEFAULT_EPISODE_NAME,
    EPISODE_NAME_LIMIT,
    episode_name,
    includes_news,
    new_episode,
    opening_text,
    validate_episode,
)
from services.episode_music import DEFAULTS as MUSIC_DEFAULTS, settings as music_settings
from services.launch_data import load_existing, write_json
from services.production import export_news, prepare_news, validate_session
from services.settings import apply_settings, save_settings
from ui.launch_roundup_dialog import RoundupWorker
from ui.localize import set_ui_language
from ui.music_panel import MusicPlaylist
from ui.news_workspace import populate_voice_assets
from ui.widgets.date_range import LAUNCH_DATE_RANGES, NEWS_DATE_RANGES
from utils.time import parse_datetime

SOURCE_DATE_KEYS = (
    "date_mode",
    "start_date",
    "end_date",
    "launch_range",
    "launch_start_date",
    "launch_end_date",
)
_BACKGROUND = ThreadPoolExecutor(max_workers=3, thread_name_prefix="SpaceWeekly")


class WorkspaceController(QObject):
    """Owns session state, auto-recovery polling, background workers, and synchronized preview."""

    def __init__(self, workspace, settings):
        super().__init__(workspace)
        self.ws = workspace
        self.settings = settings
        self.worker = None
        self.worker_kind = ""
        self.mode = "news"
        self.image_worker = None
        self.aux_worker = None
        self.aux_kind = ""
        self._aux_config = None
        self._restoring = True
        self._saved_hash = ""
        self._observed_hash = ""
        self._observed_voice_hash = ""
        self._writing_input_digest = (None, None)
        self._recovery_write = None
        self._terms_refresh = None
        self._poster_future = None
        self._poster_request = None
        self._edition_revision = 0
        self._pending_leave = None
        self._discard = False
        self._recovery_blocked = False
        self.results: list[str] = []
        self.result_scopes: dict[str, str] = {}
        self._frame_key = None
        self._timeline_key = None
        self._audio_playback = False
        self._audio_ready = False
        self._audio_wants_play = False
        self._audio_pending_position = None
        self._preview_request_active = False
        self._preview_select_pending = False
        self._news_phase = ""
        self._export_activity = ""

        self.episode = new_episode()
        self.episode["review_range"] = list(roundup.default_range())

        self.preview_timer = QTimer(self)
        self.preview_timer.setInterval(16)
        self.preview_timer.timeout.connect(lambda: self.ws.guard(self._advance_preview))
        self._poster_timer = QTimer(self)
        self._poster_timer.setInterval(24)
        self._poster_timer.timeout.connect(self._poll_poster)
        self.timer = QTimer(self)
        self.timer.setInterval(500)
        self.timer.timeout.connect(self.poll)

    def start(self) -> None:
        self.restore()
        self._restore_source_dates()
        self.sync_edition_dates()
        self._restoring = False
        initial = self.content_state(for_poll=True)
        self._observed_hash = roundup.digest(initial)
        self._observed_voice_hash = self._voice_state_hash(initial)
        self._saved_preferences = self.preference_signature()
        self._saved_rules = self.rules_signature()
        self._pending_preferences = False
        self._pending_rules = False
        self._last_statuses = {
            key: c.status.text()
            for key, c in (("roundup", self.ws.roundup), ("intro", self.ws.intro), ("downloads", self.ws.downloads))
        }
        initial_hash = roundup.digest(self.content_state())
        if not self._saved_hash:
            self._saved_hash = initial_hash
        self._update_save_tooltip(initial_hash)
        self.timer.start()
        self.apply_mode()
        self.poll(initialize=True)

    # ── Mode & Header Sync ───────────────────────────────────────────────────

    def apply_mode(self) -> None:
        ws = self.ws
        self.mode = ws.content.currentData()
        ws.script_page.stack.setCurrentIndex(1 if self.mode == "roundup" else 0)
        if not self._restoring and ws.navigation.currentRow() == 0 and ws.materials.currentIndex() < 2:
            ws.materials.setCurrentIndex(ws.content.currentIndex())
        if getattr(self, "_media_mode", None) != self.mode:
            self.release_preview()
            self._frame_key = None
            self._media_mode = self.mode
            self._preview_news_id = self._roundup_focus_id = None
        ws.media.setTabText(0, "新闻配音" if self.mode == "news" else tr("production.roundup_voice"))
        self.preview_timer.setInterval(16)
        ws.export_page.complete_export_button.setText("导出本期视频")
        ws.export_page.episode_preview_button.setVisible(True)
        mp = ws.media_page
        mp.speech_button.setText("确认并生成本条配音" if self.mode == "news" else tr("production.synthesize"))
        mp.listen_button.setText("试听本条" if self.mode == "news" else tr("production.listen"))
        mp.preview_button.setText("预览新闻画面" if self.mode == "news" else tr("production.preview"))
        mp.preview_tasks.setVisible(self.mode == "roundup")
        mp.voice_scope.setVisible(self.mode == "news")
        mp.voice_segments.setPlaceholderText(tr("production.choose_news_for_voice") if self.mode == "news" else "")
        mp.voice_image_use.setVisible(self.mode == "news")
        mp.voice_image_menu.setVisible(self.mode == "news")
        ws.export_page.export_news_button.setVisible(True)
        ws.export_page.news_formats.setVisible(True)
        ws.export_page.export_hint.setText(
            f"第 {self.episode['number']} 期 · {self.episode['date']} · 导出为带配音和字幕的 MP4"
        )
        if ws.navigation.currentRow() == 3 and not self._restoring:
            self.refresh_files()
        self.refresh_visible_voice()
        self.update_header(check_saved=False)

    def update_header(self, *, check_saved: bool = True) -> None:
        ws = self.ws
        if not hasattr(ws, "period"):
            return
        s = self.current_settings()
        news_span = s.start_date + " - " + s.end_date if s.date_mode == "custom" else ws.dashboard.date_mode_combo.currentText()
        r = ws.roundup.draft
        ws.script_page.name_update_button.setVisible(bool(r.get("name_updates_pending")))
        ws.edition_button.setText(ws.dashboard.report_title_line.text() or "点击填写期次名称")
        ws.edition_button.setToolTip("点击修改期次名称\n" + ws.workspace_label.toolTip())
        span = self.episode.get("review_range")
        period = (
            (" — ".join(span) + " · " + tr("production.beijing_time"))
            if span
            else (r["start"] + " — " + r["end"] + " · " + roundup.timezone_label(r) if self.mode == "roundup" else news_span)
        )
        issue = tr("production.edition_number", number=self.episode["number"])
        display_span = span or (
            [r["start"], r["end"]] if self.mode == "roundup" else [s.start_date, s.end_date] if s.date_mode == "custom" else []
        )
        if len(display_span) == 2 and all(len(day) == 10 for day in display_span) and display_span[0][:4] == display_span[1][:4]:
            visible_period = " — ".join(day[5:] for day in display_span)
        else:
            visible_period = period.split(" · ")[0]
        ws.period.set_caption(issue + "  ·  " + visible_period, issue)
        ws.period.setToolTip(tr("production.edition_settings") + "\n" + issue + " · " + period)
        ws.period.setAccessibleName(tr("production.edition_settings"))
        ws.period.setAccessibleDescription(issue + " · " + period)
        descriptions = (
            tr("production.materials_selection", news=len(ws.news.included), launches=self.launch_count()),
            tr("production.script_description"),
            tr("production.media_description"),
            tr("production.export_description"),
        )
        for index, description in enumerate(descriptions):
            item = ws.navigation.item(index)
            item.setData(Qt.ItemDataRole.AccessibleDescriptionRole, description)
            item.setToolTip(description)
        ws._workflow_navigation()
        if ws.navigation.currentRow() == 3:
            self.update_export_checks()
        if check_saved and self._saved_hash:
            self._update_save_tooltip(roundup.digest(self.content_state()))

    def _update_save_tooltip(self, content_hash: str) -> None:
        self.ws.save_button.setToolTip(tr("production.saved" if content_hash == self._saved_hash else "production.unsaved"))

    def notify_changed(self, *_) -> None:
        if not self._restoring:
            self.update_header(check_saved=False)

    def launch_count(self) -> int:
        return sum(row["included"] for row in self.ws.roundup.draft["selection"])

    def voice_configured(self) -> bool:
        from services.voice_profiles import configured

        r = self.ws.roundup
        return configured(dict(python=r.python.text().strip(), model=r.model.text().strip(), speaker=r.speaker_id()))

    def update_export_checks(self) -> None:
        ep = self.ws.export_page
        news_cnt = len(self.ws.news.selected_articles())
        launches_cnt = self.launch_count()
        key = "production.export_selection" if news_cnt or launches_cnt else "production.export_empty_selection"
        ep.export_contents.setText(tr(key, news=news_cnt, launches=launches_cnt))
        ep.empty_scope_card.setVisible(news_cnt == 0 and launches_cnt == 0)
        ep.export_voice_row.setVisible(True)
        ep.export_voice_state.setText(tr("production.voice_ready" if self.voice_configured() else "production.voice_missing"))

    # ── Names & Terms ────────────────────────────────────────────────────────

    def refresh_names(self, update_manual: bool = False) -> None:
        r = self.ws.roundup
        if r.worker:
            raise ValueError(tr("production.conflict"))
        r._store_segment()
        roundup.sync_materials(r.draft)
        pending = roundup.sync_names(r.draft, update_manual=update_manual)
        selected = r.segment_list.currentRow()
        r._show_tasks()
        r._show_segments(selected)
        self._frame_key = self._timeline_key = None
        self.ws.materials_page.update_launch_detail()
        self.refresh_visible_voice()
        self.ws.script_page.name_update_button.setVisible(bool(pending))
        self.ws.task_text.setText(
            "名称已刷新；已有配音或人工编辑稿保留，请点击“更新稿件名称”采用新名称。"
            if pending
            else "名称已刷新；朗读有变化的旧音频需重新生成。"
        )

    def update_script_names(self) -> None:
        if (
            QMessageBox.question(self.ws, "更新稿件名称", "仅替换稿件中的名称，保留其他人工文字。旧音频可能需重新生成。继续？")
            == QMessageBox.StandardButton.Yes
        ):
            self.checkpoint()
            self.refresh_names(update_manual=True)

    @staticmethod
    def _load_local_terms(draft):
        roundup.sync_materials(draft)
        roundup.sync_names(draft)
        return draft

    def _poll_terms(self) -> None:
        paths = [resource_path("translator", name) for name in ("dictionary.json", "launch_research.json", "translation_cache.json")]
        paths.append(resource_path("config", "aerospace_terms.json"))
        signature = tuple((str(p), p.stat().st_mtime_ns if p.exists() else None) for p in paths)
        r = self.ws.roundup

        def basis(draft):
            return roundup.digest([draft["snapshot"], draft["segments"], draft["name_bindings"] if "name_bindings" in draft else None])

        if self._terms_refresh:
            future, original, previous, revision, started = self._terms_refresh
            if not future.done() or r.worker:
                return
            self._terms_refresh = None
            if r.draft is original and revision == self._edition_revision and basis(original) == previous:
                self._terms_signature = started
                try:
                    result = future.result()
                except (OSError, ValueError, TypeError, KeyError) as error:
                    self.ws.task_text.setText("刷新本地发射资料失败：" + str(error))
                else:
                    if basis(result) != previous:
                        for key in ("snapshot", "segments", "name_bindings", "name_updates_pending"):
                            if key in result:
                                original[key] = result[key]
                        selected = r.segment_list.currentRow()
                        r._show_tasks()
                        r._show_segments(selected)
                        self.ws.materials_page.update_launch_detail()
                        if self.mode == "roundup":
                            self._frame_key = self._timeline_key = None
                            self.refresh_visible_voice()
        if signature != getattr(self, "_terms_signature", None) and not r.worker:
            draft = r.draft
            local = deepcopy({key: draft[key] for key in ("snapshot", "segments", "name_bindings", "name_updates_pending") if key in draft})
            self._terms_refresh = (_BACKGROUND.submit(self._load_local_terms, local), draft, basis(draft), self._edition_revision, signature)

    def open_terms(self) -> None:
        if self.ws.roundup.worker:
            raise ValueError(tr("production.conflict"))
        from ui.term_editor_dialog import TermEditorDialog

        editor = TermEditorDialog(self.settings, self.ws)
        if editor.exec() == QDialog.DialogCode.Accepted:
            self.refresh_names()

    # ── Voice, Music & Synchronized Preview ──────────────────────────────────

    def voice_sample(self) -> None:
        from ai.speech import SpeechRequest, generate_speech
        from services.voice_profiles import REFERENCE_TEXT

        if not self.voice_configured():
            self.ws.show_voice_settings()
            return
        r = self.ws.roundup
        configured = r.voice_settings()["tts"]

        def generate(options, token):
            r.tts_provider.configure(options)
            request = SpeechRequest(
                REFERENCE_TEXT,
                model=options["model"] or "local-reference",
                voice=options["speaker"],
                style=options.get("style", ""),
            )
            return generate_speech(
                request,
                resource_path("cache", "voice_samples", uuid4().hex),
                provider=r.tts_provider,
                cancel_check=token.check,
            ).path

        r._start_job("voice_sample", generate, configured)

    def on_voice_sample_ready(self, path: str) -> None:
        if self.ws.navigation.currentRow() == 2 and self.ws.media.currentIndex() == 0:
            self.ws.roundup._play(path)

    def update_music(self, changes: dict) -> None:
        previous = music_settings(self.episode)
        track_change = changes.get("music", self.episode.get("music", [])) != self.episode.get("music", [])
        updated = {**self.episode, **changes}
        validate_episode(updated)
        options = music_settings(updated)
        reprepare = track_change or any(previous[key] != options[key] for key in ("enabled", "loop", "fade_in", "fade_out"))
        playing = self.preview_timer.isActive() and self._audio_playback
        self.episode.update(changes)
        if track_change:
            self.ws.media_page.music_panel.stop()
            self.ws.media_page.music_panel.set_edition(self.episode)
        self._update_preview_levels()
        if reprepare and playing:
            self.stop_preview()
            self._prepare_audio_preview()
        if reprepare:
            self.notify_changed()

    def listen_mix(self) -> None:
        if self.ws.roundup.worker is not None:
            raise ValueError("请先等待当前任务完成或取消")
        self.stop_preview()
        self._audition_end = None
        self.preview_roundup()
        from services.roundup_sync import row_at

        slider = self.ws.media_page.preview_slider
        if slider.value() >= slider.maximum():
            slider.setValue(0)
        clock = row_at(self._preview_timeline, slider.value() / 1000)
        if not clock["audio"]:
            raise ValueError("请先生成当前段落的配音")
        self._prepare_audio_preview()

    def edit_voice_text(self) -> None:
        ws = self.ws
        r = ws.roundup
        if self.mode == "news":
            if getattr(self, "_voice_loading", False) or self.worker or r.worker:
                return
            if ws.news.is_selected(ws.news.current_article()):
                self.stop_preview()
                ws.news.oral.setPlainText(ws.media_page.voice_text.toPlainText())
            return
        if getattr(self, "_voice_loading", False) or r.worker or r.segment_list.currentRow() < 0:
            return
        self.stop_preview()
        r.narration_edit.setPlainText(ws.media_page.voice_text.toPlainText())

    def on_voice_selected(self, index: int) -> None:
        ws = self.ws
        if self.mode == "news":
            if index >= 0:
                ws.news.select_article(ws.media_page.voice_segments.itemData(index))
            return
        self.stop_preview()
        identifier = ws.media_page.voice_segments.itemData(index)
        row = next((n for n, s in enumerate(ws.roundup.draft["segments"]) if s["id"] == identifier), -1)
        if row >= 0 and row != ws.roundup.segment_list.currentRow():
            ws.roundup.segment_list.setCurrentRow(row)

    def media_draft(self):
        ws = self.ws
        if self.mode == "news":
            article = ws.news.current_article()
            if article is not None and not ws.news.is_selected(article):
                raise ValueError("本条未纳入当前期次，请检查稿件勾选与本期统计日期")
            draft = ws.news.voice_draft(article)
            if draft is None:
                raise ValueError("请先在稿件页选择一条新闻")
            return draft
        from services.production_export import selected_roundup

        return selected_roundup(ws.roundup.draft)

    def _media_basis(self):
        if self.mode == "news":
            return self._news_media_basis(self.ws.news.voice_draft(assets=False), self._news_titles())
        from services.production_export import selected_roundup

        return roundup.digest([selected_roundup(self.ws.roundup.draft), self.ws.roundup._voice_dirty])

    def _news_media_basis(self, draft, titles):
        try:
            asset_stamp = resource_path("news-images", "manifest.json").stat().st_mtime_ns
        except OSError:
            asset_stamp = None
        segment = draft["segments"][0] if draft else {}
        screen = {k: v for k, v in draft["screen_item"].items() if k not in ("image", "image_error", "slideshow", "video")} if draft else {}
        return roundup.digest(
            [
                segment,
                screen,
                titles,
                "complete",
                self.launch_count(),
                asset_stamp,
                self._edition_revision,
                [draft.get(key) for key in ("tts", "pronunciations", "aligner", "caption_overlay")] if draft else None,
            ]
        )

    def synthesize_media(self):
        return self.news_audio() if self.mode == "news" else self.ws.roundup._audio_all()

    def _news_titles(self) -> list[str]:
        return [self.ws.news._title(article) for article in self.ws.news.selected_articles()]

    def sync_news_voice(self) -> None:
        if self.mode != "news" or self._restoring:
            return
        if self.ws.navigation.currentRow() == 2 and self.ws.media.currentIndex() == 0:
            self.voice_refresh()
            return
        selected = self.ws.news.is_selected(self.ws.news.current_article())
        self._set_voice_text(self.ws.news.oral.toPlainText() if selected else "")

    def _set_voice_text(self, text: str) -> None:
        self._voice_loading = True
        if self.ws.media_page.voice_text.toPlainText() != text:
            self.ws.media_page.voice_text.setPlainText(text)
        self._voice_loading = False

    def sync_edited_news_oral(self, text: str) -> None:
        if self.mode != "news" or not self.ws.news.is_selected(self.ws.news.current_article()):
            return
        self._set_voice_text(text)
        if self._audio_playback or self.preview_timer.isActive():
            self.release_preview()
        draft = self.ws.news.voices.get(news_id(self.ws.news.current_article().news.key))
        if draft and draft["segments"][0].get("audio"):
            self.ws.media_page.play_state.setText("旧配音已过期，请重新生成")

    def on_roundup_voice_selection_changed(self, _row: int) -> None:
        if self.mode != "roundup":
            return
        if not getattr(self, "_preview_syncing", False):
            self._preview_select_pending = True
        self.refresh_visible_voice()

    def refresh_visible_voice(self) -> None:
        if not self._restoring and self.ws.navigation.currentRow() == 2 and self.ws.media.currentIndex() == 0:
            self.voice_refresh()

    def voice_refresh(self) -> None:
        mp = self.ws.media_page
        if self.mode == "news":
            self._news_voice_refresh()
            return
        self._news_voice_choices = None
        from services.production_export import roundup_scope

        r = self.ws.roundup
        index = r.segment_list.currentRow()
        view, scope_issue = roundup_scope(r.draft)
        segments = view["segments"]
        allowed = {s["id"] for s in segments}
        name_ids = {identifier for segment in segments for identifier in segment["task_ids"]}
        name_ids.update(row["id"] for row in view["selection"] if row["included"])
        task_names = roundup.task_names(r.draft, name_ids)
        mp.voice_segments.blockSignals(True)
        mp.voice_segments.clear()
        for segment in segments:
            names = [name for name in task_names if name["task_id"] in segment["task_ids"]]
            mp.voice_segments.addItem(roundup.segment_title(view, segment, names=names), segment["id"])
        current = r.draft["segments"][index]["id"] if index >= 0 else None
        mp.voice_segments.setCurrentIndex(mp.voice_segments.findData(current))
        mp.voice_segments.blockSignals(False)
        if current not in allowed:
            index = -1
        text = roundup.narration_text(r.draft["segments"][index]) if index >= 0 else ""
        self._set_voice_text(text)
        mp.voice_text.setPlaceholderText(tr("production.script_empty"))
        mp.voice_text.setReadOnly(r.worker is not None)
        mp.voice_status.setText(tr("production.voice_ready" if self.voice_configured() else "production.voice_missing"))
        mp.play_state.setText(scope_issue or (r.audio_state.text() if index >= 0 else "请在稿件页勾选制作内容"))
        mp.play_state.setToolTip(r.reading_preview.toPlainText())
        if not getattr(self, "_preview_syncing", False):
            identifier = r.draft["segments"][index]["id"] if index >= 0 else None
            if identifier != getattr(self, "_roundup_focus_id", None):
                self._roundup_focus_id = identifier
                self._preview_select_pending = True
            self.stop_preview()
        names_by_id = {name["task_id"]: name["display_name"] for name in task_names}
        task_values = [(names_by_id[s["id"]], s["id"]) for s in view["selection"] if s["included"]]
        if getattr(self, "_preview_task_values", None) != task_values:
            mp.preview_tasks.clear()
            mp.preview_tasks.addItem("跳转到任务…", None)
            for title, identifier in task_values:
                mp.preview_tasks.addItem(title, identifier)
            self._preview_task_values = task_values
        mp.preview_play.setEnabled(bool(segments) and not scope_issue)
        if not segments or scope_issue:
            mp.preview_slider.setEnabled(False)
        if getattr(self, "_preview_syncing", False):
            return
        if mp.frame.image is not None and index >= 0 and not scope_issue:
            if self._frame_key != self._preview_key():
                self.preview_roundup()
        else:
            mp.frame.set_image(None)
            mp.frame.setText(scope_issue or tr("production.preview_hint"))

    def _news_voice_refresh(self) -> None:
        ws = self.ws
        mp = ws.media_page
        articles = ws.news.selected_articles()
        selected = ws.news.is_selected(ws.news.current_article())
        if articles and not selected and not self._restoring and ws.navigation.currentRow() == 2 and ws.media.currentIndex() == 0:
            selected = ws.news.select_article(news_id(articles[0].news.key))
        draft = ws.news.voice_draft(assets=False) if selected else None
        choices = [(ws.news._title(article), news_id(article.news.key)) for article in articles]
        mp.voice_scope.setText(tr("production.checked_news_for_voice", count=len(articles)))
        mp.voice_segments.blockSignals(True)
        if getattr(self, "_news_voice_choices", None) != choices:
            mp.voice_segments.clear()
            for title, identifier in choices:
                mp.voice_segments.addItem(title, identifier)
            self._news_voice_choices = choices
        mp.voice_segments.setCurrentIndex(mp.voice_segments.findData(draft["news_id"]) if draft else -1)
        mp.voice_segments.blockSignals(False)
        self._set_voice_text(draft["segments"][0]["spoken"] if draft else "")
        mp.voice_text.setPlaceholderText("先在稿件页生成或填写新闻口播稿，摘要不会自动配音")
        mp.play_state.setText(ws.news.voice_hint.text() if draft else "请选择新闻")
        mp.play_state.setToolTip(ws.news.final_input.toPlainText())
        mp.voice_status.setText(tr("production.voice_ready" if self.voice_configured() else "production.voice_missing"))

        from services import news_images

        try:
            row = news_images.load()["news"].get(draft["news_id"], {}) if draft else {}
            mp.voice_image_use.setEnabled(draft is not None)
            mp.voice_image_use.blockSignals(True)
            mp.voice_image_use.setChecked(row.get("use_image", True))
            mp.voice_image_use.blockSignals(False)
        except (OSError, ValueError, KeyError, TypeError):
            mp.voice_image_use.setEnabled(False)
        mp.voice_image_menu.setEnabled(draft is not None and self.image_worker is None)
        titles = [title for title, _ in choices]
        key = self._news_media_basis(draft, titles)
        if not getattr(self, "_preview_syncing", False):
            identifier = draft["news_id"] if draft else None
            if identifier != getattr(self, "_preview_news_id", None):
                self._preview_news_id = identifier
                self._preview_select_pending = True
            if not draft or key != self._frame_key:
                if not self._poster_request or self._poster_request[0] != key:
                    self.release_preview()
        if draft and mp.frame.isVisible() and key != self._frame_key:
            if not self._poster_request:
                index = draft["screen_item"]["ordinal"] - 1
                previous = ws.news.voice_draft(articles[index - 1], assets=False) if index else None
                position = 0 if self._preview_select_pending else mp.preview_slider.value() / 1000
                self._poster_request = (key, deepcopy(draft), deepcopy(previous), titles, self.launch_count(), "complete", position)
                mp.frame.set_image(None)
                mp.frame.setText("正在准备本条新闻画面…")
                mp.preview_clock.setText("正在加载画面素材")
                mp.preview_slider.setEnabled(False)
                if not self._poster_timer.isActive():
                    self._poster_timer.start()
        elif not draft:
            mp.frame.set_image(None)
            mp.frame.setText(tr("production.choose_news_for_voice"))
            mp.preview_slider.setEnabled(False)
        mp.preview_play.setEnabled(draft is not None and not self._poster_request)

    @staticmethod
    def _render_news_poster(request):
        from tools import news_visuals

        _, draft, previous, titles, launch_count, _workflow, position = request
        populate_voice_assets(draft)
        if previous:
            populate_voice_assets(previous)
        timeline, frames = WorkspaceController._build_news_frames(draft, news_visuals, previous, titles, launch_count)
        position = min(position, round(timeline["duration_seconds"] * 1000) / 1000)
        try:
            poster = news_visuals.frame_at(frames, position)
            if position > 0 and "previous_picture" in frames:
                poster = news_visuals.slide_from(frames, frames["previous_picture"], poster, position)
        finally:
            news_visuals.close_frames(frames)
        return timeline, frames, poster, position

    def _poll_poster(self) -> None:
        mp = self.ws.media_page
        if self._poster_future is not None:
            key, future = self._poster_future
            if not future.done():
                return
            self._poster_future = None
            if self._poster_request and self._poster_request[0] == key:
                _, draft, *_ = self._poster_request
                self._poster_request = None
                try:
                    timeline, frames, poster, position = future.result()
                except (ValueError, OSError, RuntimeError, KeyError, TypeError) as error:
                    mp.frame.setText(str(error))
                    mp.preview_clock.clear()
                else:
                    self._adopt_news_frames(draft, key, timeline, frames)
                    self._show_preview_image(poster)
                    self._preview_select_pending = False
                    mp.preview_slider.setEnabled(True)
                    self._update_news_clock(position)
                    row = timeline["segments"][0]
                    if draft["segments"][0].get("audio"):
                        mp.play_state.setText("配音有效 · " + row["message"] if row["audio"] else "旧配音已过期，请重新生成")
                mp.preview_play.setEnabled(True)
        if self._poster_request:
            self._poster_future = (self._poster_request[0], _BACKGROUND.submit(self._render_news_poster, self._poster_request))
        else:
            self._poster_timer.stop()

    def _preview_news(self, *, reuse: bool = False) -> None:
        from tools import news_visuals

        mp = self.ws.media_page
        if not reuse or getattr(self, "_news_frames", None) is None:
            draft = self.ws.news.voice_draft(assets=False)
            key = self._news_media_basis(draft, self._news_titles())
            if not draft or not self.ws.news.is_selected(self.ws.news.current_article()):
                raise ValueError("请在稿件页勾选本条新闻")
            if self._frame_key != key:
                if self._poster_request:
                    self._poster_request = None
                populate_voice_assets(draft)
                self._prepare_news_frames(draft, key, news_visuals)
        if self._preview_select_pending:
            mp.preview_slider.blockSignals(True)
            mp.preview_slider.setValue(0)
            mp.preview_slider.blockSignals(False)
            self._preview_select_pending = False
        now = mp.preview_slider.value() / 1000
        image = news_visuals.frame_at(self._news_frames, now)
        if "previous_picture" in self._news_frames and (now > 0 or self.preview_timer.isActive()):
            image = news_visuals.slide_from(self._news_frames, self._news_frames["previous_picture"], image, now)
        self._show_preview_image(image)
        mp.preview_slider.setEnabled(True)
        self._update_news_clock(now)

    def request_visible_preview(self) -> None:
        if self.mode == "news":
            self._news_voice_refresh()
        else:
            self.preview_roundup()

    def _update_news_clock(self, now: float) -> None:
        mp = self.ws.media_page
        row = self._preview_timeline["segments"][0]
        cue = next((u["screen"] for u in row["units"] if u["global_start_seconds"] <= now < u["global_end_seconds"]), "")
        mode = "播放器时间" if self._audio_playback else "无声预览时间"
        message = row["message"] if self._news_has_spoken else "尚未生成口播稿；可先预览画面，再到稿件页生成或填写口播"
        mp.preview_clock.setWordWrap(True)
        mp.preview_clock.setText(
            mode + f" · {now:.1f} / {self._preview_timeline['duration_seconds']:.1f} 秒 · " + message + ("\n字幕：" + cue if cue else "")
        )

    def _prepare_news_frames(self, draft, key, renderer) -> None:
        self._close_news_frames()
        index = draft["screen_item"]["ordinal"] - 1
        before = self.ws.news.voice_draft(self.ws.news.selected_articles()[index - 1]) if index else None
        timeline, frames = self._build_news_frames(draft, renderer, before, self._news_titles(), self.launch_count())
        self._adopt_news_frames(draft, key, timeline, frames)

    @staticmethod
    def _build_news_frames(draft, renderer, before, titles, launch_count):
        from services.roundup_sync import build_timeline

        timeline = build_timeline(draft)
        index = draft["screen_item"]["ordinal"] - 1
        frames = renderer.prepare_frames(draft, titles, index, timeline=timeline, launch_count=launch_count, entering=index == 0, preview=True)
        if before:
            clock = build_timeline(before)
            previous = renderer.prepare_frames(before, titles, index - 1, timeline=clock, launch_count=launch_count, entering=index == 1, preview=True)
            try:
                frames["previous_picture"] = renderer.frame_at(previous, clock["duration_seconds"] - 1 / 60)
            finally:
                renderer.close_frames(previous)
        return timeline, frames

    def _adopt_news_frames(self, draft, key, timeline, frames) -> None:
        mp = self.ws.media_page
        self._preview_timeline = timeline
        self._news_frames = frames
        self._news_has_spoken = bool(draft["segments"][0]["spoken"].strip())
        self._timeline_key = key
        self._frame_key = key
        mp.preview_slider.blockSignals(True)
        mp.preview_slider.setRange(0, round(self._preview_timeline["duration_seconds"] * 1000))
        mp.preview_slider.blockSignals(False)
        if self._preview_select_pending:
            mp.preview_slider.blockSignals(True)
            mp.preview_slider.setValue(0)
            mp.preview_slider.blockSignals(False)

    def _show_preview_image(self, image) -> None:
        mp = self.ws.media_page
        if mp.frame.image is not None and image is getattr(self, "_preview_image", None):
            return
        qimage = QImage(image.tobytes(), image.width, image.height, image.width * 4, QImage.Format.Format_RGBA8888).copy()
        mp.frame.set_image(QPixmap.fromImage(qimage))
        self._preview_image = image

    def preview_roundup(self, *, reuse: bool = False) -> None:
        if self.mode == "news":
            self._preview_news(reuse=reuse)
            return
        ws = self.ws
        r = ws.roundup
        mp = ws.media_page
        from services.roundup_audio import segment_timing
        from services.roundup_sync import build_timeline, row_at
        from tools.roundup_visuals import frame_at, prepare_frames, shot_plan

        if not reuse or not self._timeline_key:
            view = self.media_draft()
            if not view["segments"]:
                raise ValueError("当前没有勾选的发射内容")
            basis = roundup.digest([view, r._voice_dirty])
            if self._timeline_key != basis:
                if r._voice_dirty:
                    for s in view["segments"]:
                        s["audio"] = None
                self._preview_view = view
                self._preview_timeline = build_timeline(view)
                self._timeline_key = basis
                self._preview_shots = None
                mp.preview_slider.blockSignals(True)
                mp.preview_slider.setRange(0, round(self._preview_timeline["duration_seconds"] * 1000))
                mp.preview_slider.blockSignals(False)
        if self._preview_select_pending:
            current = r.segment_list.currentRow()
            identifier = r.draft["segments"][current]["id"] if current >= 0 else None
            rows = self._preview_timeline["segments"]
            clock = next((row for row in rows if row["segment_id"] == identifier), rows[0])
            mp.preview_slider.blockSignals(True)
            mp.preview_slider.setValue(ceil(clock["start_seconds"] * 1000))
            mp.preview_slider.blockSignals(False)
            self._preview_select_pending = False
        global_time = mp.preview_slider.value() / 1000
        clock = row_at(self._preview_timeline, global_time)
        original_index = next(n for n, s in enumerate(r.draft["segments"]) if s["id"] == clock["segment_id"])
        if original_index != r.segment_list.currentRow():
            self._preview_syncing = True
            try:
                r.segment_list.setCurrentRow(original_index)
            finally:
                self._preview_syncing = False
        self._roundup_focus_id = clock["segment_id"]
        key = self._frame_key
        if not (reuse and key and getattr(self, "_preview_frames_segment", None) == clock["segment_id"]):
            key = self._preview_key()
        if self._frame_key != key:
            index = next(n for n, s in enumerate(self._preview_view["segments"]) if s["id"] == clock["segment_id"])
            segment = self._preview_view["segments"][index]
            self._preview_timing = segment_timing(self._preview_view, segment)
            if not reuse or getattr(self, "_preview_shots", None) is None:
                self._preview_shots = shot_plan(self._preview_view, self._preview_timeline)
            self._preview_frames = prepare_frames(
                self._preview_view, segment, timeline=self._preview_timeline, shot_table=self._preview_shots, entering=index == 0, preview=True
            )
            self._preview_frames_segment = clock["segment_id"]
        elapsed = max(0, global_time - clock["start_seconds"])
        duration = self._preview_timeline["duration_seconds"]
        image = frame_at(self._preview_frames, elapsed)
        self._roundup_list_scene = self._preview_frames["list_scene"]
        if elapsed == 0 and self._preview_frames["entering"] and not self.preview_timer.isActive():
            image = self._roundup_list_scene["image"]
        self._show_preview_image(image)
        mp.preview_slider.setEnabled(True)
        mode = "播放器时间" if self._audio_playback else "无声预览时间"
        mp.preview_clock.setText(mode + f" · {global_time:.1f} / {duration:.1f} 秒 · " + clock["message"])
        self._frame_key = key

    def stop_preview(self) -> None:
        was_playing = self.preview_timer.isActive()
        self.preview_timer.stop()
        self.ws.media_page.preview_play.setText("播放画面")
        self._audio_wants_play = False
        self._preview_request_active = False
        if hasattr(self, "preview_player"):
            self.preview_player.pause()
            if was_playing:
                self._audio_position_changed(self.preview_player.position())
        if hasattr(self, "preview_bed_player"):
            self.preview_bed_player.pause()
        self.ws.media_page.music_panel.stop()
        self.ws.roundup._stop_playback()

    def _audio_position_changed(self, _position: int) -> None:
        mp = self.ws.media_page
        if (
            self._audio_playback
            and self._audio_ready
            and not getattr(self, "_audio_finished", False)
            and not self.preview_timer.isActive()
            and not mp.preview_slider.isSliderDown()
            and mp.frame.isVisible()
            and self._timeline_key == self._media_basis()
        ):
            self._advance_preview()

    def release_preview(self) -> None:
        self._poster_request = None
        self.stop_preview()
        self._audio_playback = False
        self._audio_ready = False
        self._audio_pending_position = None
        self._close_news_frames()
        if hasattr(self, "preview_player"):
            self.preview_player.stop()
            self.preview_player.setSource(QUrl())
        if hasattr(self, "preview_bed_player"):
            self.preview_bed_player.stop()
            self.preview_bed_player.setSource(QUrl())

    def _close_news_frames(self) -> None:
        if getattr(self, "_news_frames", None) is not None:
            from tools.news_visuals import close_frames

            close_frames(self._news_frames)
            self._news_frames = None
            self._frame_key = None

    def toggle_preview(self) -> None:
        mp = self.ws.media_page
        if self.preview_timer.isActive():
            self.stop_preview()
            return
        if self.mode != "news":
            self.ws.roundup._sync()
        self._audition_end = None
        self.preview_roundup()
        if mp.preview_slider.value() >= mp.preview_slider.maximum():
            mp.preview_slider.setValue(0)
        from services.roundup_sync import row_at

        clock = row_at(self._preview_timeline, mp.preview_slider.value() / 1000)
        if clock["audio"]:
            self._prepare_audio_preview()
            return
        self._audio_playback = False
        self._preview_started = time.monotonic() - mp.preview_slider.value() / 1000
        self.preview_timer.start()
        mp.preview_play.setText("暂停画面")

    def _advance_preview(self) -> None:
        mp = self.ws.media_page
        if not mp.frame.isVisible():
            self.stop_preview()
            return
        if self._audio_playback:
            if not self._audio_ready:
                return
            self._sync_preview_bed()
            elapsed = self.preview_player.position() / 1000 + self._audio_offset
            if getattr(self, "_audition_end", None) is not None and elapsed >= self._audition_end:
                self.stop_preview()
                self._audition_end = None
        else:
            elapsed = time.monotonic() - self._preview_started
        mp.preview_slider.blockSignals(True)
        mp.preview_slider.setValue(round(elapsed * 1000))
        mp.preview_slider.blockSignals(False)
        self.preview_roundup(reuse=True)
        if elapsed >= self._preview_timeline["duration_seconds"]:
            self._audio_finished = True
            self.stop_preview()

    def begin_preview_seek(self) -> None:
        self._seek_was_playing = self.preview_timer.isActive()
        self.stop_preview()

    def end_preview_seek(self) -> None:
        if getattr(self, "_seek_was_playing", False):
            self.toggle_preview()

    def seek_preview(self) -> None:
        self._preview_select_pending = False
        if self._audio_playback:
            target = self.ws.media_page.preview_slider.value() / 1000
            if self._audio_offset <= target <= self._audio_end:
                self._audio_finished = False
                self.preview_player.setPosition(round((target - self._audio_offset) * 1000))
                self._sync_preview_bed(round(target * 1000))
            else:
                self.stop_preview()
                self._audio_playback = False
        self.preview_roundup()

    def _prepare_audio_preview(self) -> None:
        r = self.ws.roundup
        if self.mode != "news":
            r._sync()
        target = self.ws.media_page.preview_slider.value() / 1000
        self._audio_target = target
        self.ws.media_page.music_panel.stop()
        edition = deepcopy(self.episode)

        def prepare(data, token):
            from services.episode_music import preview_bed
            from services.roundup_sync import build_timeline, canonical_audio, row_at, timeline_audio

            timeline = build_timeline(data)
            clock = row_at(timeline, target)
            if timeline["all_audio_current"]:
                path = timeline_audio(data, timeline, token)
                offset = 0.0
                end = timeline["duration_seconds"]
            else:
                if not clock["audio"]:
                    raise ValueError("本段尚无当前配音，可使用无音频预览")
                path = canonical_audio(clock["audio"], token)
                offset = clock["start_seconds"]
                end = clock["speech_end_seconds"]
            bed = preview_bed(edition, timeline, token)
            return dict(path=str(path), bed=str(bed) if bed else "", offset=offset, end=end, basis=roundup.digest(data))

        r._start_job("preview_audio", prepare, deepcopy(self.media_draft()))
        self._preview_request_active = True

    def on_audio_preview_ready(self, result: dict) -> None:
        from PySide6.QtMultimedia import QAudioOutput, QMediaPlayer

        if not self._preview_request_active:
            return
        if result["basis"] != roundup.digest(self.media_draft()):
            self.ws.task_text.setText("准备播放期间稿件已变化，请重新播放")
            return
        if not hasattr(self, "preview_player"):
            self.preview_player = QMediaPlayer(self)
            self.preview_audio_output = QAudioOutput(self)
            self.preview_player.setAudioOutput(self.preview_audio_output)
            self.preview_player.mediaStatusChanged.connect(self._audio_media_status)
            self.preview_player.positionChanged.connect(self._audio_position_changed)
            self.preview_player.errorOccurred.connect(lambda *_: self._audio_preview_error())
        self._audio_offset = result["offset"]
        self._audio_end = result["end"]
        self._audio_playback = True
        self._audio_ready = False
        self._audio_finished = False
        self._audio_wants_play = True
        self._audio_pending_position = round(max(0, self._audio_target - result["offset"]) * 1000)
        url = QUrl.fromLocalFile(result["path"])
        self._voice_loaded = self.preview_player.source() == url
        self._bed_loaded = not result.get("bed")
        self._load_preview_bed(result.get("bed"))
        self._update_preview_levels()
        if not self._voice_loaded:
            self.preview_player.setSource(url)
        self._start_prepared_audio()
        self.preview_timer.start()
        self.ws.media_page.preview_play.setText("暂停播放")

    def _load_preview_bed(self, path: str | None) -> None:
        from PySide6.QtMultimedia import QAudioOutput, QMediaPlayer

        if not path:
            if hasattr(self, "preview_bed_player"):
                self.preview_bed_player.setSource(QUrl())
            return
        if not hasattr(self, "preview_bed_player"):
            self.preview_bed_player = QMediaPlayer(self)
            self.preview_bed_output = QAudioOutput(self)
            self.preview_bed_player.setAudioOutput(self.preview_bed_output)
            self.preview_bed_player.mediaStatusChanged.connect(self._bed_media_status)
            self.preview_bed_player.errorOccurred.connect(lambda *_: self._audio_preview_error(self.preview_bed_player))
        bed = self.preview_bed_player
        url = QUrl.fromLocalFile(path)
        if bed.source() == url:
            self._bed_loaded = True
        else:
            bed.setSource(url)

    def _update_preview_levels(self) -> None:
        options = music_settings(self.episode)
        if hasattr(self, "preview_audio_output"):
            self.preview_audio_output.setVolume(options["voice_volume"] / 100)
        if hasattr(self, "preview_bed_output"):
            self.preview_bed_output.setVolume(options["music_volume"] / 100)

    def _bed_media_status(self, status) -> None:
        from PySide6.QtMultimedia import QMediaPlayer

        if status in (QMediaPlayer.MediaStatus.LoadedMedia, QMediaPlayer.MediaStatus.BufferedMedia):
            self._bed_loaded = True
            self._start_prepared_audio()

    def _start_prepared_audio(self) -> None:
        if self._audio_pending_position is None or not (getattr(self, "_voice_loaded", False) and getattr(self, "_bed_loaded", True)):
            return
        position = self._audio_pending_position
        self._audio_pending_position = None
        self.preview_player.setPosition(position)
        self._audio_ready = True
        if self._audio_wants_play:
            self.preview_player.play()
        self._sync_preview_bed(position + round(self._audio_offset * 1000))

    def _sync_preview_bed(self, position: int | None = None) -> None:
        from PySide6.QtMultimedia import QMediaPlayer

        bed = getattr(self, "preview_bed_player", None)
        if not bed or bed.source().isEmpty():
            return
        chosen = position if position is not None else self.preview_player.position() + round(self._audio_offset * 1000)
        if position is not None or abs(bed.position() - chosen) > 140:
            bed.setPosition(chosen)
        if self.preview_player.playbackState() == QMediaPlayer.PlaybackState.PlayingState:
            if bed.playbackState() != QMediaPlayer.PlaybackState.PlayingState:
                bed.play()
        elif bed.playbackState() == QMediaPlayer.PlaybackState.PlayingState:
            bed.pause()

    def _audio_media_status(self, status) -> None:
        from PySide6.QtMultimedia import QMediaPlayer

        if status in (QMediaPlayer.MediaStatus.LoadedMedia, QMediaPlayer.MediaStatus.BufferedMedia) and self._audio_pending_position is not None:
            self._voice_loaded = True
            self._start_prepared_audio()
        elif status == QMediaPlayer.MediaStatus.EndOfMedia:
            self._audio_finished = True
            slider = self.ws.media_page.preview_slider
            slider.blockSignals(True)
            slider.setValue(round(self._audio_end * 1000))
            slider.blockSignals(False)
            self.preview_roundup()
            self.stop_preview()

    def _audio_preview_error(self, player=None) -> None:
        self.stop_preview()
        self._audio_playback = False
        self.ws.task_text.setText("音频播放失败：" + (player or self.preview_player).errorString())

    def listen_roundup(self) -> None:
        if self.mode == "news":
            self.news_audio(play=True)
            return
        self.ws.roundup._sync()
        index = self.ws.roundup.segment_list.currentRow()
        if index < 0:
            raise ValueError("请选择段落")
        from services.roundup_audio import current_audio

        segment = self.ws.roundup.draft["segments"][index]
        if not current_audio(self.ws.roundup.draft, segment):
            self.ws.roundup._audio_job(segment["id"])
            return
        self._preview_select_pending = True
        self.preview_roundup()
        self.toggle_preview()
        from services.roundup_sync import row_at

        self._audition_end = row_at(self._preview_timeline, self.ws.media_page.preview_slider.value() / 1000)["speech_end_seconds"]

    def jump_task(self, identifier) -> None:
        if not identifier:
            return
        self.preview_roundup()
        rows = self._preview_timeline["segments"]
        units = [u for row in rows for u in row["units"] if identifier in u["task_ids"]]
        precise = next((u for u in units if u["display"] == "task"), next(iter(units), None))
        if precise:
            target = precise["global_start_seconds"]
        else:
            row = next((row for row, s in zip(rows, self.ws.roundup.draft["segments"]) if identifier in s["task_ids"]), None)
            if not row:
                raise ValueError("该任务没有讲解关联，请在稿件页检查")
            target = row["start_seconds"]
            self.ws.task_text.setText("尚无有效句子对齐，已定位到关联段落")
        self.stop_preview()
        self._preview_select_pending = False
        self.ws.media_page.preview_slider.setValue(ceil(target * 1000))
        self.preview_roundup()

    def browse_launch_preview(self, point) -> None:
        scene = getattr(self, "_roundup_list_scene", None)
        if self.mode != "roundup" or scene is None:
            return
        from tools import roundup_visuals, video_cards

        x, y = point.x() * video_cards.W, point.y() * video_cards.H
        identifier = next((task for (left, top, right, bottom), task in scene["targets"] if left <= x <= right and top <= y <= bottom), None)
        if identifier is None:
            return
        self.stop_preview()
        draft = self._preview_view
        selection = roundup_visuals.scene_plan(draft, dict(task_ids=[identifier]))[0]
        self._roundup_list_scene = roundup_visuals.render_scene(draft, selection)
        self._show_preview_image(self._roundup_list_scene["image"])

    def audition_sync(self, identifier: str, start: float, end: float) -> None:
        from services.roundup_sync import build_timeline

        timeline = build_timeline(self.media_draft())
        row = next(r for r in timeline["segments"] if r["segment_id"] == identifier)
        self.preview_roundup()
        self.stop_preview()
        self._preview_select_pending = False
        self.ws.media_page.preview_slider.setValue(ceil((row["start_seconds"] + start) * 1000))
        self.preview_roundup()
        self._audition_end = min(row["speech_end_seconds"], row["start_seconds"] + end)
        self._prepare_audio_preview()

    def show_sync(self) -> None:
        r = self.ws.roundup
        if self.mode == "news":
            if self.busy():
                raise ValueError("请先等待或取消当前任务")
            self.media_draft()
            from ui.roundup_sync_dialog import RoundupSyncDialog

            RoundupSyncDialog(self.ws).exec()
            return
        if r.worker:
            raise ValueError("请先等待或取消当前任务")
        r._sync()
        if r.segment_list.currentRow() < 0:
            raise ValueError("请选择段落")
        from ui.roundup_sync_dialog import RoundupSyncDialog

        RoundupSyncDialog(self.ws).exec()

    def on_alignment_settings_changed(self, *_) -> None:
        r = self.ws.roundup
        if r._loading:
            return
        r.draft["aligner"] = dict(
            python=r.align_python.text().strip(),
            model=r.align_model.text().strip(),
            device=r.align_device.text().strip() or "cpu",
            language=r.align_language.currentText(),
            timeout=r.align_timeout.value(),
        )
        self.stop_preview()
        self._frame_key = None

    def show_shot_settings(self) -> None:
        if self.mode == "news":
            draft = self.ws.news.voice_draft()
            if draft is None:
                raise ValueError("请先选择新闻")
            if self.busy():
                raise ValueError(tr("production.conflict"))
            dialog = QDialog(self.ws)
            dialog.setWindowTitle("新闻段落时间")
            form = QFormLayout(dialog)
            fields = {}
            for key, label in (("before_voice", "入场完成后等待（秒）"), ("after_voice", "配音结束后保持（秒）")):
                value = QDoubleSpinBox()
                value.setRange(0, 2)
                value.setSingleStep(0.1)
                value.setValue(draft.get("animation_gaps", {}).get(key, 0.2))
                fields[key] = value
                form.addRow(label, value)
            buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel)
            buttons.button(QDialogButtonBox.StandardButton.Save).setText("保存")
            buttons.button(QDialogButtonBox.StandardButton.Cancel).setText("取消")
            buttons.accepted.connect(dialog.accept)
            buttons.rejected.connect(dialog.reject)
            form.addRow(buttons)
            if dialog.exec() == QDialog.DialogCode.Accepted:
                gaps = draft.setdefault("animation_gaps", {})
                for key, value in fields.items():
                    gaps[key] = value.value()
                self.stop_preview()
                self._frame_key = None
                self.notify_changed()
            return
        if self.ws.roundup.worker:
            raise ValueError(tr("production.conflict"))
        from ui.roundup_shots_dialog import RoundupShotsDialog

        RoundupShotsDialog(self.ws).exec()

    def align_roundup(self, identifier=None) -> None:
        if self.mode == "news":
            self.align_news_voice()
            return
        r = self.ws.roundup
        r._sync()
        if self.ws.settings_page.voice_setup.worker:
            raise ValueError("语音环境正在配置，请等待完成或取消")
        if not r.draft.get("aligner", {}).get("model") or not r.draft.get("aligner", {}).get("python"):
            self.ws.show_voice_settings()
            self.ws.settings_page.voice_setup.status.setText("请先自动配置语音，或检查已有的对齐环境")
            return

        def align(data, token):
            from ai.qwen_aligner import QwenForcedAligner
            from services.roundup_sync import align_draft

            r.tts_provider.unload()
            return align_draft(data, QwenForcedAligner(data.get("aligner", {}), r.tts_state_changed.emit), token, segment_id=identifier)

        r._start_job("align", align, self.media_draft())

    def _preview_key(self) -> str:
        if self.mode == "news":
            return self._media_basis()
        draft = self.ws.roundup.draft
        segment = draft["segments"][self.ws.roundup.segment_list.currentRow()]
        from translator.dictionary import load_dictionary

        entries = load_dictionary()
        return roundup.digest(
            [
                draft["id"],
                segment,
                draft["segments"],
                draft["snapshot"],
                draft["selection"],
                draft["tts"],
                draft["pronunciations"],
                draft.get("aligner"),
                draft["pause_seconds"],
                draft.get("visuals"),
                draft.get("closing_hold_seconds"),
                self.ws.roundup._voice_dirty,
                "complete",
                [roundup.display_names(i, entries) for i in draft["snapshot"]["items"]],
            ]
        )

    # ── Settings, Edition & Dates ────────────────────────────────────────────

    def current_settings(self):
        ep = self.ws.export_page
        settings = self.ws.dashboard.settings_snapshot(
            replace(
                self.settings,
                output_dir=ep.output_edit.text().strip(),
                export_markdown=ep.markdown_check.isChecked(),
                export_word=ep.word_check.isChecked(),
                export_premiere=False,
                export_sqlite=False,
                video_workflow="complete",
                language="zh_CN",
            )
        )
        if span := self.episode.get("review_range"):
            start, end = span
            return replace(
                settings,
                date_mode="custom",
                start_date=start,
                end_date=end,
                launch_range="custom",
                launch_start_date=start,
                launch_end_date=end,
                display_timezone="Asia/Shanghai",
            )
        return settings

    def sync_edition_dates(self) -> None:
        span = self.episode.get("review_range")
        dashboard, r = self.ws.dashboard, self.ws.roundup
        combos = (dashboard.date_mode_combo, dashboard.launch_range_combo)
        fields = (dashboard.start_date_edit, dashboard.end_date_edit, dashboard.launch_start_date_edit, dashboard.launch_end_date_edit)
        dates = (*fields, r.start, r.end, self.ws.intro.date, self.ws.intro.end_date)
        dashboard.date_banner.setVisible(bool(span))
        dashboard.news_frame.setVisible(not span)
        dashboard.launch_frame.setVisible(not span)
        self.ws.materials_page.set_date_span(span)
        if span:
            dashboard.date_banner_label.setText(f"本期统计日期：{span[0]} 至 {span[1]}（北京时间，由顶部「本期设置」统一管理）")
        for control in (*combos, *dates):
            control.setEnabled(not span)
            if span:
                control.setToolTip("在顶部「本期设置」修改统一统计日期")
        r.recent_dates.setEnabled(not span)
        if not span:
            return
        was_restoring = self._restoring
        self._restoring = True
        was_loading = r._loading
        r._loading = True
        r.range_timer.stop()
        try:
            for combo in combos:
                combo.setCurrentIndex(combo.findData("custom"))
            for control, value in zip(dates, span * 4):
                control.setDate(QDate.fromString(value, "yyyy-MM-dd"))
            r.settings = replace(r.settings, display_timezone="Asia/Shanghai")
        finally:
            r._loading = was_loading
            self._restoring = was_restoring

    def edit_episode(self) -> None:
        from services.roundup_audio import speech_text
        from ui.widgets.date_range import date_edit

        if self.busy():
            raise ValueError(tr("production.conflict"))
        ws = self.ws
        dialog = QDialog(ws)
        dialog.setWindowTitle("本期设置")
        dialog.resize(660, 620)
        form = QFormLayout(dialog)
        number = QSpinBox()
        number.setRange(1, 999999)
        number.setValue(self.episode["number"])
        number.setObjectName("EditionNumber")
        name = QLineEdit(episode_name(self.episode))
        name.setObjectName("EpisodeName")
        name.setMaxLength(EPISODE_NAME_LIMIT)
        name.setPlaceholderText(DEFAULT_EPISODE_NAME)
        published = QLineEdit(self.episode["date"])
        published.setPlaceholderText("YYYY-MM-DD")
        launch = ws.roundup.draft
        settings = self.current_settings()
        start, end = self.episode.get("review_range") or (
            [launch["start"], launch["end"]] if launch["selection"] else [settings.start_date, settings.end_date]
        )
        first, last = date_edit(start, -7), date_edit(end, -1)
        first.setObjectName("EditionRangeStart")
        last.setObjectName("EditionRangeEnd")
        dates = QHBoxLayout()
        dates.addWidget(first)
        dates.addWidget(QLabel("至"))
        dates.addWidget(last)
        opening = QPlainTextEdit(self.episode["opening"])
        opening.setMaximumHeight(120)
        final = QLabel()
        final.setWordWrap(True)
        final.setTextFormat(Qt.TextFormat.PlainText)
        error = QLabel()
        error.setWordWrap(True)
        for label, control in (("期号", number), ("播报日期（北京时间）", published), ("开场口播", opening), ("最终朗读", final)):
            form.addRow(label, control)
        form.insertRow(2, "统计日期（北京时间）", dates)
        form.insertRow(0, "周报名称", name)
        music = MusicPlaylist(self.episode, dialog)
        form.addRow("背景音乐", music)
        next_edition = False

        def values():
            return validate_episode(
                dict(
                    name=name.text().strip() or DEFAULT_EPISODE_NAME,
                    number=number.value(),
                    date=published.text().strip(),
                    opening=opening.toPlainText().strip(),
                    review_range=[edit.date().toString("yyyy-MM-dd") for edit in (first, last)],
                    **music.values(),
                )
            )

        def refresh():
            try:
                value = values()
                default = opening_text(
                    value,
                    launch if any(row["included"] for row in launch["selection"]) else None,
                    any(includes_news(value, a) for a in ws.news.selected_articles()),
                )
                opening.setPlaceholderText(default)
                final.setText(speech_text(value["opening"] or default, ws.roundup.voice_settings()["pronunciations"]))
                error.clear()
            except ValueError as issue:
                error.setText(str(issue))

        for signal in (name.textChanged, number.valueChanged, published.textChanged, first.dateChanged, last.dateChanged, opening.textChanged):
            signal.connect(refresh)
        next_button = QPushButton("新建下一期")

        def advance():
            nonlocal next_edition
            next_edition = True
            new = new_episode(min(999999, self.episode["number"] + 1))
            number.setValue(new["number"])
            published.setText(new["date"])
            opening.clear()
            day = QDate.fromString(new["date"], "yyyy-MM-dd")
            first.setDate(day.addDays(-7))
            last.setDate(day.addDays(-1))
            next_button.setEnabled(False)

        next_button.clicked.connect(advance)
        form.addRow(next_button)
        form.addRow(error)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel)
        buttons.rejected.connect(dialog.reject)
        form.addRow(buttons)

        def save_dialog():
            try:
                value = values()
            except ValueError as issue:
                error.setText(str(issue))
                return
            changed = value["review_range"] != [launch["start"], launch["end"]] or launch.get("timezone") != "Asia/Shanghai"
            if changed or next_edition:
                self.checkpoint()
            self.episode = value
            self._edition_revision += 1
            ws.media_page.music_panel.set_edition(self.episode)
            self.sync_edition_dates()
            if changed:
                ws.roundup._new_snapshot(ws.roundup.collection)
            dialog.accept()

        buttons.accepted.connect(save_dialog)
        refresh()
        if dialog.exec() == QDialog.DialogCode.Accepted:
            ws.news.prune_out_of_range()
            ws.news._update_script_rows()
            self.apply_mode()
            self.notify_changed()
            self.poll()

    def _save_runtime(self) -> None:
        if not self.ws.dashboard.date_ranges_valid():
            raise ValueError(tr("date.range.invalid"))
        self.settings = self.current_settings()
        save_settings(self.settings)
        apply_settings(self.settings)
        self.ws.feed_panel.save_state()
        self.ws.roundup.settings = self.settings

    def apply_rules(self) -> None:
        if self.busy():
            raise ValueError(tr("production.conflict"))
        value = self.ws.rules.settings()
        fields = {k: getattr(value, k) for k in ("prompt_preset", "summary_prompt", "filter_prompt", "title_prompt", "roundup_prompt")}
        self.ws.preferences.original_settings = replace(self.ws.preferences.original_settings, **fields)
        self.apply_preferences()
        self._saved_rules = self.rules_signature()

    def apply_preferences(self) -> None:
        if self.busy():
            raise ValueError(tr("production.conflict"))
        ep = self.ws.export_page
        self.settings = self.ws.dashboard.settings_snapshot(
            replace(
                self.ws.preferences.settings(),
                output_dir=ep.output_edit.text().strip(),
                export_markdown=ep.markdown_check.isChecked(),
                export_word=ep.word_check.isChecked(),
                export_premiere=False,
                export_sqlite=False,
                video_workflow="complete",
                language="zh_CN",
            )
        )
        if self.episode.get("review_range"):
            self.settings = replace(self.settings, display_timezone="Asia/Shanghai")
        save_settings(self.settings)
        apply_settings(self.settings)
        set_ui_language("zh_CN")
        self.ws.theme.apply(self.settings.theme_mode)
        self.ws.log.apply_theme(self.ws.theme)
        self.ws.roundup.settings = self.settings
        self._saved_preferences = self.preference_signature()
        self.ws.settings_applied.emit()
        self.apply_mode()
        self.update_header()
        self.ws.task_text.setText(tr("production.settings_saved"))

    def choose_output(self) -> None:
        ep = self.ws.export_page
        path = QFileDialog.getExistingDirectory(self.ws, tr("production.choose_output"), ep.output_edit.text())
        if path:
            ep.output_edit.setText(path)
            self.notify_changed()

    def open_output(self) -> None:
        path = Path(self.ws.export_page.output_edit.text())
        path.mkdir(parents=True, exist_ok=True)
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(path.resolve())))

    def choose_workspace(self) -> None:
        path = QFileDialog.getExistingDirectory(self.ws, tr("production.workspace"), str(workspace_path() or Path.home()))
        if path:
            self.request_leave(path)

    # ── Background Jobs ──────────────────────────────────────────────────────

    def _news_job(self, kind: str, action, payload) -> None:
        if any(k not in ("maintenance", "news_image", "update") for k, *_ in self.task_rows()):
            raise ValueError(tr("production.conflict"))
        self.stop_preview()
        self._news_export_scope = self.export_scope("news")
        self._save_runtime()
        self.worker_kind = kind
        self._news_phase = ""
        if kind == "complete_video":
            self._export_activity = "正在准备本期视频"
        if kind in ("collect", "write", "narration_retry", "voice_audio", "complete_video"):
            path = self._checkpoint_path()
            before = self.snapshot()
            output = Path(self.settings.output_dir)

            def run(data, token):
                write_json(path, before, compact=True)
                token.check()
                value = action(data, token)
                if kind in ("collect", "write") and isinstance(value, dict) and not token.is_cancelled:
                    try:
                        value["_launch_collection"] = load_existing(output)
                    except (OSError, ValueError, TypeError):
                        pass
                return value

        else:
            run = action
        self.worker = RoundupWorker(run, payload, self)
        self.worker.news_context = (workspace_path(), self._edition_revision, self.ws.news.bundle, self.ws.news.selection_revision)
        self.worker.finished.connect(self._news_finished)
        if kind in ("collect", "write"):
            self.worker.progress.connect(self._show_news_phase)
        self.ws.news.set_running(kind != "export")
        self.worker.start()
        self.poll()

    def _show_news_phase(self, message: str, *_) -> None:
        if self.sender() is self.worker and self.worker and not self.worker.token.is_cancelled:
            self._news_phase = message
            self.ws.task_text.setText(message)

    def _report_news_phase(self, message: str) -> None:
        self.worker.progress.emit(message, 0, 0)

    def start_news_image(self, article, options: dict) -> None:
        if self.image_worker:
            raise ValueError("正在处理新闻素材，可等待或在底部取消")
        from services.news_images import acquire, acquire_slideshow, set_slideshow

        if options.get("video"):
            from services.news_video import acquire as acquire_video

            action = lambda data, token: acquire_video(data, options["video"], token)
        elif options.get("remove_video"):
            from services.news_video import remove

            action = lambda data, token: remove(data)
        elif options.get("trim"):
            from services.news_video import trim

            action = lambda data, token: trim(news_id(data.news.key), *options["trim"])
        elif "files" in options:
            action = lambda data, token: acquire_slideshow(data, options["files"], token)
        elif "slideshow" in options:
            action = lambda data, token: set_slideshow(data, options["slideshow"])
        else:
            action = lambda data, token: acquire(data, token, **options)
        self.image_worker = RoundupWorker(action, deepcopy(article), self)
        self.image_worker.video = bool(options.get("video") or options.get("remove_video") or options.get("trim"))
        self.image_worker.finished.connect(self._news_image_finished)
        self.image_worker.start()
        self.poll()

    def _news_image_finished(self) -> None:
        worker = self.image_worker
        self.image_worker = None
        self.ws.news.set_article_images(worker.payload)
        self._frame_key = None
        if self.mode == "news":
            self.refresh_visible_voice()
        if worker.video:
            self.ws.task_text.setText(
                "视频素材处理失败：" + worker.error
                if worker.error
                else "已取消新闻视频处理"
                if worker.cancelled
                else "新闻视频素材已更新"
            )
        else:
            self.ws.task_text.setText(
                "图片处理失败：" + worker.error
                if worker.error
                else "已取消图片下载，正式图片保留"
                if worker.cancelled
                else "图片处理完成；未找到配图时可导入本地图片"
            )
        worker.deleteLater()
        self.notify_changed()
        self.poll()

    def start_news_collect(self) -> None:
        if (
            self.ws.news.bundle
            and QMessageBox.question(self.ws, tr("production.materials"), tr("production.replace_collection"))
            != QMessageBox.StandardButton.Yes
        ):
            return
        feeds = self.ws.feed_panel.enabled_feeds()
        self._news_job("collect", lambda data, token: prepare_news(feeds, token, collect_only=True, progress=self._report_news_phase), {})

    def start_news_write(self) -> None:
        from services.news_voice import has_existing_spoken

        ws = self.ws
        bundle = ws.news.selected_bundle(for_write=True)
        feeds = ws.feed_panel.enabled_feeds()
        skip = {identifier for identifier, draft in ws.news.voices.items() if has_existing_spoken(draft)}
        skip.update(identifier for identifier, row in ws.news.narration_failures.items() if row.get("已跳过"))
        skip.update(news_id(key) for key in ws.news.merged_members())
        protected_keys = {key for key, checked in ws.news.script_preferences.items() if checked}
        protected_keys.update(ws.news.edited)
        protected_keys.update(
            a.news.key
            for a in ws.news._rows("articles")
            if ws.news.in_edition(a) and news_id(a.news.key) in skip
        )
        bundle["editorial_protected"] = list(protected_keys)
        bundle["editorial_merges"] = {key: row for key, row in bundle.get("news_events", {}).items() if "merged_checks" in row}
        bundle["editorial_launches"] = deepcopy(ws.roundup.draft["snapshot"]["items"])
        self._news_job(
            "write",
            lambda data, token: prepare_news(feeds, token, prepared=data, narration_skip=skip, progress=self._report_news_phase),
            bundle,
        )
        ws.navigation.setCurrentRow(1)

    def start_news_export(self) -> None:
        bundle = self.ws.news.selected_bundle()
        settings = self.current_settings()
        self._news_job("export", lambda data, token: export_news(data, settings, token), bundle)

    def propose_news_voice(self) -> None:
        from services import news_voice

        draft = self.ws.news.voice_draft()
        if draft is None:
            raise ValueError("请先选择新闻")
        article = deepcopy(self.ws.news.current_article())
        settings = self.current_settings()
        events = {article.news.key: deepcopy(self.ws.news.editorial_event(article))}
        self._news_proposal_basis = draft["segments"][0]["spoken"]
        self._news_job("voice_propose", lambda _data, token: news_voice.propose_missing([article], settings, token, set(), events=events), deepcopy(draft))

    def retry_news_narrations(self) -> None:
        from services import news_editorial, news_voice
        from services.weekly_report import prepared_scope

        ws = self.ws
        articles = deepcopy(ws.news.failed_articles())
        if not articles:
            return
        settings = self.current_settings()
        events = {a.news.key: deepcopy(ws.news.editorial_event(a)) for a in articles}
        source_events = deepcopy((ws.news.bundle or {}).get("news_events", {}))
        source_rows = {
            a.news.key: deepcopy(a)
            for a in ws.news._rows("sources")
            if any(a.news.key in row.get("related", []) for row in events.values())
        }
        fetch = {a.news.key for a in articles if ws.news.narration_failures[news_id(a.news.key)].get("状态") in ("待补资料", "飞后结果待补")}
        cutoff = news_editorial.cutoff_for(prepared_scope(settings)["news"], settings.display_timezone)

        def retry(data, token):
            refreshed = {}
            for article in data:
                if token.is_cancelled:
                    break
                key = article.news.key
                event = events[key]
                if key not in fetch or any(row.get("manual") for row in article.evidence):
                    continue
                related = [source_rows[k] for k in event.get("related", []) if k in source_rows]
                try:
                    if missing := event.get("missing_sources"):
                        for row in related:
                            if row.news.key in missing:
                                refreshed.update(news_editorial.retry_material(row, [], source_events.get(row.news.key, {}), token, cutoff))
                        components = [refreshed.get(row.news.key, row) for row in related if row.news.key in event["merged_checks"]]
                        preview = news_editorial.merge_preview(components, source_events)
                        event["missing_sources"] = preview["missing_sources"]
                        event["conflicts"] = preview["conflicts"]
                        if preview["spoken"]:
                            article.body = preview["spoken"]
                            article.evidence = preview["evidence"]
                            refreshed[key] = article
                    else:
                        refreshed.update(
                            news_editorial.retry_material(
                                article,
                                related if event.get("phase") == "pending" else [],
                                event,
                                token,
                                parse_datetime(event.get("cutoff")) or cutoff,
                            )
                        )
                except TaskCancelledError:
                    break
            results = news_voice.propose_missing([refreshed.get(a.news.key, a) for a in data], settings, token, set(), events=events, cutoff=cutoff)
            return (*results, refreshed, {key: row for key, row in events.items() if row})

        self._news_job("narration_retry", retry, articles)

    def news_audio(self, *, force: bool = False, play: bool = False) -> None:
        from services import news_voice
        from services.roundup_audio import current_audio, reading_text

        draft = self.media_draft()
        segment = draft["segments"][0]
        if not segment["spoken"].strip():
            raise ValueError("请先在稿件页生成或编辑新闻口播稿，摘要不会自动用于配音")
        if current_audio(draft, segment) and not force and play:
            self._preview_select_pending = True
            self._preview_news()
            self.toggle_preview()
            return
        voice = draft["tts"]
        if not voice.get("python") or not Path(voice["python"]).is_file() or not (
            voice.get("speaker", "").startswith("my:") or voice.get("model") and Path(voice["model"]).is_dir()
        ):
            self.ws.show_voice_settings()
            self.ws.settings_page.voice_setup.status.setText("请先自动配置语音，或检查已有环境；不需要重新下载可用模型")
            return
        text = reading_text(draft, segment)
        if draft.get("approved_text") != roundup.digest(text):
            if (
                QMessageBox.question(self.ws, "确认本条最终朗读文本", text + "\n\n按当前口播稿生成配音？来源和状态不会朗读。")
                != QMessageBox.StandardButton.Yes
            ):
                return
        news_voice.approve(draft)
        self._news_play_after = play
        provider = self.ws.roundup.tts_provider

        def action(data, token):
            from ai.qwen_aligner import QwenForcedAligner

            provider.configure(data["tts"])
            aligner = data.get("aligner", {})
            return news_voice.synthesize(
                data,
                provider,
                QwenForcedAligner(aligner, self.ws.roundup.tts_state_changed.emit) if aligner.get("model") and aligner.get("python") else None,
                token,
                force=force,
            )

        self._news_job("voice_audio", action, deepcopy(draft))

    def align_news_voice(self) -> None:
        draft = self.media_draft()
        aligner = draft.get("aligner", {})
        if not aligner.get("model") or not aligner.get("python"):
            self.ws.show_voice_settings()
            self.ws.settings_page.voice_setup.status.setText("请先配置或检查现有对齐环境")
            return

        def action(data, token):
            from ai.qwen_aligner import QwenForcedAligner
            from services.roundup_sync import align_draft

            self.ws.roundup.tts_provider.unload()
            return align_draft(data, QwenForcedAligner(data["aligner"], self.ws.roundup.tts_state_changed.emit), token)

        self._news_job("voice_align", action, deepcopy(draft))

    def export_complete(self, *, preview: bool = False) -> None:
        from services.episode import make_video
        from services.voice_profiles import configured

        ws = self.ws
        launch = ws.roundup.draft
        if any(row["included"] for row in launch["selection"]):
            ws.roundup._sync(validate=False)
        else:
            launch = None
        articles = [a for a in ws.news.selected_articles() if not ws.news.blocked(a)]
        news = [ws.news.voice_draft(article) for article in articles]
        if not launch and not news:
            raise ValueError("请先勾选可制作的内容，待补资料可在稿件页处理")
        voice = ws.roundup.voice_settings()
        if not configured(voice["tts"]):
            ws.show_voice_settings()
            ws.settings_page.voice_setup.status.setText("请配置语音环境后导出本期内容")
            return
        output = str(resource_path("cache", "episode-previews")) if preview else ws.export_page.output_edit.text().strip()
        if not output:
            raise ValueError("请先选择输出目录")
        linked = bool(self.episode.get("review_range"))
        payload = dict(
            episode=self.episode,
            launch=launch,
            articles=articles,
            news=news,
            voice=voice,
            parts=False,
            preview=preview,
            intro=str(ws.intro.result_path) if ws.intro.result_path and not linked else None,
            intro_options=ws.intro.options() if (ws.intro.template.is_file() or linked and ws.intro.result_path) else None,
            scope=self.export_scope("complete"),
        )
        payload["news_basis"] = {d["news_id"]: d["segments"][0]["spoken"] for d in news}
        payload["launch_basis"] = roundup.digest(launch["segments"]) if launch else None
        settings = self.current_settings()
        self._news_job(
            "complete_video",
            lambda data, token: make_video(
                data,
                settings,
                output,
                ws.roundup.tts_provider,
                token,
                lambda message, done, total: self.worker.progress.emit(message, done, total),
            ),
            deepcopy(payload),
        )
        self.worker.progress.connect(self._export_progress)

    def _export_progress(self, message: str, done: float, total: float) -> None:
        self._export_activity = message
        self.ws.task_text.setText(message)
        self.ws.task_progress.setRange(0, max(1, round(total * 100)))
        self.ws.task_progress.setValue(round(done * 100))

    def import_legacy(self) -> None:
        source = QFileDialog.getExistingDirectory(self.ws, "选择旧工作区或便携版数据目录")
        if not source:
            return
        target = QFileDialog.getExistingDirectory(self.ws, "选择空的导入目标目录")
        if not target:
            return
        from services.workspace_import import import_data

        self._news_job("import", lambda data, token: import_data(data["source"], data["target"], token), dict(source=source, target=target))

    def _news_voice_finished(self, worker, kind: str) -> None:
        from services import news_voice

        ws = self.ws
        payload = worker.payload
        identifier = payload["news_id"]
        current = ws.news.voices.get(identifier)
        if kind != "voice_propose" and current and current["segments"][0]["spoken"] == payload["segments"][0]["spoken"]:
            ws.news.voices[identifier] = payload
        if worker.error:
            ws.record_diagnostic(dict(操作=kind, 原因=worker.error))
            page = 1 if kind == "voice_propose" else 2
            if self.mode == "news" and ws.navigation.currentRow() == page:
                ws.task_text.setText("新闻操作失败，已有稿件和音频保留")
            else:
                ws.task_text.setText(tr("ready"))
        elif worker.cancelled:
            ws.task_text.setText("已取消；成功音频及历史版本保留")
        elif kind == "voice_propose":
            proposals, failures, states = worker.value
            proposal = proposals.get(identifier)
            ws.task_text.setText(tr("ready"))
            if not proposal:
                ws.news.apply_narrations({}, failures, states)
                if failures:
                    ws.record_diagnostic(dict(口播失败=failures))
                elif states[identifier] == "skipped":
                    ws.task_text.setText("请先在设置中配置文本模型")
            elif current and current["segments"][0]["spoken"] == self._news_proposal_basis:
                old = current["segments"][0]["spoken"]
                proposed = proposal["spoken"]
                preview = "当前口播：\n" + (old or "（尚未填写）") + "\n\n生成提案（待审稿）：\n" + proposed
                if (
                    QMessageBox.question(ws, "采用新闻口播提案", preview + "\n\n采用此稿？原始新闻资料不会改变。")
                    == QMessageBox.StandardButton.Yes
                ):
                    self.checkpoint()
                    news_voice.apply_proposal(current, proposal)
                    ws.news.narration_failures.pop(identifier, None)
                    ws.news.editor_tabs.setCurrentIndex(0)
                    ws.task_text.setText("已采用本条口播稿")
            else:
                ws.task_text.setText("口播已修改，生成提案未覆盖当前稿件")
        else:
            ws.task_text.setText(news_voice.state(ws.news.voices[identifier]))
        worker.deleteLater()
        ws.news._update_script_rows()
        ws.news.refresh_voice()
        self.voice_refresh()
        self.notify_changed()
        self.poll()
        if kind == "voice_audio" and not worker.error and not worker.cancelled and getattr(self, "_news_play_after", False):
            if self.mode == "news" and ws.news.voice_draft().get("news_id") == identifier:
                from services.roundup_audio import current_audio

                if current_audio(ws.news.voices[identifier], ws.news.voices[identifier]["segments"][0]):
                    self._preview_select_pending = True
                    self._preview_news()
                    self.toggle_preview()

    def _news_finished(self) -> None:
        ws = self.ws
        worker, kind = self.worker, self.worker_kind
        self.worker = None
        ws.news.set_running(False)
        workspace, edition, bundle, revision = worker.news_context
        changed = bundle is not ws.news.bundle or revision != ws.news.selection_revision
        if workspace != workspace_path() or edition != self._edition_revision or (kind in ("collect", "write", "narration_retry", "complete_video") and changed):
            worker.deleteLater()
            self.poll()
            ws.task_text.setText("期次或工作区已切换，已忽略旧任务的界面结果")
            return
        if kind == "complete_video":
            data = worker.payload
            for draft in data["news"]:
                identifier = draft["news_id"]
                previous = ws.news.voices.get(identifier)
                if previous and previous["segments"][0]["spoken"] == data["news_basis"][identifier]:
                    ws.news.voices[identifier] = draft
                    if draft["segments"][0]["spoken"].strip():
                        ws.news.narration_failures.pop(identifier, None)
            launch = data["launch"]
            current = ws.roundup.draft
            if launch and launch["id"] == current["id"]:
                produced = data.get("produced_launch") or {}
                by_id = {s["id"]: s for s in produced.get("segments", [])}
                new_segments = roundup.digest(current["segments"]) == data["launch_basis"]
                if new_segments:
                    current["segments"] = launch["segments"]
                for s in current["segments"]:
                    generated = by_id.get(s["id"])
                    if generated and roundup.narration_text(generated) == roundup.narration_text(s):
                        for key in ("audio", "audio_error", "alignment", "alignment_error", "sync_manual", "units"):
                            if key in generated:
                                s[key] = generated[key]
                if new_segments:
                    ws.roundup._show_segments(max(0, ws.roundup.segment_list.currentRow()))
            result = worker.value or dict(paths=[], failed=[], cancelled=worker.cancelled)
            if data["preview"] and result["paths"]:
                QDesktopServices.openUrl(QUrl.fromLocalFile(result["paths"][0]))
            elif not data["preview"]:
                for path in result["paths"]:
                    self.add_result(path, data["scope"])
            if result["failed"] or result.get("alignment_pending"):
                ws.record_diagnostic(dict(制作失败=result["failed"], 字幕对齐=result.get("alignment_pending", [])))
            self.refresh_files()
            self.voice_refresh()
            self.notify_changed()
            self.poll()
            if result["failed"]:
                issue = result["failed"][0]
                status = f"{issue['title']} · {issue['reason'].splitlines()[0]}" if issue["reason"] else issue["title"]
                if len(result["failed"]) > 1:
                    status += f" · 共 {len(result['failed'])} 项失败，查看诊断后可重试"
            elif result["cancelled"]:
                status = "已取消，可再次导出"
            else:
                status = "本期预览已打开" if data["preview"] else "本期视频已导出"
                if result.get("alignment_pending"):
                    status += " · 部分字幕采用段落级时间"
            ws.task_text.setText(worker.error or status)
            worker.deleteLater()
            return
        if kind.startswith("voice_"):
            self._news_voice_finished(worker, kind)
            return
        failures = {}
        if worker.error:
            ws.record_diagnostic(dict(操作=kind, 原因=worker.error))
            page = {"write": 1, "narration_retry": 1, "collect": 0, "export": 3, "complete_video": 3}.get(kind)
            if page is None or (self.mode == "news" or kind == "complete_video") and ws.navigation.currentRow() == page:
                ws.task_text.setText("操作失败，已有内容保留")
            else:
                ws.task_text.setText(tr("ready"))
            if kind in ("write", "narration_retry"):
                ws.news.batch_hint.setText("生成失败，已有稿件保留。可在任务栏查看诊断。")
                ws.news.batch_hint.show()
        elif worker.cancelled:
            ws.task_text.setText(tr("production.cancelled"))
            if kind == "write":
                ws.news.batch_hint.setText(f"口播阶段开始前已取消，共 {len(worker.payload['articles'])} 条，已有稿件保留。")
                ws.news.batch_hint.show()
        elif kind == "narration_retry":
            proposals, failures, states, refreshed, events = worker.value
            ws.news.apply_retry_material(refreshed, events)
            ws.news.apply_narrations(proposals, failures, states)
            ws.news.script_included.update(
                a.news.key
                for a in ws.news._rows("articles")
                if news_id(a.news.key) in proposals and ws.news.script_preferences.get(a.news.key) is not False
            )
            ws.news._update_script_rows()
            if failures:
                ws.record_diagnostic(dict(口播失败=failures))
            ws.task_text.setText("口播重试结束" if self.mode == "news" and ws.navigation.currentRow() == 1 else tr("ready"))
        elif kind == "export":
            for path in worker.value:
                self.add_result(path, self._news_export_scope)
            self.refresh_files()
            ws.task_text.setText(tr("production.export_done"))
        elif kind == "import":
            ws.task_text.setText("旧数据已备份并导入：" + worker.value + "；原目录保留。")
            if QMessageBox.question(ws, "导入完成", "是否打开导入后的工作区？原目录与备份均保留。") == QMessageBox.StandardButton.Yes:
                QTimer.singleShot(0, lambda path=worker.value: self.request_leave(path))
        else:
            failures = worker.value.get("narration_failures", {})
            collection = worker.value.pop("_launch_collection", None)
            ws.news.adopt(worker.value, collected=kind == "collect")
            if failures:
                ws.record_diagnostic(dict(口播失败=failures))
            ws.task_text.setText("新闻稿件已处理" if kind == "write" else "新闻资料已采集")
            if collection is not None:
                ws.roundup.collection = collection
        worker.deleteLater()
        self.notify_changed()
        self.poll()
        if kind in ("write", "narration_retry") and not worker.error and not worker.cancelled and failures:
            ws.news.show_failures()

    def start_diagnostic(self, kind: str) -> None:
        if self.aux_worker is not None:
            raise ValueError(tr("production.conflict"))
        if kind == "launch":
            from feeds.launches import get_launches, last_error

            settings = self.current_settings()
            if not self.ws.dashboard.date_ranges_valid():
                raise ValueError(tr("date.range.invalid"))

            def action(_, token):
                token.check()
                rows = get_launches(
                    limit=5,
                    launch_range=settings.launch_range,
                    start_date=settings.launch_start_date,
                    end_date=settings.launch_end_date,
                    display_timezone=settings.display_timezone,
                    timeout=5,
                )
                token.check()
                if last_error():
                    raise ValueError(last_error())
                return [dict(name=a.news.title, time=a.news.published, description=a.body) for a in rows]

            self._aux_config = None
            self.aux_kind = kind
            self.aux_worker = RoundupWorker(action, {}, self)
            self.aux_worker.finished.connect(self._diagnostic_finished)
            self.aux_worker.start()
            self.poll()
            return
        from ai.configuration import provider_config_from_settings
        from ai.providers import list_models, test_connection

        config = provider_config_from_settings(self.ws.preferences.settings())
        if not config.api_key:
            raise ValueError(tr("missing.api.key"))
        self._aux_config = config
        self.ws.preferences._model_request = config
        self.aux_kind = kind
        candidates = list(self.ws.preferences.settings().model_candidates)
        action = (
            (lambda _, token: list_models(config, cancel_token=token))
            if kind == "models"
            else (lambda _, token: test_connection(config, candidates, cancel_token=token))
        )
        self.aux_worker = RoundupWorker(action, {}, self)
        self.aux_worker.finished.connect(self._diagnostic_finished)
        self.aux_worker.start()
        self.poll()

    def _diagnostic_finished(self) -> None:
        worker = self.aux_worker
        self.aux_worker = None
        error = worker.error or ""
        if self._aux_config and self._aux_config.api_key:
            error = error.replace(self._aux_config.api_key, "[REDACTED]")
        if worker.cancelled:
            self.ws.task_text.setText(tr("production.cancelled"))
        elif error:
            self.ws.record_diagnostic(dict(操作=self.aux_kind, 原因=error))
            self.ws.task_text.setText("检查失败，可查看诊断")
        elif self.aux_kind == "launch":
            self.ws.record_diagnostic(worker.value)
            self.ws.task_text.setText(tr("production.finished", task=tr("launch_test_title")))
        elif self.aux_kind == "models":
            self.ws.preferences._models_discovered(self._aux_config, worker.value, "")
            self.ws.task_text.setText(tr("production.models_done"))
        else:
            result = worker.value
            self.ws.record_diagnostic(dict(provider=self._aux_config.provider, model=result.model, elapsed_ms=result.elapsed_ms))
            self.ws.task_text.setText(tr("production.connection_done"))
        worker.deleteLater()
        self.poll()

    # ── Downloads & Results ──────────────────────────────────────────────────

    def roundup_video_items(self) -> list[dict]:
        from utils.launch_status import launch_status_text
        from utils.time import format_datetime

        selected = {s["id"] for s in self.ws.roundup.draft["selection"] if s["included"]}
        items = []
        for item in self.ws.roundup.draft["snapshot"]["items"]:
            if item["ll2_id"] not in selected:
                continue
            names = roundup.display_names(item)
            name = names["name"]
            items.append(
                dict(
                    id="ll2:" + item["ll2_id"],
                    title=names["title"],
                    summary=name,
                    source="Launch Library 2",
                    display_record=names,
                    published=names["net"],
                    url=item.get("record_url")
                    or item.get("ll2_source", {}).get("url")
                    or "https://ll.thespacedevs.com/2.3.0/launches/" + item["ll2_id"] + "/",
                    categories=[],
                    video_type="launch",
                    launch_context=item,
                    launch=dict(
                        orbit=names["orbit"],
                        payload=names["payload"],
                        site=names["location"],
                        time=format_datetime(names["net"], self.ws.roundup.draft.get("timezone", "Asia/Shanghai")),
                        status=launch_status_text(dict(id=names["status_id"], name=names["status_name"])),
                        recovery=roundup.event_context(item, self.ws.roundup.draft)["recovery"],
                    ),
                )
            )
        return items

    def sync_download_tasks(self) -> None:
        if self.ws.downloads.worker is not None:
            return
        items = self.roundup_video_items() if self.mode == "roundup" else (self.ws.news.bundle or {}).get("launch_video_items", [])
        self.ws.downloads.snapshot_items = items
        self.ws.downloads._populate_tasks()

    def export_scope(self, mode: str | None = None) -> str:
        mode = mode or self.mode
        if mode == "complete":
            basis = [self.episode["number"], self.episode["date"], self.episode.get("music", []), self.export_scope("roundup"), self.export_scope("news")]
            if self.episode.get("review_range"):
                basis.append(self.episode["review_range"])
            options = music_settings(self.episode)
            if options != MUSIC_DEFAULTS:
                basis.append(options)
        elif mode == "roundup":
            draft = self.ws.roundup.draft
            basis = [draft["start"], draft["end"], draft.get("timezone")]
        else:
            basis = (self.ws.news.bundle or {}).get("source_scope") or {key: getattr(self.current_settings(), key) for key in SOURCE_DATE_KEYS}
        return mode + ":" + roundup.digest(basis)

    def add_result(self, path: str, scope: str) -> None:
        resolved = str(Path(path).resolve())
        if resolved not in self.results:
            self.results.append(resolved)
        self.result_scopes[resolved] = scope

    def refresh_files(self) -> None:
        ep = self.ws.export_page
        ep.output_files.clear()
        scopes = {self.export_scope(), self.export_scope("complete")}
        current = {Path(path).resolve() for path in self.results if self.result_scopes.get(path) in scopes}
        if self.mode == "roundup":
            current = {path for path in current if path.suffix.lower() == ".mp4" and not path.name.lower().endswith(".intro.mp4")}
        history = ep.history_toggle.isChecked()
        ep.result_title.setText("历史成果" if history else "本期成果")
        ep.history_toggle.setText("返回本期成果" if history else "查看历史成果")
        paths = current
        directory = ep.output_edit.text().strip()
        if history:
            paths = {Path(path).resolve() for path in self.results} - current
            if directory:
                root = Path(directory)
                existing = [
                    p for p in root.glob("SpaceWeekly_*") if p.is_dir() or p.suffix in (".json", ".md", ".docx", ".wav", ".srt", ".mov", ".mp4")
                ]
                existing += list((root / "video-cards").glob("*/manifest.json")) + list((root / "video-cards").glob("*.intro.mp4"))
                paths.update(p.resolve() for p in existing if p.resolve() not in current)
        dated = []
        for path in paths:
            try:
                dated.append((path.stat().st_mtime, path))
            except OSError:
                continue
        for modified, p in sorted(dated, reverse=True):
            stamp = datetime.fromtimestamp(modified).strftime("%m-%d %H:%M")
            label = (
                ("新闻配音素材包" if p.name.startswith("SpaceWeekly_news_voice_") else "发射综述素材包")
                if p.is_dir()
                else "画面素材清单"
                if p.name == "manifest.json"
                else p.name
            ) + " · " + stamp
            manifest = p / "manifest.json" if p.is_dir() else p
            if manifest.name == "manifest.json" and manifest.is_file():
                try:
                    if json.loads(manifest.read_text(encoding="utf-8")).get("state") == "incomplete":
                        label = tr("production.incomplete") + " " + label
                except (OSError, ValueError):
                    pass
            ep.output_files.addItem(label)
            cell = ep.output_files.item(ep.output_files.count() - 1)
            cell.setData(Qt.ItemDataRole.UserRole, str(p))
            cell.setToolTip(str(p))
        ep.output_hint.setText(("暂无历史成果。" if history else "本期尚未导出文件。") if not dated else "")
        ep.output_hint.setVisible(not dated)

    # ── Session Persistence & Polling ────────────────────────────────────────

    def _daily(self) -> dict:
        s = self.current_settings()
        return {
            k: getattr(s, k)
            for k in (
                "report_title",
                "rss_limit",
                "news_dedup_enabled",
                "news_event_date_check_enabled",
                "news_filter_level",
                "date_mode",
                "start_date",
                "end_date",
                "launch_range",
                "launch_start_date",
                "launch_end_date",
                "export_markdown",
                "export_word",
                "export_premiere",
                "export_sqlite",
                "output_dir",
            )
        }

    def remember_source_dates(self, *_) -> None:
        if self._restoring or not self.ws.dashboard.date_ranges_valid():
            return
        settings = self.current_settings()
        try:
            write_json(resource_path("config", "source-date-ranges.json"), {key: getattr(settings, key) for key in SOURCE_DATE_KEYS})
        except OSError as error:
            self.ws.task_text.setText("无法保存来源日期选项：" + str(error))

    def _restore_source_dates(self) -> None:
        path = resource_path("config", "source-date-ranges.json")
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
            for index, choices in ((0, NEWS_DATE_RANGES), (3, LAUNCH_DATE_RANGES)):
                mode, start, end = (value[key] for key in SOURCE_DATE_KEYS[index : index + 3])
                if mode not in {"custom", *(choice for _, choice in choices)}:
                    raise ValueError("未知日期预设")
                first, last = date.fromisoformat(start), date.fromisoformat(end)
                if mode == "custom" and first > last:
                    raise ValueError("日期范围无效")
            self.settings = replace(self.settings, **{key: value[key] for key in SOURCE_DATE_KEYS})
            self.ws.dashboard.apply_settings(self.settings)
        except FileNotFoundError:
            pass
        except (OSError, ValueError, TypeError, KeyError) as error:
            self.ws.task_text.setText("无法恢复来源日期选项：" + str(error))

    def _roundup_controls(self) -> dict:
        r = self.ws.roundup
        return dict(
            start=r.start.date().toString("yyyy-MM-dd"),
            end=r.end.date().toString("yyyy-MM-dd"),
            target=r.target.currentText(),
            python=r.python.text(),
            model=r.model.text(),
            speaker=r.speaker_id(),
            style=r.style.text(),
            device=r.device.currentText(),
            timeout=r.timeout.value(),
            pause=r.pause.value(),
            pronunciations=r.pronunciations.toPlainText(),
        )

    def content_state(self, *, for_poll: bool = False) -> dict:
        ws = self.ws
        draft = ws.roundup.draft
        if for_poll:
            writing_input = draft.get("writing_input")
            if writing_input is not self._writing_input_digest[0]:
                self._writing_input_digest = (writing_input, roundup.digest(writing_input))
            if writing_input is not None:
                draft = dict(draft, writing_input=self._writing_input_digest[1])
        return dict(
            version=1,
            daily=self._daily(),
            roundup=draft,
            roundup_controls=self._roundup_controls(),
            news=ws.news.snapshot(for_poll=for_poll),
            material_edits=ws.materials_page.material_edits,
            intro=ws.intro.options(),
            intro_file=str(ws.intro.result_path) if ws.intro.result_path else None,
            results=self.results,
            result_scopes=self.result_scopes,
            episode=self.episode,
        )

    @staticmethod
    def _voice_state_hash(state: dict) -> str:
        episode = {key: value for key, value in state["episode"].items() if key not in ("music", "music_settings")}
        return roundup.digest({**state, "episode": episode})

    def snapshot(self) -> dict:
        ws = self.ws
        state = self.content_state()
        writing_input = state["roundup"].get("writing_input")
        detached = {id(state["news"]): state["news"]}
        if writing_input is not None:
            detached[id(writing_input)] = writing_input
        value = deepcopy(state, detached)
        value["view"] = dict(
            page=ws.navigation.currentRow() if ws.navigation.currentRow() >= 0 else ws._last_page,
            mode=self.mode,
            materials=ws.materials.currentIndex(),
            media=ws.media.currentIndex(),
            roundup_segment=ws.roundup.segment_list.currentRow(),
            news_source=ws.news.sources.currentRow(),
            news_article=ws.news.articles.currentRow(),
            spoken_scroll=ws.roundup.spoken.verticalScrollBar().value(),
            screen_scroll=ws.roundup.screen.verticalScrollBar().value(),
            narration_scroll=ws.roundup.narration_edit.verticalScrollBar().value(),
        )
        article = ws.news.current_article()
        if article:
            value["view"]["news_article_id"] = news_id(article.news.key)
        value["view"].update(ws.news.view_state())
        if ws.materials_page._detail_id:
            value["view"]["launch_detail_id"] = ws.materials_page._detail_id
        return value

    def restore(self, path: Path | None = None) -> None:
        ws = self.ws
        self._finish_recovery_write(wait=True)
        self._poster_request = None
        self._edition_revision += 1
        manual = resource_path("config", "production-session.json")
        recovery = resource_path("cache", "production-recovery.json")
        paths = [p for p in (manual, recovery) if p.exists()]
        if not paths and path is None:
            return
        path = path or max(paths, key=lambda p: p.stat().st_mtime_ns)
        try:
            value = validate_session(json.loads(path.read_text(encoding="utf-8")))
            self.episode = value.get("episode") or new_episode()
            ws.media_page.music_panel.set_edition(self.episode)
            daily = value.get("daily", {})
            self.settings = replace(self.settings, **{k: v for k, v in daily.items() if k in self._daily()})
            ws.materials_page.material_edits = value.get("material_edits", {})
            ws.dashboard.apply_settings(self.settings)
            ws.export_page.output_edit.setText(self.settings.output_dir)
            ws.export_page.markdown_check.setChecked(self.settings.export_markdown)
            ws.export_page.word_check.setChecked(self.settings.export_word)
            ws.roundup.draft = value["roundup"]
            ws.roundup._show_draft()
            ws.roundup.settings = self.settings

            intro = value.get("intro", {})
            ws.intro.result_path = Path(value["intro_file"]) if value.get("intro_file") else None
            ws.intro.open.setEnabled(bool(ws.intro.result_path and ws.intro.result_path.is_file()))
            ws.intro.title.setText(intro.get("title", ws.intro.title.text()))
            ws.intro.subtitle.setText(intro.get("subtitle", ws.intro.subtitle.text()))
            ws.intro.logo.setText(intro.get("logo_path") or "")
            for control, key in ((ws.intro.date, "date_text"), (ws.intro.end_date, "end_date")):
                parsed = QDate.fromString(intro.get(key) or intro.get("end_date_text", ""), "yyyy-MM-dd")
                if parsed.isValid():
                    control.setDate(parsed)
            ws.intro.logo_motion.setCurrentIndex(max(0, ws.intro.logo_motion.findData(intro.get("logo_motion"))))

            staged = value.get("roundup_controls", {})
            r = ws.roundup
            r._loading = True
            for key, control in (("start", r.start), ("end", r.end)):
                parsed = QDate.fromString(staged.get(key, ""), "yyyy-MM-dd")
                if parsed.isValid():
                    control.setDate(parsed)
            for key, control in (("python", r.python), ("model", r.model), ("style", r.style)):
                if key in staged:
                    control.setText(staged[key])
            for key, control in (("target", r.target), ("device", r.device)):
                if key in staged:
                    if control.findText(staged[key]) < 0:
                        control.addItem(staged[key])
                    control.setCurrentText(staged[key])
            if "speaker" in staged:
                r.refresh_speakers(staged["speaker"])
            if "timeout" in staged:
                r.timeout.setValue(staged["timeout"])
            if "pause" in staged:
                r.pause.setValue(staged["pause"])
            if "pronunciations" in staged:
                r.pronunciations.setPlainText(staged["pronunciations"])
            r._loading = False
            r._voice_dirty = True

            self.sync_edition_dates()
            ws.news.restore(value.get("news", {}))
            self.results = value.get("results", [])
            self.result_scopes = value.get("result_scopes", {})
            ws.intro.result_scope = self.result_scopes.get(str(ws.intro.result_path))
            view = value.get("view", {})
            ws.materials.setCurrentIndex(view.get("materials", 0))
            ws.content.setCurrentIndex(1 if view.get("mode") == "roundup" else 0)
            ws.navigation.setCurrentRow(max(0, min(3, view.get("page", 0))))
            ws.media.setCurrentIndex(max(0, min(2, view.get("media", 0))))
            r.segment_list.setCurrentRow(view.get("roundup_segment", 0))
            ws.news.restore_view(view)
            if "news_articles_focus" not in view:
                ws.news.select_article(view.get("news_article_id"))
            for index, row in enumerate(r.draft["selection"]):
                if row["id"] == view.get("launch_detail_id"):
                    r.tasks.setCurrentCell(index, 2)
                    break
            if "result_scopes" not in value:
                self.result_scopes = {
                    p: self.export_scope(
                        "roundup"
                        if Path(p).name.startswith("SpaceWeekly_roundup_")
                        else "news"
                        if Path(p).name.startswith("SpaceWeekly_news_voice_")
                        else self.mode
                    )
                    for p in self.results
                }
            self.refresh_files()
            for key, control in (("spoken_scroll", r.spoken), ("screen_scroll", r.screen), ("narration_scroll", r.narration_edit)):
                control.verticalScrollBar().setValue(view.get(key, 0))
            if manual.exists():
                saved = json.loads(manual.read_text(encoding="utf-8"))
                saved.pop("view", None)
                self._saved_hash = roundup.digest(saved)
            else:
                self._saved_hash = "no-manual-save"
            ws.task_text.setText(tr("production.restored"))
        except (ValueError, TypeError, KeyError, OSError, AttributeError, IndexError) as error:
            self._recovery_blocked = True
            ws.task_text.setText(tr("production.restore_failed", error=str(error)))

    def save(self) -> None:
        self._finish_recovery_write(wait=True)
        self.ws.roundup._store_segment()
        value = self.snapshot()
        path = resource_path("config", "production-session.json")
        if self._recovery_blocked and path.exists():
            backup = path.with_name(path.stem + ".unreadable-" + uuid4().hex[:8] + ".json")
            backup.write_bytes(path.read_bytes())
        write_json(path, value, compact=True)
        write_json(resource_path("cache", "production-recovery.json"), value, compact=True)
        self._saved_hash = roundup.digest({key: state for key, state in value.items() if key != "view"})
        self._recovery_blocked = False
        if not self.busy() and self.ws.dashboard.date_ranges_valid():
            self._save_runtime()
        self._observed_hash = roundup.digest(self.content_state(for_poll=True))
        self.update_header(check_saved=False)
        self._update_save_tooltip(self._saved_hash)

    def preference_signature(self) -> str:
        return roundup.digest({k: v for k, v in vars(self.ws.preferences.settings()).items() if k not in self._daily()})

    def rules_signature(self) -> str:
        value = self.ws.rules.settings()
        return roundup.digest({key: getattr(value, key) for key in ("summary_prompt", "filter_prompt", "title_prompt", "roundup_prompt", "prompt_preset")})

    @staticmethod
    def _checkpoint_path() -> Path:
        return resource_path("cache", "production-versions", datetime.now().strftime("%Y%m%d_%H%M%S_") + uuid4().hex[:8] + ".json")

    def checkpoint(self) -> None:
        write_json(self._checkpoint_path(), self.snapshot(), compact=True)

    def open_edition(self) -> None:
        if self.busy():
            raise ValueError(tr("production.conflict"))
        directory = resource_path("cache", "production-versions")
        if not directory.exists():
            directory = resource_path("output", "production-versions")
        path, _ = QFileDialog.getOpenFileName(self.ws, tr("production.open_edition"), str(directory), "JSON (*.json)")
        if path:
            if roundup.digest(self.content_state()) != self._saved_hash:
                if QMessageBox.question(self.ws, tr("production.unsaved"), tr("production.open_version_question")) != QMessageBox.StandardButton.Yes:
                    return
                self.checkpoint()
            self._restoring = True
            try:
                self.restore(Path(path))
            finally:
                self._restoring = False
            self.remember_source_dates()
            self.apply_mode()
            self.update_header()

    def task_rows(self) -> list[tuple]:
        ws = self.ws
        rows = []
        if ws.updates.worker:
            rows.append(("update", "软件更新", ws.updates.status.text(), ws.updates.cancel_work))
        if self.image_worker:
            rows.append(("news_image", "新闻画面素材", "正在更新视频素材" if self.image_worker.video else "正在下载或导入图片", self.image_worker.token.cancel))
        if ws.maintenance.worker:
            rows.append(("maintenance", "缓存维护", ws.maintenance.status.text(), ws.maintenance.cancel))
        if ws.voice_setup.worker:
            rows.append(("voice_setup", "语音配置", ws.voice_setup.status.text(), ws.voice_setup.cancel_work))
        if self.aux_worker:
            rows.append(("diagnostic", tr("production.diagnostics"), tr("production.working", task=self.aux_kind), self.aux_worker.token.cancel))
        if self.worker:
            label = {
                "voice_propose": "生成新闻口播",
                "voice_audio": "新闻配音与对齐",
                "voice_align": "新闻对齐",
                "collect": "采集新闻",
                "write": "生成新闻稿",
                "narration_retry": "重试失败口播",
                "export": "导出新闻",
                "complete_video": "导出带配音的 MP4",
                "import": "备份与导入旧工作区",
            }.get(self.worker_kind, "处理新闻")
            if self.worker_kind in ("collect", "write"):
                label = self._news_phase or label
            if self.worker.token.is_cancelled:
                label = tr("production.cancelling")
            rows.append(("news:" + self.worker_kind, tr("production.news"), label, self.worker.token.cancel))
        for key, component in (("roundup", ws.roundup), ("intro", ws.intro), ("downloads", ws.downloads)):
            worker = getattr(component, "worker", None) or getattr(component, "preview_worker", None)
            if worker is not None:
                name = tr("production." + key) if key == "roundup" else tr("video.intro") if key == "intro" else tr("video_download.title")
                rows.append((key, name, component.status.text(), component._cancel))
        return rows

    def busy(self) -> bool:
        return bool(self.task_rows())

    def cancel_all(self) -> None:
        for _key, _name, _text, cancel in self.task_rows():
            cancel()
        self.ws.task_text.setText(tr("production.cancelling"))

    def _finish_recovery_write(self, *, wait: bool = False) -> None:
        future = self._recovery_write
        if future is not None and (wait or future.done()):
            self._recovery_write = None
            try:
                self._update_save_tooltip(future.result())
            except OSError as error:
                self._recovery_blocked = True
                self.ws.task_text.setText(tr("production.failed", error=str(error)))

    @staticmethod
    def _write_recovery(path: Path, snapshot: dict) -> str:
        write_json(path, snapshot, compact=True)
        return roundup.digest({key: value for key, value in snapshot.items() if key != "view"})

    def poll(self, *, initialize: bool = False) -> None:
        if self._restoring:
            return
        ws = self.ws
        mp = ws.media_page
        ep = ws.export_page
        self._finish_recovery_write()
        if not initialize:
            self._poll_terms()
        rows = self.task_rows()
        ws.cancel_tasks.setVisible(bool(rows))
        ws.task_progress.setVisible(bool(rows))
        if self.worker_kind != "complete_video" or not self.worker:
            ws.task_progress.setRange(0, 0)
        if rows:
            ws.task_text.setText(
                self._export_activity
                if self.worker and self.worker_kind == "complete_video" and not self.worker.token.is_cancelled
                else " | ".join(name + ": " + text for _, name, text, _ in rows)
            )
        for key, component in (("roundup", ws.roundup), ("intro", ws.intro), ("downloads", ws.downloads)):
            text = component.status.text()
            if self._last_statuses.get(key) != text:
                self._last_statuses[key] = text
                ws.log.append_text(key + ": " + text)
                page = ws.navigation.currentRow()
                if not rows and (
                    (key == "roundup" and self.mode == "roundup" and page in (0, 1, 2, 3))
                    or key == "roundup"
                    and page == 2
                    and ws.roundup._job_kind in ("preview_audio", "voice_sample")
                    or page == 2
                    and ws.media.currentIndex() == {"intro": 1, "downloads": 2}.get(key)
                ):
                    ws.task_text.setText(text)
        ws.settings_page.apply_button.setEnabled(not rows)
        ws.settings_page.apply_button.setToolTip("有后台任务正在运行时暂不可保存设置" if rows else "")
        voice_idle = self.worker is None and ws.roundup.worker is None and ws.voice_setup.worker is None
        ws.settings_page.voice_settings.setEnabled(voice_idle)
        ws.roundup.speaker.setEnabled(voice_idle)
        mp.voice_sample_button.setEnabled(voice_idle)
        mp.music_panel.enabled.setEnabled(ws.roundup.worker is None)
        mp.music_panel.manage.setEnabled(ws.roundup.worker is None)
        mp.music_panel.mix_button.setEnabled(ws.roundup.worker is None)
        has_text = self.mode != "news" or bool(mp.voice_text.toPlainText().strip())
        mp.listen_button.setEnabled(voice_idle and has_text)
        mp.speech_button.setEnabled(voice_idle and has_text)
        voice_tip = "" if (voice_idle and has_text) else ("后台任务进行中，请稍候" if not voice_idle else "请先在「稿件」页生成或填写本条口播稿")
        mp.listen_button.setToolTip(voice_tip)
        mp.speech_button.setToolTip(voice_tip)
        mp.voice_text.setReadOnly(not voice_idle)
        mp.sync_button.setEnabled(voice_idle)
        ws.period.setEnabled(not rows)
        ws.materials_page.launch_detail_actions[0].setEnabled(ws.roundup.worker is None and ws.roundup.tasks.currentRow() >= 0)
        ep.export_news_button.setEnabled(self.worker is None)
        ep.complete_export_button.setEnabled(not rows)
        ep.episode_preview_button.setEnabled(not rows)
        export_tip = "有后台任务正在运行，请等待完成或取消后再导出" if rows else ""
        ep.complete_export_button.setToolTip(export_tip)
        ep.episode_preview_button.setToolTip(export_tip)
        ws.news.sources.setEnabled(True)
        ws.dashboard.setEnabled(self.worker is None)

        value = self.content_state(for_poll=True)
        key = roundup.digest(value)
        if key != self._observed_hash and self._recovery_write is None:
            self._observed_hash = key
            snapshot = self.snapshot()
            if not self._recovery_blocked and not self._discard:
                self._recovery_write = _BACKGROUND.submit(self._write_recovery, resource_path("cache", "production-recovery.json"), snapshot)
            voice_key = self._voice_state_hash(value)
            if voice_key != self._observed_voice_hash:
                self._observed_voice_hash = voice_key
                self.refresh_visible_voice()
            self.update_header(check_saved=False)
            ws.save_button.setToolTip(tr("production.unsaved"))
        path = getattr(ws.roundup, "last_export_path", None)
        if path and Path(path).exists() and str(Path(path).resolve()) not in self.results:
            self.add_result(path, self.export_scope("roundup"))
            self.refresh_files()
        if ws.intro.result_path and str(Path(ws.intro.result_path).resolve()) not in self.results:
            self.add_result(str(ws.intro.result_path), ws.intro.result_scope or self.export_scope())
            self.refresh_files()
        if self._pending_leave and not self.busy() and not ws.roundup.tts_provider.is_running:
            target = self._pending_leave
            self._pending_leave = None
            if not self._discard:
                if self._pending_rules:
                    self.apply_rules()
                elif self._pending_preferences:
                    self.apply_preferences()
                self.save()
            if target == "update":
                ws.update_ready.emit()
            elif target == "uninstall":
                ws.uninstall_ready.emit()
            elif target == "close":
                ws.close_ready.emit()
            else:
                ws.workspace_requested.emit(target)

    def request_leave(self, target: str = "close", *, cancel_running: bool = False) -> bool:
        ws = self.ws
        if self._pending_leave:
            return False
        self._pending_preferences = self.preference_signature() != self._saved_preferences
        self._pending_rules = self.rules_signature() != self._saved_rules
        if roundup.digest(self.content_state()) != self._saved_hash or self._pending_preferences or self._pending_rules:
            answer = QMessageBox.question(
                ws,
                tr("production.unsaved"),
                tr("production.leave_question"),
                QMessageBox.StandardButton.Save | QMessageBox.StandardButton.Discard | QMessageBox.StandardButton.Cancel,
                QMessageBox.StandardButton.Save,
            )
            if answer == QMessageBox.StandardButton.Cancel:
                return False
            self._discard = answer == QMessageBox.StandardButton.Discard
            if not self._discard:
                self.save()
        if self.busy() and not cancel_running and QMessageBox.question(ws, tr("production.tasks"), tr("production.leave_tasks")) != QMessageBox.StandardButton.Yes:
            self._discard = False
            return False
        if self._discard:
            recovery = resource_path("cache", "production-recovery.json")
            manual = resource_path("config", "production-session.json")
            if manual.exists():
                write_json(recovery, json.loads(manual.read_text(encoding="utf-8")))
            else:
                recovery.unlink(missing_ok=True)
        self._pending_leave = target
        self.cancel_all()
        self.release_preview()
        ws.preferences._model_timer.stop()
        ws.roundup.reject()
        ws.intro.refresh.stop()
        ws.intro._stop_preview()
        ws.intro._cancel()
        ws.downloads._save_preferences()
        ws.downloads._restore_pending = False
        ws.downloads._abort_thumbnails()
        ws.downloads._cancel()
        self.poll()
        return False

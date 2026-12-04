"""歌曲下载页的小播放器；媒体只来自共享服务的受控内存内容。"""
from __future__ import annotations

import threading
from html import escape

from PySide6.QtCore import QBuffer, QByteArray, QIODevice, QSignalBlocker, Qt, QUrl, Signal
from PySide6.QtWidgets import QFrame, QHBoxLayout, QLabel, QPushButton, QSlider, QVBoxLayout

from gui_qt.common import run_bg
from gui_qt.navigation import line_icon
from gui_qt.row_widgets import ElidedLabel


def playback_song(row, platform):
    """把页面行转换为 Qt-free 输入；真实校验仍由服务执行。"""
    raw = row.get("_song")
    data = raw.model_dump() if hasattr(raw, "model_dump") else dict(raw or {})
    return {
        "platform": data.get("platform") or row.get("_platform_key")
                    or row.get("_platform") or platform,
        "song_id": str(data.get("song_id") or row.get("id") or ""),
        "name": data.get("song_name") or data.get("title") or row.get("name") or "",
        "artist": data.get("singer") or row.get("artists") or "",
        "duration": row.get("duration") or row.get("dt") or (data.get("duration", 0) * 1000),
        "album_id": data.get("album_id") or "",
        "play_url": data.get("play_url") or "",
        "files": data.get("files") or [],
        "extra": data.get("extra") or {},
        "mode": data.get("mode") or "",
        "url": data.get("url") or "",
        "preview_begin": data.get("preview_begin") or 0,
        "preview_end": data.get("preview_end") or 0,
    }


def _time(milliseconds):
    seconds = max(0, int(milliseconds or 0)) // 1000
    return f"{seconds // 60}:{seconds % 60:02d}"


class MusicPlayerBar(QFrame):
    progress_changed = Signal(int, int, int)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._task_owner = parent
        self.setProperty("variant", "toolbar")
        self._player = self._audio = self._buffer = None
        self._cancel = threading.Event()
        self._generation = 0
        self._loading = False
        self._ready = False
        self._closed = False
        self._last_song = None
        self._preview = False
        self._duration = 0
        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 8, 12, 8)
        layout.setSpacing(6)
        top = QHBoxLayout()
        self.title = ElidedLabel()
        self.status = QLabel()
        self.status.setTextFormat(Qt.PlainText)
        self.status.setWordWrap(True)
        self.status.setProperty("role", "caption")
        self.toggle_btn = QPushButton("播放")
        self.toggle_btn.clicked.connect(self._toggle)
        self.stop_btn = QPushButton("停止")
        self.stop_btn.clicked.connect(self.stop)
        top.addWidget(self.title, 1)
        top.addWidget(self.status)
        top.addWidget(self.toggle_btn)
        top.addWidget(self.stop_btn)
        layout.addLayout(top)
        bottom = QHBoxLayout()
        self.position = QLabel("0:00 / 0:00")
        self.slider = QSlider(Qt.Horizontal)
        self.slider.setAccessibleName("播放进度")
        self.slider.setRange(0, 0)
        self.slider.sliderReleased.connect(self._seek)
        bottom.addWidget(self.slider, 1)
        bottom.addWidget(self.position)
        layout.addLayout(bottom)
        self.progress_changed.connect(self._progress)
        self._sync()
        self.hide()

    def has_active_tasks(self):
        return self._loading or self._ready

    def _ensure_player(self):
        if self._player is not None:
            return True
        try:
            from PySide6.QtMultimedia import QAudioOutput, QMediaPlayer
            self._audio = QAudioOutput(self)
            self._audio.setVolume(0.7)
            self._player = QMediaPlayer(self)
            self._player.setAudioOutput(self._audio)
            self._player.positionChanged.connect(self._position_changed)
            self._player.durationChanged.connect(self._duration_changed)
            self._player.seekableChanged.connect(lambda _value: self._sync())
            self._player.playbackStateChanged.connect(lambda _value: self._sync())
            self._player.mediaStatusChanged.connect(self._media_status)
            self._player.errorOccurred.connect(self._media_error)
            return True
        except Exception:
            self.status.setText("播放组件不可用")
            return False

    def play_song(self, song):
        if self._closed:
            return
        self.stop()
        self.show()
        self._last_song = dict(song)
        self.title.setText(f"{song.get('name') or '歌曲'} · {song.get('artist') or '未知歌手'}")
        self.title.setToolTip(f"<qt>{escape(self.title.full_text())}</qt>")
        if not self._ensure_player():
            return
        from toolbox.music_playback import MusicPlaybackError, prepare_playback, release_playback
        self._generation += 1
        generation = self._generation
        self._cancel = threading.Event()
        cancel = self._cancel
        self._loading = True
        self.status.setText("正在准备音频…")
        self._sync()

        def work():
            try:
                result = prepare_playback(
                    song, cancel=cancel,
                    progress=lambda done, total: self.progress_changed.emit(generation, done, total))
                if cancel.is_set():
                    release_playback(result["playback_id"])
                    return {"cancelled": True}
                return {"result": result}
            except MusicPlaybackError as exc:
                return {"error": str(exc)}

        def done(result, err):
            payload = result.get("result") if isinstance(result, dict) else None
            if self._closed or generation != self._generation or cancel.is_set():
                if payload:
                    release_playback(payload["playback_id"])
                return
            self._loading = False
            if err or not isinstance(result, dict):
                self.status.setText("音频准备失败，请重试")
            elif result.get("error"):
                self.status.setText(result["error"])
            elif payload:
                self._load_audio(payload)
            self._sync()

        try:
            run_bg(work, done, owner=self._task_owner)
        except Exception:
            self._loading = False
            self.status.setText("无法开始播放，请重试")
            self._sync()

    def _load_audio(self, payload):
        from toolbox.music_playback import MusicPlaybackError, read_playback, release_playback
        playback_id = payload["playback_id"]
        try:
            content, _mime = read_playback(playback_id)
            self._buffer = QBuffer(self)
            self._buffer.setData(QByteArray(content))
            if not self._buffer.open(QIODevice.ReadOnly):
                raise RuntimeError
            self._preview = bool(payload.get("is_preview"))
            self._ready = True
            self._player.setSourceDevice(self._buffer, QUrl())
            self._player.play()
            self.status.setText("试听片段" if self._preview else "正在播放")
        except MusicPlaybackError as exc:
            self._discard_media()
            self.status.setText(str(exc))
        except Exception:
            self._discard_media()
            self.status.setText("无法加载这首歌曲的音频，请重试")
        finally:
            release_playback(playback_id)

    def _progress(self, generation, done, total):
        if generation == self._generation and self._loading:
            if total > 0:
                self.status.setText(f"正在准备音频 {min(100, done * 100 // total)}%")
            elif done > 0:
                self.status.setText(f"正在准备音频 {done / 1048576:.1f} MB")

    def _toggle(self):
        if self._ready and self._player:
            if self._player.playbackState() == self._player.PlaybackState.PlayingState:
                self._player.pause()
                self.status.setText("已暂停 · 试听片段" if self._preview else "已暂停")
            else:
                self._player.play()
                self.status.setText("试听片段" if self._preview else "正在播放")
        elif self._last_song and not self._loading:
            self.play_song(self._last_song)

    def _sync(self):
        playing = bool(self._player and self._ready and self._player.playbackState()
                       == self._player.PlaybackState.PlayingState)
        self.toggle_btn.setText("暂停" if playing else "播放")
        self.toggle_btn.setIcon(line_icon("pause" if playing else "play",
                                         self.palette().buttonText().color().name(), 16))
        self.stop_btn.setIcon(line_icon("stop", self.palette().buttonText().color().name(), 16))
        self.toggle_btn.setEnabled(not self._loading and self._last_song is not None)
        self.stop_btn.setEnabled(self._loading or self._ready)
        self.slider.setEnabled(bool(self._ready and self._player and self._player.isSeekable()))

    def _position_changed(self, value):
        if not self.slider.isSliderDown():
            self.slider.setValue(value)
        self.position.setText(f"{_time(value)} / {_time(self._duration)}")

    def _duration_changed(self, value):
        self._duration = value
        self.slider.setRange(0, max(0, value))
        self._position_changed(self._player.position())

    def _seek(self):
        if self._ready and self._player.isSeekable():
            self._player.setPosition(self.slider.value())

    def _media_status(self, status):
        if self._player and status == self._player.MediaStatus.EndOfMedia:
            self.status.setText("试听结束" if self._preview else "播放结束")
            self._sync()

    def _media_error(self, *_args):
        self._discard_media()
        self.status.setText("这首歌曲的音频无法播放，请重试")
        self._sync()

    def _discard_media(self):
        self._ready = False
        if self._player:
            with QSignalBlocker(self._player):
                self._player.stop()
                self._player.setSource(QUrl())
        if self._buffer:
            self._buffer.close()
            self._buffer.deleteLater()
            self._buffer = None
        self._duration = 0
        self.slider.setRange(0, 0)
        self.position.setText("0:00 / 0:00")

    def stop(self):
        self._cancel.set()
        self._generation += 1
        self._loading = False
        self._discard_media()
        self.status.setText("已停止")
        self._sync()

    def shutdown(self):
        self._closed = True
        self.stop()

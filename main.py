import json
import locale
import os
import shutil
import sys
from dataclasses import dataclass, asdict
from pathlib import Path
from typing import Dict, List, Optional

# Force a C numeric locale before importing Qt or libmpv.
# Some libmpv builds abort if decimal parsing uses the user's locale.
os.environ.setdefault("LC_NUMERIC", "C")
os.environ.setdefault("LC_ALL", "C")
os.environ.setdefault("LANG", "C")

try:
    locale.setlocale(locale.LC_ALL, "C")
except locale.Error:
    try:
        locale.setlocale(locale.LC_NUMERIC, "C")
    except locale.Error:
        pass

from PySide6 import QtCore, QtGui, QtWidgets

# Requires: pip install PySide6 python-mpv
# Also requires mpv to be installed on the system: https://mpv.io/
#
# What this app does:
# - Opens a video in mpv embedded inside a Qt window
# - Lets you mark/edit frame-accurate labeled intervals
# - Shows current interval start/end frames and keeps them updated
# - Replays current interval from start to end
# - Saves sidecar JSON files with the same base video name in a user-chosen folder
# - Supports save/load/undo/redo via buttons and shortcuts
#
# Suggested shortcuts:
#   O              open video
#   Ctrl+Shift+O   choose output folder
#   Space          play/pause
#   ,              previous frame
#   .              next frame
#   [              set current interval start to current frame
#   ]              set current interval end to current frame
#   Shift+,        start -= 1 frame
#   Shift+.        start += 1 frame
#   Alt+,          end -= 1 frame
#   Alt+.          end += 1 frame
#   R              replay current interval
#   N              new interval at current frame
#   Delete         delete selected interval
#   Ctrl+S         save
#   Ctrl+L         reload
#   Ctrl+Z         undo
#   Ctrl+Y         redo
#
# Notes:
# - Frame stepping is delegated to mpv and is as precise as the underlying file/container allows.
# - Interval pointers are stored as inclusive frame_start and frame_end.

try:
    import mpv
except Exception as e:
    raise SystemExit(
        "python-mpv is required. Install with: pip install python-mpv\n"
        f"Import error: {e}"
    )


DEFAULT_LABELS = [
    "action",
    "dialogue",
    "transition",
    "object",
    "error",
    "other",
]


def load_label_config() -> List[str]:
    candidates = [
        Path.cwd() / "labels.json",
        Path(__file__).resolve().parent / "labels.json",
    ]
    for path in candidates:
        if not path.exists():
            continue
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, list):
                labels = [str(x).strip() for x in data if str(x).strip()]
            elif isinstance(data, dict):
                raw = data.get("labels", [])
                labels = [str(x).strip() for x in raw if str(x).strip()]
            else:
                labels = []
            if labels:
                return labels
        except Exception:
            pass
    return DEFAULT_LABELS.copy()


def clamp(value: int, low: int, high: int) -> int:
    return max(low, min(high, value))


@dataclass
class Interval:
    label: str
    frame_start: int
    frame_end: int
    note: str = ""


class HistoryManager:
    def __init__(self):
        self._undo_stack: List[List[Dict]] = []
        self._redo_stack: List[List[Dict]] = []

    def snapshot(self, intervals: List[Interval]) -> None:
        state = [asdict(i) for i in intervals]
        self._undo_stack.append(state)
        self._redo_stack.clear()

    def can_undo(self) -> bool:
        return len(self._undo_stack) > 0

    def can_redo(self) -> bool:
        return len(self._redo_stack) > 0

    def undo(self, current: List[Interval]) -> Optional[List[Interval]]:
        if not self._undo_stack:
            return None
        self._redo_stack.append([asdict(i) for i in current])
        state = self._undo_stack.pop()
        return [Interval(**x) for x in state]

    def redo(self, current: List[Interval]) -> Optional[List[Interval]]:
        if not self._redo_stack:
            return None
        self._undo_stack.append([asdict(i) for i in current])
        state = self._redo_stack.pop()
        return [Interval(**x) for x in state]


def probe_video_metadata(path: Path) -> Dict[str, float]:
    result = {"fps": 25.0, "duration": 0.0, "frame_count": 0}
    try:
        import cv2  # type: ignore
        cap = cv2.VideoCapture(str(path))
        if cap.isOpened():
            fps = float(cap.get(cv2.CAP_PROP_FPS) or 0.0)
            frame_count = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
            duration = float(frame_count / fps) if fps > 0 and frame_count > 0 else 0.0
            cap.release()
            if fps > 0:
                print("detected fps:", fps)
                result["fps"] = fps
            if frame_count > 0:
                result["frame_count"] = frame_count
            if duration > 0:
                result["duration"] = duration
    except Exception as e:
        print("probe failed:", e)
    print("probe result:", result)
    return result


class ClickSeekSlider(QtWidgets.QSlider):
    clickedValue = QtCore.Signal(int)

    def mousePressEvent(self, event: QtGui.QMouseEvent) -> None:
        if event.button() == QtCore.Qt.LeftButton:
            value = self._pixel_to_value(event.position().x())
            self.setValue(value)
            self.clickedValue.emit(value)
            event.accept()
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event: QtGui.QMouseEvent) -> None:
        if event.buttons() & QtCore.Qt.LeftButton:
            value = self._pixel_to_value(event.position().x())
            self.setValue(value)
            self.sliderMoved.emit(value)
            event.accept()
        super().mouseMoveEvent(event)

    def _pixel_to_value(self, x: float) -> int:
        minimum = self.minimum()
        maximum = self.maximum()
        if maximum <= minimum:
            return minimum
        ratio = x / max(1.0, float(self.width()))
        ratio = max(0.0, min(1.0, ratio))
        return int(round(minimum + ratio * (maximum - minimum)))


class MpvVideoWidget(QtWidgets.QFrame):
    position_changed = QtCore.Signal(float)
    pause_changed = QtCore.Signal(bool)
    file_loaded = QtCore.Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFrameShape(QtWidgets.QFrame.StyledPanel)
        self.setStyleSheet("background: black;")
        self.player: Optional[mpv.MPV] = None
        self.init_error: Optional[str] = None
        self._last_time_pos: float = 0.0
        self._poll_timer = QtCore.QTimer(self)
        self._poll_timer.setInterval(50)
        self._poll_timer.timeout.connect(self._poll_position)
        self._build_player()
        self._poll_timer.start()

    def _build_player(self) -> None:
        kwargs = {
            "wid": str(int(self.winId())),
            "input_default_bindings": False,
            "input_vo_keyboard": False,
            "osc": False,
            "keep_open": True,
            "pause": True,
            "hr_seek": "yes",
            "video_sync": "display-resample",
            "audio_display": "no",
        }
        try:
            self.player = mpv.MPV(**kwargs)
            self.player.observe_property("time-pos", self._on_time_pos)
            self.player.observe_property("pause", self._on_pause)
            self.player.observe_property("eof-reached", self._on_eof)
            try:
                self.player.observe_property("core-idle", self._noop)
            except Exception:
                pass
            self.player.register_event_callback(self._handle_event)
        except Exception as e:
            self.init_error = str(e)
            self.player = None

    def _noop(self, *args, **kwargs):
        pass

    def _handle_event(self, event):
        try:
            if event and getattr(event, "event_id", None) == mpv.MpvEventID.FILE_LOADED:
                self.file_loaded.emit()
        except Exception:
            pass

    def _on_time_pos(self, _name, value):
        if value is not None:
            self._last_time_pos = float(value)
            self.position_changed.emit(self._last_time_pos)

    def _on_pause(self, _name, value):
        if value is not None:
            self.pause_changed.emit(bool(value))

    def _on_eof(self, _name, value):
        pass

    def load(self, path: str) -> None:
        if self.player is None:
            raise RuntimeError(self.init_error or "mpv failed to initialize")
        self._last_time_pos = 0.0
        self.player.command("loadfile", path, "replace")

    def play(self) -> None:
        if self.player is not None:
            self.player.pause = False

    def pause(self) -> None:
        if self.player is not None:
            self.player.pause = True

    def play_pause(self) -> None:
        if self.player is not None:
            self.player.pause = not bool(self.player.pause)

    def seek_seconds(self, seconds: float, mode: str = "absolute+exact") -> None:
        if self.player is not None:
            self._last_time_pos = max(0.0, float(seconds))
            self.player.command("seek", float(seconds), mode)
            self.position_changed.emit(self._last_time_pos)

    def frame_step(self) -> None:
        if self.player is not None:
            self.player.command("frame-step")
            QtCore.QTimer.singleShot(10, self._poll_position)

    def frame_back_step(self) -> None:
        if self.player is not None:
            self.player.command("frame-back-step")
            QtCore.QTimer.singleShot(10, self._poll_position)

    def set_speed(self, speed: float) -> None:
        if self.player is not None:
            self.player.speed = speed

    def get_property(self, name: str, default=None):
        if self.player is None:
            return default
        try:
            value = self.player.property(name)
            return default if value is None else value
        except Exception:
            return default

    def current_time(self) -> float:
        return float(self._last_time_pos)

    def duration(self) -> float:
        value = self.get_property("duration", None)
        if value is None:
            value = self.get_property("length", 0.0)
        return float(value or 0.0)

    def fps(self) -> float | None:
        for prop in ("container-fps", "estimated-vf-fps", "fps", "container-fps-override"):
            value = self.get_property(prop, None)
            if value:
                return float(value)
        return None

    def _poll_position(self) -> None:
        if self.player is None:
            return
        for name in ("playback-time", "time-pos"):
            value = self.get_property(name, None)
            if value is not None:
                value = float(value)
                if abs(value - self._last_time_pos) > 1e-6:
                    self._last_time_pos = value
                    self.position_changed.emit(self._last_time_pos)
                return

    def is_paused(self) -> bool:
        return bool(self.player.pause) if self.player is not None else True

    def stop_ab_loop(self) -> None:
        if self.player is not None:
            self.player.ab_loop_a = "no"
            self.player.ab_loop_b = "no"

    def set_ab_loop(self, start_sec: float, end_sec: float) -> None:
        if self.player is not None:
            self.player.ab_loop_a = start_sec
            self.player.ab_loop_b = end_sec


class TimelineWidget(QtWidgets.QWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setMinimumHeight(70)
        self.total_frames = 1
        self.current_frame = 0
        self.intervals: List[Interval] = []
        self.selected_index = -1

    def set_data(self, total_frames: int, current_frame: int, intervals: List[Interval], selected_index: int) -> None:
        self.total_frames = max(1, total_frames)
        self.current_frame = max(0, min(current_frame, self.total_frames - 1))
        self.intervals = intervals
        self.selected_index = selected_index
        self.update()

    def _track_rect(self) -> QtCore.QRectF:
        return QtCore.QRectF(12, 24, max(50, self.width() - 24), 20)

    def paintEvent(self, event: QtGui.QPaintEvent) -> None:
        painter = QtGui.QPainter(self)
        painter.setRenderHint(QtGui.QPainter.Antialiasing, True)

        track = self._track_rect()
        painter.setPen(QtCore.Qt.NoPen)
        painter.setBrush(QtGui.QColor(70, 70, 70))
        painter.drawRoundedRect(track, 6, 6)

        for idx, interval in enumerate(self.intervals):
            denom = max(1, self.total_frames - 1)
            start_x = track.left() + (interval.frame_start / denom) * track.width()
            end_x = track.left() + ((interval.frame_end + 1) / denom) * track.width()
            rect = QtCore.QRectF(start_x, track.top() + 2, max(2, end_x - start_x), track.height() - 4)
            color = QtGui.QColor(80, 180, 255, 180) if idx != self.selected_index else QtGui.QColor(255, 180, 60, 220)
            painter.setBrush(color)
            painter.drawRoundedRect(rect, 4, 4)

        x = track.left() + (self.current_frame / max(1, self.total_frames - 1)) * track.width()
        painter.setPen(QtGui.QPen(QtGui.QColor(255, 80, 80), 2))
        painter.drawLine(QtCore.QPointF(x, track.top() - 6), QtCore.QPointF(x, track.bottom() + 6))

        painter.setPen(QtGui.QColor(220, 220, 220))
        painter.drawText(QtCore.QRectF(12, 0, 120, 20), QtCore.Qt.AlignLeft | QtCore.Qt.AlignVCenter, "0")
        painter.drawText(QtCore.QRectF(self.width() - 132, 0, 120, 20), QtCore.Qt.AlignRight | QtCore.Qt.AlignVCenter, str(max(0, self.total_frames - 1)))

def set_error(widget: QtWidgets.QSpinBox, has_error: bool):
    edit = widget.lineEdit()
    pal = edit.palette()
    if has_error:
        # pal.setColor(QtGui.QPalette.Base, QtGui.QColor("#fff0f0"))
        pal.setColor(QtGui.QPalette.Text, QtGui.QColor("#9f0000"))
    else:
        pal = QtWidgets.QApplication.palette(edit)
    edit.setPalette(pal)

class MainWindow(QtWidgets.QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("Video Interval Labeler")
        self.resize(1400, 900)

        self.video_path: Optional[Path] = None
        self.output_dir: Optional[Path] = None
        self.intervals: List[Interval] = []
        self.selected_index: int = -1
        self.history = HistoryManager()
        self.labels = load_label_config()
        self._cached_fps: float | None = None
        self._cached_duration: float = 0.0
        self._cached_total_frames: int | None = None
        self.replay_timer = QtCore.QTimer(self)
        self.replay_timer.setInterval(15)
        self.replay_timer.timeout.connect(self._poll_replay_end)
        self._updating_slider = False

        self._build_ui()
        self._bind_shortcuts()

    def _build_ui(self) -> None:
        central = QtWidgets.QWidget()
        self.setCentralWidget(central)
        root = QtWidgets.QHBoxLayout(central)

        left = QtWidgets.QVBoxLayout()
        right = QtWidgets.QVBoxLayout()
        root.addLayout(left, stretch=3)
        root.addLayout(right, stretch=2)

        self.video = MpvVideoWidget()
        self.video.file_loaded.connect(self.on_file_loaded)
        self.video.position_changed.connect(self.on_position_changed)
        left.addWidget(self.video, stretch=1)

        self.timeline = TimelineWidget()
        self.timeline.setToolTip("Colored blocks are labeled intervals.")
        left.addWidget(self.timeline)

        self.seek_slider = ClickSeekSlider(QtCore.Qt.Horizontal)
        self.seek_slider.setRange(0, 0)
        self.seek_slider.setTracking(True)
        self.seek_slider.setToolTip("Drag to seek through the video")
        left.addWidget(self.seek_slider)

        if self.video.player is None:
            self.show_error(
                "mpv failed to initialize."
                "This is often a system libmpv/mpv locale or compatibility issue."
                f"Details: {self.video.init_error or 'unknown error'}"
            )

        controls = QtWidgets.QGridLayout()
        left.addLayout(controls)

        self.btn_open = QtWidgets.QPushButton("Open Video")
        self.btn_output = QtWidgets.QPushButton("Choose Output Folder")
        self.btn_play = QtWidgets.QPushButton("Play/Pause")
        self.btn_prev = QtWidgets.QPushButton("Prev Frame")
        self.btn_next = QtWidgets.QPushButton("Next Frame")
        self.btn_replay = QtWidgets.QPushButton("Replay Interval")
        self.btn_stop_loop = QtWidgets.QPushButton("Stop Loop")

        controls.addWidget(self.btn_open, 0, 0)
        controls.addWidget(self.btn_output, 0, 1)
        controls.addWidget(self.btn_play, 0, 2)
        controls.addWidget(self.btn_prev, 1, 0)
        controls.addWidget(self.btn_next, 1, 1)
        controls.addWidget(self.btn_replay, 1, 2)
        controls.addWidget(self.btn_stop_loop, 1, 3)

        info_box = QtWidgets.QGroupBox("Playback / Frame Info")
        info_layout = QtWidgets.QFormLayout(info_box)
        left.addWidget(info_box)

        self.lbl_video = QtWidgets.QLabel("—")
        self.lbl_output = QtWidgets.QLabel("—")
        self.lbl_fps = QtWidgets.QLabel("—")
        self.lbl_current_frame = QtWidgets.QLabel("0")
        self.lbl_current_time = QtWidgets.QLabel("0.000 s")
        self.lbl_total_frames = QtWidgets.QLabel("—")
        info_layout.addRow("Video:", self.lbl_video)
        info_layout.addRow("Output folder:", self.lbl_output)
        info_layout.addRow("FPS:", self.lbl_fps)
        info_layout.addRow("Current frame:", self.lbl_current_frame)
        info_layout.addRow("Current time:", self.lbl_current_time)
        info_layout.addRow("Estimated total frames:", self.lbl_total_frames)

        interval_box = QtWidgets.QGroupBox("Current Interval")
        interval_layout = QtWidgets.QGridLayout(interval_box)
        right.addWidget(interval_box)

        self.combo_label = QtWidgets.QComboBox()
        self.combo_label.addItems(self.labels)
        self.edit_note = QtWidgets.QLineEdit()
        self.spin_start = QtWidgets.QSpinBox()
        self.spin_end = QtWidgets.QSpinBox()
        self.spin_start.setMaximum(10**9)
        self.spin_end.setMaximum(10**9)

        self.btn_new = QtWidgets.QPushButton("New Interval")
        self.btn_set_start = QtWidgets.QPushButton("Set Start = Current Frame")
        self.btn_set_end = QtWidgets.QPushButton("Set End = Current Frame")
        self.btn_start_minus = QtWidgets.QPushButton("Start -1")
        self.btn_start_plus = QtWidgets.QPushButton("Start +1")
        self.btn_end_minus = QtWidgets.QPushButton("End -1")
        self.btn_end_plus = QtWidgets.QPushButton("End +1")
        self.btn_delete = QtWidgets.QPushButton("Delete Interval")
        self.btn_apply = QtWidgets.QPushButton("Apply Metadata")

        interval_layout.addWidget(QtWidgets.QLabel("Label"), 0, 0)
        interval_layout.addWidget(self.combo_label, 0, 1, 1, 3)
        interval_layout.addWidget(QtWidgets.QLabel("Note"), 1, 0)
        interval_layout.addWidget(self.edit_note, 1, 1, 1, 3)
        interval_layout.addWidget(QtWidgets.QLabel("Start frame"), 2, 0)
        interval_layout.addWidget(self.spin_start, 2, 1)
        interval_layout.addWidget(QtWidgets.QLabel("End frame"), 2, 2)
        interval_layout.addWidget(self.spin_end, 2, 3)
        interval_layout.addWidget(self.btn_set_start, 3, 0, 1, 2)
        interval_layout.addWidget(self.btn_set_end, 3, 2, 1, 2)
        interval_layout.addWidget(self.btn_start_minus, 4, 0)
        interval_layout.addWidget(self.btn_start_plus, 4, 1)
        interval_layout.addWidget(self.btn_end_minus, 4, 2)
        interval_layout.addWidget(self.btn_end_plus, 4, 3)
        interval_layout.addWidget(self.btn_new, 5, 0, 1, 2)
        interval_layout.addWidget(self.btn_delete, 5, 2, 1, 2)
        interval_layout.addWidget(self.btn_apply, 6, 0, 1, 4)

        files_box = QtWidgets.QGroupBox("Intervals")
        files_layout = QtWidgets.QVBoxLayout(files_box)
        right.addWidget(files_box, stretch=1)

        self.table = QtWidgets.QTableWidget(0, 4)
        self.table.setHorizontalHeaderLabels(["Label", "Start", "End", "Note"])
        self.table.horizontalHeader().setSectionResizeMode(QtWidgets.QHeaderView.Stretch)
        self.table.setSelectionBehavior(QtWidgets.QAbstractItemView.SelectRows)
        self.table.setSelectionMode(QtWidgets.QAbstractItemView.SingleSelection)
        self.table.setEditTriggers(QtWidgets.QAbstractItemView.NoEditTriggers)
        files_layout.addWidget(self.table)

        bottom_buttons = QtWidgets.QHBoxLayout()
        right.addLayout(bottom_buttons)
        self.btn_save = QtWidgets.QPushButton("Save")
        self.btn_load = QtWidgets.QPushButton("Reload")
        self.btn_undo = QtWidgets.QPushButton("Undo")
        self.btn_redo = QtWidgets.QPushButton("Redo")
        bottom_buttons.addWidget(self.btn_save)
        bottom_buttons.addWidget(self.btn_load)
        bottom_buttons.addWidget(self.btn_undo)
        bottom_buttons.addWidget(self.btn_redo)

        self.status = self.statusBar()
        self.status.showMessage("Ready")

        self.btn_open.clicked.connect(self.open_video)
        self.seek_slider.clickedValue.connect(self.seek_to_frame)
        self.seek_slider.sliderPressed.connect(self.on_slider_pressed)
        self.seek_slider.sliderMoved.connect(self.on_slider_moved)
        self.seek_slider.sliderReleased.connect(self.on_slider_released)
        self.btn_output.clicked.connect(self.choose_output_dir)
        self.btn_play.clicked.connect(self.video.play_pause)
        self.btn_prev.clicked.connect(self.prev_frame)
        self.btn_next.clicked.connect(self.next_frame)
        self.btn_replay.clicked.connect(self.replay_current_interval)
        self.btn_stop_loop.clicked.connect(self.stop_replay)
        self.btn_new.clicked.connect(self.new_interval)
        self.btn_set_start.clicked.connect(self.set_start_to_current)
        self.btn_set_end.clicked.connect(self.set_end_to_current)
        self.btn_start_minus.clicked.connect(lambda: self.adjust_boundary("start", -1))
        self.btn_start_plus.clicked.connect(lambda: self.adjust_boundary("start", +1))
        self.btn_end_minus.clicked.connect(lambda: self.adjust_boundary("end", -1))
        self.btn_end_plus.clicked.connect(lambda: self.adjust_boundary("end", +1))
        self.btn_delete.clicked.connect(self.delete_current_interval)
        self.btn_apply.clicked.connect(self.apply_interval_metadata)
        self.btn_save.clicked.connect(self.save_json)
        self.btn_load.clicked.connect(self.load_json)
        self.btn_undo.clicked.connect(self.undo)
        self.btn_redo.clicked.connect(self.redo)
        self.table.itemSelectionChanged.connect(self.on_table_selection_changed)
        self.spin_start.valueChanged.connect(self.on_spin_changed)
        self.spin_end.valueChanged.connect(self.on_spin_changed)

    def _bind_shortcuts(self) -> None:
        def shortcut(seq, fn):
            QtGui.QShortcut(QtGui.QKeySequence(seq), self, activated=fn)

        shortcut("O", self.open_video)
        shortcut("Ctrl+Shift+O", self.choose_output_dir)
        shortcut("Space", self.video.play_pause)
        shortcut(",", self.prev_frame)
        shortcut(".", self.next_frame)
        shortcut("[", self.set_start_to_current)
        shortcut("]", self.set_end_to_current)
        shortcut("Shift+<", lambda: self.adjust_boundary("start", -1))
        shortcut("Shift+>", lambda: self.adjust_boundary("start", +1))
        shortcut("Alt+,", lambda: self.adjust_boundary("end", -1))
        shortcut("Alt+.", lambda: self.adjust_boundary("end", +1))
        shortcut("R", self.replay_current_interval)
        shortcut("N", self.new_interval)
        shortcut("Delete", self.delete_current_interval)
        shortcut("Ctrl+S", self.save_json)
        shortcut("Ctrl+L", self.load_json)
        shortcut("Ctrl+Z", self.undo)
        shortcut("Ctrl+Y", self.redo)

    def show_error(self, text: str) -> None:
        QtWidgets.QMessageBox.critical(self, "Error", text)

    def current_fps(self) -> float:
        fps = self.video.fps()
        if fps and fps > 0:
            self._cached_fps = float(fps)
        return self._cached_fps if self._cached_fps > 0 else 25.0

    def current_frame(self) -> int:
        return int(round(self.video.current_time() * self.current_fps()))

    def frame_to_seconds(self, frame: int) -> float:
        fps = self.current_fps()
        return frame / fps if fps > 0 else 0.0

    def total_frames(self) -> int:
        if self._cached_total_frames:
            return self._cached_total_frames
        duration = self.video.duration()
        fps = self.current_fps()
        if duration and duration > 0:
            self._cached_duration = float(duration)
        if self._cached_duration > 0 and fps > 0:
            self._cached_total_frames = max(1, int(round(self._cached_duration * fps)))
        return self._cached_total_frames if self._cached_total_frames > 0 else 1

    def refresh_media_info(self) -> None:
        self.lbl_fps.setText(f"{self.current_fps():.6f}")
        self.lbl_total_frames.setText(str(self.total_frames()))

    def json_path(self) -> Optional[Path]:
        if not self.video_path or not self.output_dir:
            return None
        return self.output_dir / f"{self.video_path.stem}.json"

    def backup_path(self) -> Optional[Path]:
        p = self.json_path()
        return p.with_suffix(".json.bak") if p else None

    def open_video(self) -> None:
        path, _ = QtWidgets.QFileDialog.getOpenFileName(
            self,
            "Open video",
            "",
            "Video Files (*.mp4 *.mkv *.avi *.mov *.webm *.m4v);;All Files (*)",
        )
        if not path:
            return
        self.video_path = Path(path)
        self.lbl_video.setText(str(self.video_path))
        probed = probe_video_metadata(self.video_path)
        if probed.get("fps", 0) > 0:
            self._cached_fps = float(probed["fps"])
        if probed.get("duration", 0) > 0:
            self._cached_duration = float(probed["duration"])
        if probed.get("frame_count", 0) > 0:
            self._cached_total_frames = int(probed["frame_count"])
        try:
            self.video.load(path)
        except Exception as e:
            self.show_error(f"Failed to load video through mpv: {e}")
            return
        self.status.showMessage(f"Loaded video: {self.video_path.name}")
        if self.output_dir is None:
            self.output_dir = self.video_path.parent / "labels"
            self.output_dir.mkdir(parents=True, exist_ok=True)
            self.lbl_output.setText(str(self.output_dir))

    def choose_output_dir(self) -> None:
        path = QtWidgets.QFileDialog.getExistingDirectory(self, "Choose output folder")
        if not path:
            return
        self.output_dir = Path(path)
        self.output_dir.mkdir(parents=True, exist_ok=True)
        self.lbl_output.setText(str(self.output_dir))
        self.status.showMessage(f"Output folder: {self.output_dir}")

    def on_file_loaded(self) -> None:
        self.video._poll_position()
        self.refresh_media_info()
        QtCore.QTimer.singleShot(150, self.refresh_media_info)
        QtCore.QTimer.singleShot(500, self.refresh_media_info)
        QtCore.QTimer.singleShot(1200, self.refresh_media_info)
        self.load_json(silent=True)
        self.refresh_timeline()

    def on_position_changed(self, pos_sec: float) -> None:
        frame = int(round(pos_sec * self.current_fps()))
        self.lbl_current_frame.setText(str(frame))
        self.lbl_current_time.setText(f"{pos_sec:.3f} s")
        self.refresh_media_info()
        self.refresh_timeline()

    def on_slider_pressed(self) -> None:
        self.video.pause()

    def on_slider_moved(self, value: int) -> None:
        self.lbl_current_frame.setText(str(value))
        self.lbl_current_time.setText(f"{self.frame_to_seconds(value):.3f} s")
        self.seek_to_frame(value)

    def on_slider_released(self) -> None:
        self.seek_to_frame(self.seek_slider.value())

    def new_interval(self) -> None:
        self.video._poll_position()
        current = self.current_frame()
        self.history.snapshot(self.intervals)
        label = self.combo_label.currentText()
        interval = Interval(label=label, frame_start=current, frame_end=current)
        self.intervals.append(interval)
        self.selected_index = len(self.intervals) - 1
        self.refresh_table()
        self.load_interval_into_editor()
        self.status.showMessage("Created new interval")

    def selected_interval(self) -> Optional[Interval]:
        if 0 <= self.selected_index < len(self.intervals):
            return self.intervals[self.selected_index]
        return None

    def on_table_selection_changed(self) -> None:
        rows = self.table.selectionModel().selectedRows()
        if not rows:
            return
        self.selected_index = rows[0].row()
        self.load_interval_into_editor()

    def load_interval_into_editor(self) -> None:
        interval = self.selected_interval()
        if not interval:
            return
        self.combo_label.setCurrentText(interval.label)
        self.edit_note.setText(interval.note)
        blocker1 = QtCore.QSignalBlocker(self.spin_start)
        blocker2 = QtCore.QSignalBlocker(self.spin_end)
        self.spin_start.setValue(interval.frame_start)
        self.spin_end.setValue(interval.frame_end)
        del blocker1, blocker2

    def refresh_table(self) -> None:
        self.table.setRowCount(len(self.intervals))
        for r, interval in enumerate(self.intervals):
            vals = [interval.label, str(interval.frame_start), str(interval.frame_end), interval.note]
            for c, value in enumerate(vals):
                self.table.setItem(r, c, QtWidgets.QTableWidgetItem(value))
        if 0 <= self.selected_index < len(self.intervals):
            self.table.selectRow(self.selected_index)
        self.refresh_timeline()

    def refresh_timeline(self) -> None:
        total = max(1, self.total_frames())
        current = self.current_frame()
        self.timeline.set_data(
            total_frames=total,
            current_frame=current,
            intervals=self.intervals,
            selected_index=self.selected_index,
        )
        self._updating_slider = True
        self.seek_slider.setEnabled(total > 1)
        self.seek_slider.setRange(0, max(0, total - 1))
        self.seek_slider.setValue(max(0, min(current, total - 1)))
        self._updating_slider = False

    def seek_to_frame(self, frame: int) -> None:
        if self._updating_slider:
            return
        total = self.total_frames()
        if total <= 1:
            return
        frame = max(0, min(frame, total - 1))
        self.video.pause()
        self.video.seek_seconds(self.frame_to_seconds(frame), mode="absolute+exact")
        self.lbl_current_frame.setText(str(frame))
        self.lbl_current_time.setText(f"{self.frame_to_seconds(frame):.3f} s")
        QtCore.QTimer.singleShot(20, self.video._poll_position)
        QtCore.QTimer.singleShot(40, self.refresh_timeline)

    def on_spin_changed(self) -> None:
        interval = self.selected_interval()
        if not interval:
            return
        start = self.spin_start.value()
        end = self.spin_end.value()

        bad = start > end

        set_error(self.spin_start, bad)
        set_error(self.spin_end, bad)

        if not bad:
            interval.frame_start = start
            interval.frame_end = end
            self.refresh_table()

    def apply_interval_metadata(self) -> None:
        interval = self.selected_interval()
        if not interval:
            return
        self.history.snapshot(self.intervals)
        interval.label = self.combo_label.currentText()
        interval.note = self.edit_note.text().strip()
        interval.frame_start = self.spin_start.value()
        interval.frame_end = self.spin_end.value()
        if interval.frame_start > interval.frame_end:
            interval.frame_end = interval.frame_start
            self.spin_end.setValue(interval.frame_end)
        self.refresh_table()
        self.status.showMessage("Interval updated")

    def set_start_to_current(self) -> None:
        interval = self.selected_interval()
        if not interval:
            self.new_interval()
            interval = self.selected_interval()
        self.video._poll_position()
        self.history.snapshot(self.intervals)
        current = self.current_frame()
        interval.frame_start = min(current, interval.frame_end)
        self.load_interval_into_editor()
        self.refresh_table()

    def set_end_to_current(self) -> None:
        interval = self.selected_interval()
        if not interval:
            self.new_interval()
            interval = self.selected_interval()
        self.video._poll_position()
        self.history.snapshot(self.intervals)
        current = self.current_frame()
        interval.frame_end = max(current, interval.frame_start)
        self.load_interval_into_editor()
        self.refresh_table()

    def adjust_boundary(self, which: str, delta: int) -> None:
        interval = self.selected_interval()
        if not interval:
            return
        self.history.snapshot(self.intervals)
        max_frame = max(0, self.total_frames())
        if which == "start":
            interval.frame_start = clamp(interval.frame_start + delta, 0, interval.frame_end)
        else:
            interval.frame_end = clamp(interval.frame_end + delta, interval.frame_start, max_frame)
        self.load_interval_into_editor()
        self.refresh_table()

    def delete_current_interval(self) -> None:
        interval = self.selected_interval()
        if not interval:
            return
        self.history.snapshot(self.intervals)
        del self.intervals[self.selected_index]
        if self.selected_index >= len(self.intervals):
            self.selected_index = len(self.intervals) - 1
        self.refresh_table()
        self.load_interval_into_editor()
        self.status.showMessage("Interval deleted")

    def prev_frame(self) -> None:
        self.video.pause()
        self.video.frame_back_step()

    def next_frame(self) -> None:
        self.video.pause()
        self.video.frame_step()

    def replay_current_interval(self) -> None:
        interval = self.selected_interval()
        if not interval:
            return
        start_sec = self.frame_to_seconds(interval.frame_start)
        end_sec = self.frame_to_seconds(interval.frame_end + 1)
        self.video.pause()
        self.video.seek_seconds(start_sec)
        self.video.set_ab_loop(start_sec, end_sec)
        self.video.play()
        self.replay_timer.start()
        self.status.showMessage("Replaying current interval")

    def _poll_replay_end(self) -> None:
        interval = self.selected_interval()
        if not interval:
            self.stop_replay()
            return
        if self.video.current_time() >= self.frame_to_seconds(interval.frame_end + 1):
            self.video.pause()
            self.video.seek_seconds(self.frame_to_seconds(interval.frame_start))
            self.stop_replay(update_status=False)

    def stop_replay(self, update_status: bool = True) -> None:
        self.replay_timer.stop()
        self.video.stop_ab_loop()
        if update_status:
            self.status.showMessage("Replay stopped")

    def serialize(self) -> Dict:
        return {
            "video_file": self.video_path.name if self.video_path else None,
            "fps": self.current_fps(),
            "intervals": [asdict(i) for i in self.intervals],
        }

    def save_json(self) -> None:
        path = self.json_path()
        if path is None:
            self.show_error("Open a video and choose an output folder first.")
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        backup = self.backup_path()
        if path.exists() and backup is not None:
            shutil.copy2(path, backup)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(self.serialize(), f, indent=2, ensure_ascii=False)
        self.status.showMessage(f"Saved: {path}")

    def load_json(self, silent: bool = False) -> None:
        path = self.json_path()
        if path is None or not path.exists():
            if not silent:
                self.status.showMessage("No JSON label file found for this video")
            self.intervals = []
            self.selected_index = -1
            self.refresh_table()
            return
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            loaded = [Interval(**item) for item in data.get("intervals", [])]
            self.intervals = loaded
            self.selected_index = 0 if loaded else -1
            self.refresh_table()
            self.load_interval_into_editor()
            if not silent:
                self.status.showMessage(f"Reloaded: {path}")
        except Exception as e:
            self.show_error(f"Failed to load JSON: {e}")

    def undo(self) -> None:
        restored = self.history.undo(self.intervals)
        if restored is None:
            self.status.showMessage("Nothing to undo")
            return
        self.intervals = restored
        if self.selected_index >= len(self.intervals):
            self.selected_index = len(self.intervals) - 1
        self.refresh_table()
        self.load_interval_into_editor()
        self.status.showMessage("Undo")

    def redo(self) -> None:
        restored = self.history.redo(self.intervals)
        if restored is None:
            self.status.showMessage("Nothing to redo")
            return
        self.intervals = restored
        if self.selected_index >= len(self.intervals):
            self.selected_index = len(self.intervals) - 1
        self.refresh_table()
        self.load_interval_into_editor()
        self.status.showMessage("Redo")


def main() -> int:
    try:
        locale.setlocale(locale.LC_ALL, "C")
    except locale.Error:
        try:
            locale.setlocale(locale.LC_NUMERIC, "C")
        except locale.Error:
            pass

    app = QtWidgets.QApplication(sys.argv)
    app.setApplicationName("Video Interval Labeler")
    app.setStyleSheet("""
    QSpinBox[error="true"] {
        border: 2px solid red;
        background: #fff0f0;
    }
    """)
    win = MainWindow()
    win.show()
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())


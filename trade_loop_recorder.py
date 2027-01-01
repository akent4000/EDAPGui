"""Lightweight opt-in segmented MP4 video recorder for Elite Dangerous live runs.

Captures only the Elite Dangerous game window in a background thread when
explicitly enabled via the launcher checkbox (or --record-video CLI flag).
Never sends input, never steals focus, and fails softly if capture/codec
fails so recording can never interrupt autopilot safety.

Features:
- Splits recordings into 15-minute MP4 segments (~180-200 MB each at 4 FPS / 1280px)
  so a hard crash can affect at most the final active segment.
- Continuous segment numbering (session_0001.mp4, session_0002.mp4, ...) across
  session resumes and restarts via a persistent sequence counter.
- Rolling storage quota (default 20 GiB): automatically deletes the oldest
  unprotected segments when total recorded video size exceeds the cap.
- Free disk space guard (default 10 GiB): cleanly finalizes the active segment
  and stops recording when free space falls below the threshold.
- Autopilot error preservation: protects the latest segments (default last 2)
  via error_preserved_videos.json so future quota cleanups never delete them.
"""
from __future__ import annotations

from datetime import datetime
import json
import os
from pathlib import Path
import re
import shutil
import threading
import time
from typing import Callable
import uuid

import cv2
import numpy as np

DEFAULT_SEGMENT_DURATION_S = 15.0 * 60.0
DEFAULT_MAX_TOTAL_BYTES = 20 * 1024 * 1024 * 1024
DEFAULT_MIN_FREE_BYTES = 10 * 1024 * 1024 * 1024
DEFAULT_PRESERVE_ON_ERROR_COUNT = 2
DEFAULT_DISK_CHECK_INTERVAL_S = 10.0

_STATE_FILENAME = ".video_recorder_state.json"
_PRESERVED_MANIFEST_FILENAME = "error_preserved_videos.json"

_CYR_TO_LAT = {
    "а": "a", "б": "b", "в": "v", "г": "g", "д": "d", "е": "e", "ё": "e",
    "ж": "zh", "з": "z", "и": "i", "й": "y", "к": "k", "л": "l", "м": "m",
    "н": "n", "о": "o", "п": "p", "р": "r", "с": "s", "т": "t", "у": "u",
    "ф": "f", "х": "kh", "ц": "ts", "ч": "ch", "ш": "sh", "щ": "shch",
    "ъ": "", "ы": "y", "ь": "", "э": "e", "ю": "yu", "я": "ya",
}


def _to_ascii_label(text: str, max_len: int = 110) -> str:
    out: list[str] = []
    for ch in str(text or "").replace("\r", " ").replace("\n", " "):
        low = ch.lower()
        if low in _CYR_TO_LAT:
            rep = _CYR_TO_LAT[low]
            out.append(rep.upper() if ch.isupper() else rep)
        elif 32 <= ord(ch) <= 126:
            out.append(ch)
        else:
            out.append(" ")
    cleaned = " ".join("".join(out).split())
    return cleaned[:max_len]


def _ensure_dpi_awareness() -> None:
    """Ensure Per-Monitor DPI awareness so Win32 client rects match physical MSS pixels."""
    if os.name != "nt":
        return
    try:
        import ctypes
        ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
    except Exception:
        pass


def _extract_window_rect(w) -> tuple[int, int, int, int] | None:
    """Extract (left, top, right, bottom) from game_hud_diagnostic.Window or a dict."""
    if not w:
        return None
    if isinstance(w, dict):
        if not w.get("exists", True) or not w.get("visible", True) or w.get("minimized", False):
            return None
        rect = w.get("client_rect") or w.get("rect")
    else:
        if not getattr(w, "hwnd", 1) or not getattr(w, "visible", True) or getattr(w, "minimized", False):
            return None
        rect = getattr(w, "rect", None) or getattr(w, "client_rect", None)
    if not rect or len(rect) != 4:
        return None
    left, top, right, bottom = (int(v) for v in rect)
    if (right - left) < 64 or (bottom - top) < 64:
        return None
    return left, top, right, bottom


def _default_game_window_grabber():
    """Capture the Elite Dangerous client area as BGR ndarray (read-only, per-thread mss)."""
    import mss
    from game_hud_diagnostic import CaptureError, windows_reader

    _ensure_dpi_awareness()
    sct = mss.mss()

    def _grab() -> np.ndarray | None:
        try:
            w = windows_reader()
        except CaptureError:
            return None
        bounds = _extract_window_rect(w)
        if bounds is None:
            return None
        left, top, right, bottom = bounds
        desktop = sct.monitors[0]
        dl, dt = int(desktop["left"]), int(desktop["top"])
        dr, db = dl + int(desktop["width"]), dt + int(desktop["height"])
        left = max(dl, left)
        top = max(dt, top)
        right = min(dr, right)
        bottom = min(db, bottom)
        width, height = right - left, bottom - top
        if width < 64 or height < 64:
            return None
        shot = sct.grab({"left": left, "top": top, "width": width, "height": height})
        arr = np.asarray(shot, dtype=np.uint8)
        if arr.ndim != 3 or arr.shape[2] < 3:
            return None
        return cv2.cvtColor(arr, cv2.COLOR_BGRA2BGR) if arr.shape[2] == 4 else arr[:, :, :3].copy()

    def _close() -> None:
        try:
            sct.close()
        except Exception:
            pass

    return _grab, _close


def _write_json_atomic(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = json.dumps(payload, indent=2, ensure_ascii=False).encode("utf-8")
    tmp = path.parent / f".{path.name}.{uuid.uuid4().hex}.tmp"
    try:
        with open(tmp, "wb") as fh:
            fh.write(raw)
            fh.flush()
        for attempt in range(5):
            try:
                os.replace(tmp, path)
                break
            except PermissionError:
                if attempt >= 4:
                    raise
                time.sleep(0.02 * (attempt + 1))
    finally:
        try:
            tmp.unlink()
        except FileNotFoundError:
            pass


def _norm_key(path: Path) -> str:
    try:
        return os.path.normcase(str(path.resolve()))
    except Exception:
        return os.path.normcase(str(path))


def _format_gib(num_bytes: int) -> str:
    return f"{num_bytes / (1024 ** 3):.2f} ГБ"


class GameSessionRecorder:
    """Thread-safe segmented background MP4 recorder with quota, free-space guard, and error preservation."""

    def __init__(
        self,
        out_path: Path,
        *,
        fps: float = 4.0,
        max_width: int = 1280,
        segment_duration_s: float = DEFAULT_SEGMENT_DURATION_S,
        max_total_bytes: int = DEFAULT_MAX_TOTAL_BYTES,
        min_free_bytes: int = DEFAULT_MIN_FREE_BYTES,
        preserve_on_error_count: int = DEFAULT_PRESERVE_ON_ERROR_COUNT,
        storage_root: Path | None = None,
        disk_check_interval_s: float = DEFAULT_DISK_CHECK_INTERVAL_S,
        frame_source: Callable[[], np.ndarray | None] | None = None,
        log_cb: Callable[[str], None] | None = None,
        key_log_path: Path | None = None,
        disk_usage_fn: Callable[[Path], object] | None = None,
        monotonic_fn: Callable[[], float] | None = None,
    ):
        self.out_path = Path(out_path)
        self.fps = max(1.0, min(15.0, float(fps)))
        self.max_width = max(320, int(max_width))
        self.segment_duration_s = max(0.05, float(segment_duration_s))
        self.max_total_bytes = max(0, int(max_total_bytes))
        self.min_free_bytes = max(0, int(min_free_bytes))
        self.preserve_on_error_count = max(1, int(preserve_on_error_count))
        self.storage_root = Path(storage_root) if storage_root is not None else None
        self.disk_check_interval_s = max(0.05, float(disk_check_interval_s))
        self._frame_source = frame_source
        self._log_cb = log_cb
        self._key_log_path = Path(key_log_path) if key_log_path is not None else None
        self._disk_usage_fn = disk_usage_fn or shutil.disk_usage
        self._monotonic = monotonic_fn or time.monotonic

        self._base_stem = self.out_path.stem or "session"
        self._base_ext = self.out_path.suffix or ".mp4"
        self._segment_re = re.compile(
            rf"^{re.escape(self._base_stem)}_(\d+)\.(mp4|avi)$",
            re.IGNORECASE,
        )
        self._managed_re = re.compile(
            rf"^{re.escape(self._base_stem)}(?:_(\d+))?\.(mp4|avi)$",
            re.IGNORECASE,
        )

        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._note = "REC"
        self._held_keys: dict[str, str] = {}
        self._recent_keys: list[tuple[float, str]] = []
        self._thread: threading.Thread | None = None
        self._frames = 0
        self._started_mono = 0.0
        self._actual_path: Path | None = None
        self._active_segment_path: Path | None = None
        self._segments: list[Path] = []
        self._deleted_segments: list[Path] = []
        self._preserved_segments: list[Path] = []
        self._stopped_reason: str | None = None
        self._error: str | None = None
        self._grab_errors = 0
        self._last_grab_error: str | None = None
        self._warned_protected_over_quota = False

    def _log(self, msg: str) -> None:
        if self._log_cb:
            try:
                self._log_cb(msg)
            except Exception:
                pass

    def _quota_root(self) -> Path:
        return self.storage_root if self.storage_root is not None else self.out_path.parent

    def _state_file_path(self) -> Path:
        return self._quota_root() / _STATE_FILENAME

    def _segment_path(self, index: int, ext: str | None = None) -> Path:
        return self.out_path.parent / f"{self._base_stem}_{index:04d}{ext or self._base_ext}"

    def _iter_managed_videos(self) -> list[tuple[Path, int, int, int]]:
        """Return [(path, size_bytes, mtime_ns, seg_idx_or_0)] for managed video files."""
        root = self._quota_root()
        if not root.exists():
            return []
        paths_iter = root.rglob("*") if self.storage_root is not None else root.iterdir()
        found: list[tuple[Path, int, int, int]] = []
        for p in paths_iter:
            try:
                if not p.is_file():
                    continue
                m = self._managed_re.match(p.name)
                if not m:
                    continue
                st = p.stat()
                idx = int(m.group(1)) if m.group(1) else 0
                found.append((p, int(st.st_size), int(st.st_mtime_ns), idx))
            except OSError:
                continue
        return found

    def _load_protected_keys(self) -> set[str]:
        protected: set[str] = set()
        if self._active_segment_path is not None:
            protected.add(_norm_key(self._active_segment_path))
        # Always keep the latest N segments of the active session available for error preservation
        for p in self._segments[-self.preserve_on_error_count :]:
            protected.add(_norm_key(p))
        for p in self._preserved_segments:
            protected.add(_norm_key(p))

        root = self._quota_root()
        if not root.exists():
            return protected
        manifests = (
            root.rglob(_PRESERVED_MANIFEST_FILENAME)
            if self.storage_root is not None
            else ([root / _PRESERVED_MANIFEST_FILENAME] if (root / _PRESERVED_MANIFEST_FILENAME).is_file() else [])
        )
        for mf in manifests:
            try:
                raw = json.loads(mf.read_text(encoding="utf-8"))
                files = raw.get("files", [])
                if isinstance(files, list):
                    for fname in files:
                        if isinstance(fname, str) and fname:
                            candidate = Path(fname)
                            if not candidate.is_absolute():
                                candidate = mf.parent / fname
                            protected.add(_norm_key(candidate))
            except Exception:
                continue
        return protected

    def _read_persisted_last_index(self) -> int:
        sp = self._state_file_path()
        try:
            if sp.is_file():
                raw = json.loads(sp.read_text(encoding="utf-8"))
                val = raw.get("last_segment_index", 0)
                if isinstance(val, int) and val > 0:
                    return val
        except Exception:
            pass
        return 0

    def _persist_last_index(self, idx: int) -> None:
        sp = self._state_file_path()
        try:
            cur = self._read_persisted_last_index()
            if idx > cur:
                _write_json_atomic(sp, {"last_segment_index": int(idx)})
        except Exception:
            pass

    def _allocate_next_segment_index(self) -> int:
        max_idx = self._read_persisted_last_index()
        scan_dirs = [self.out_path.parent]
        if self.storage_root is not None and self.storage_root != self.out_path.parent:
            scan_dirs.append(self.storage_root)
        for d in scan_dirs:
            if not d.exists():
                continue
            entries = d.rglob("*") if (self.storage_root is not None and d == self.storage_root) else d.iterdir()
            for p in entries:
                try:
                    if not p.is_file():
                        continue
                    m = self._segment_re.match(p.name)
                    if m:
                        max_idx = max(max_idx, int(m.group(1)))
                except OSError:
                    continue
        next_idx = max_idx + 1
        self._persist_last_index(next_idx)
        return next_idx

    def _prune_old_segments(self) -> list[Path]:
        """Delete oldest unprotected video segments until total size <= max_total_bytes."""
        if self.max_total_bytes <= 0:
            return []
        entries = self._iter_managed_videos()
        total = sum(sz for _, sz, _, _ in entries)
        if total <= self.max_total_bytes:
            return []

        protected = self._load_protected_keys()
        candidates = [e for e in entries if _norm_key(e[0]) not in protected]
        # Oldest first by mtime, then lowest segment index, then path
        candidates.sort(key=lambda e: (e[2], e[3], str(e[0])))

        deleted: list[Path] = []
        for path, sz, _, _ in candidates:
            if total <= self.max_total_bytes:
                break
            try:
                path.unlink()
                total -= sz
                deleted.append(path)
                self._deleted_segments.append(path)
                self._log(
                    f"[REC] Лимит {_format_gib(self.max_total_bytes)}: удалён старый фрагмент "
                    f"{path.name} ({sz / (1024 * 1024):.1f} МБ)"
                )
            except OSError:
                continue

        if total > self.max_total_bytes and not self._warned_protected_over_quota:
            self._warned_protected_over_quota = True
            self._log(
                f"[REC] Предупреждение: защищённые фрагменты ошибок занимают {_format_gib(total)} "
                f"(лимит {_format_gib(self.max_total_bytes)}); они не удаляются автоматически."
            )
        return deleted

    def _free_disk_bytes(self) -> int | None:
        try:
            target = self.out_path.parent
            target.mkdir(parents=True, exist_ok=True)
            usage = self._disk_usage_fn(target)
            free = getattr(usage, "free", None)
            if free is None and isinstance(usage, (tuple, list)) and len(usage) >= 3:
                free = usage[2]
            return int(free) if free is not None else None
        except Exception:
            return None

    def _check_storage_before_write(self) -> bool:
        """Enforce 20 GB rolling quota first, then verify >= 10 GB free disk space."""
        self._prune_old_segments()
        if self.min_free_bytes <= 0:
            return True
        free = self._free_disk_bytes()
        if free is not None and free < self.min_free_bytes:
            self._stopped_reason = "low_disk_space"
            self._log(
                f"[REC] Остановка записи: свободно {_format_gib(free)} "
                f"(< минимума {_format_gib(self.min_free_bytes)})"
            )
            return False
        return True

    def preserve_on_error(self, *, reason: str = "", count: int | None = None) -> list[Path]:
        """Protect the last N recorded segments from future 20 GB automatic rotation cleanup."""
        keep_n = max(1, int(count if count is not None else self.preserve_on_error_count))
        candidates: list[Path] = []
        seen: set[str] = set()
        for p in self._segments:
            if p.is_file() and p.stat().st_size > 0:
                k = _norm_key(p)
                if k not in seen:
                    seen.add(k)
                    candidates.append(p)
        # If this resumed session produced fewer than keep_n segments, also look at prior segments in run_dir
        if len(candidates) < keep_n and self.out_path.parent.is_dir():
            extras: list[tuple[int, int, Path]] = []
            for p in self.out_path.parent.iterdir():
                try:
                    if not p.is_file() or p.stat().st_size <= 0:
                        continue
                    m = self._managed_re.match(p.name)
                    if not m:
                        continue
                    k = _norm_key(p)
                    if k in seen:
                        continue
                    idx = int(m.group(1)) if m.group(1) else 0
                    extras.append((int(p.stat().st_mtime_ns), idx, p))
                except OSError:
                    continue
            extras.sort(key=lambda t: (t[0], t[1]))
            candidates = [p for _, _, p in extras] + candidates

        chosen = candidates[-keep_n:]
        if not chosen:
            return []

        manifest_path = self.out_path.parent / _PRESERVED_MANIFEST_FILENAME
        existing_files: list[str] = []
        if manifest_path.is_file():
            try:
                old = json.loads(manifest_path.read_text(encoding="utf-8"))
                if isinstance(old.get("files"), list):
                    existing_files = [str(x) for x in old["files"] if isinstance(x, str)]
            except Exception:
                existing_files = []

        merged = list(existing_files)
        for p in chosen:
            rel = p.name if p.parent == self.out_path.parent else str(p)
            if rel not in merged:
                merged.append(rel)

        payload = {
            "preserved_at": datetime.now().isoformat(timespec="seconds"),
            "reason": str(reason or "autopilot_error"),
            "files": merged,
        }
        try:
            _write_json_atomic(manifest_path, payload)
        except Exception:
            pass

        self._preserved_segments = list(chosen)
        names = ", ".join(p.name for p in chosen)
        self._log(f"[REC] Сохранены и защищены последние фрагменты при ошибке автопилота: {names}")
        return list(chosen)

    def set_note(self, text: str) -> None:
        label = _to_ascii_label(text)
        if label:
            with self._lock:
                self._note = label

    @staticmethod
    def _format_key_tag(binding: str, key_name: str, hold=None, repeat: int = 1) -> str:
        short_bind = str(binding or "").replace("Button", "")
        short_key = str(key_name or "").replace("Key_", "")
        base = f"{short_bind}[{short_key}]" if (short_bind and short_key and short_key != "Key not found") else (short_bind or short_key or "?")
        parts = [base]
        if isinstance(repeat, int) and repeat > 1:
            parts.append(f"x{repeat}")
        if isinstance(hold, (int, float)) and hold > 0.15:
            parts.append(f"({hold:.1f}s)")
        return _to_ascii_label("".join(parts), max_len=36)

    def record_key_event(
        self,
        action: str,
        binding: str,
        key_name: str = "",
        hold=None,
        repeat: int = 1,
    ) -> None:
        """Record a live keypress/hold/release for the video HUD overlay and optional keys.log."""
        now_m = time.monotonic()
        tag = self._format_key_tag(binding, key_name, hold=hold, repeat=repeat) if binding or key_name else ""
        with self._lock:
            if action == "release_all":
                self._held_keys.clear()
            elif action in ("down", "tap_down") and binding:
                self._held_keys[binding] = self._format_key_tag(binding, key_name)
                if tag:
                    self._recent_keys.append((now_m, tag))
                    if len(self._recent_keys) > 6:
                        del self._recent_keys[:-6]
            elif action in ("up", "tap_up") and binding:
                self._held_keys.pop(binding, None)
        if self._key_log_path is not None:
            try:
                stamp = datetime.now().strftime("%H:%M:%S.%f")[:-3]
                line = f"[{stamp}] {action:11s} {tag or '-'}\n"
                with self._lock:
                    self._key_log_path.parent.mkdir(parents=True, exist_ok=True)
                    with self._key_log_path.open("a", encoding="utf-8") as fh:
                        fh.write(line)
            except Exception:
                pass

    def _current_key_overlay(self) -> tuple[str, bool]:
        now_m = time.monotonic()
        with self._lock:
            held = list(self._held_keys.values())
            recent = [lbl for ts, lbl in self._recent_keys if (now_m - ts) <= 4.5]
        if held:
            left = "HOLD: " + " + ".join(held[:4])
            right = (" | Last: " + ", ".join(recent[-4:])) if recent else ""
            return (left + right)[:125], True
        if recent:
            return ("KEYS: " + ", ".join(recent[-5:]))[:125], False
        return "KEYS: (idle)", False

    def _current_note(self) -> str:
        with self._lock:
            return self._note

    def _prepare_frame(self, bgr: np.ndarray, target_wh: tuple[int, int]) -> np.ndarray:
        tw, th = target_wh
        if bgr.shape[1] != tw or bgr.shape[0] != th:
            frame = cv2.resize(bgr, (tw, th), interpolation=cv2.INTER_AREA)
        else:
            frame = bgr.copy()
        # Subtle two-line dark header strip: timestamp + bot log note, and live pressed/recent keys
        bar_h = 46
        overlay = frame[0:bar_h, 0:tw]
        overlay[:] = (overlay.astype(np.uint16) * 3 // 10).astype(np.uint8)
        stamp = f"{datetime.now().strftime('%H:%M:%S.%f')[:-4]} | {self._current_note()}"
        cv2.putText(
            frame,
            stamp[:125],
            (8, 17),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.47,
            (235, 245, 255),
            1,
            cv2.LINE_AA,
        )
        key_line, is_holding = self._current_key_overlay()
        key_color = (110, 255, 160) if is_holding else (195, 215, 230)
        cv2.putText(
            frame,
            key_line,
            (8, 38),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.47,
            key_color,
            1,
            cv2.LINE_AA,
        )
        return frame

    def _open_segment_writer(self, width: int, height: int) -> tuple[cv2.VideoWriter | None, Path | None]:
        self.out_path.parent.mkdir(parents=True, exist_ok=True)
        seg_idx = self._allocate_next_segment_index()
        mp4_path = self._segment_path(seg_idx, self._base_ext)
        avi_path = self._segment_path(seg_idx, ".avi")
        candidates = [(mp4_path, "mp4v"), (avi_path, "MJPG")]
        for path, codec in candidates:
            writer = cv2.VideoWriter(str(path), cv2.VideoWriter_fourcc(*codec), self.fps, (width, height))
            if writer.isOpened():
                return writer, path
            try:
                writer.release()
            except Exception:
                pass
        return None, None

    @staticmethod
    def _close_writer(writer: cv2.VideoWriter | None) -> None:
        if writer is not None:
            try:
                writer.release()
            except Exception:
                pass

    def _run_loop(self) -> None:
        grab = self._frame_source
        close_grab = lambda: None
        if grab is None:
            try:
                grab, close_grab = _default_game_window_grabber()
            except Exception as exc:
                self._error = f"grabber_init_failed: {exc}"
                return

        writer: cv2.VideoWriter | None = None
        target_wh: tuple[int, int] | None = None
        period = 1.0 / self.fps
        segment_started_mono = 0.0
        segment_frames = 0
        last_disk_check = self._monotonic()

        try:
            if not self._check_storage_before_write():
                return

            while not self._stop.is_set():
                t0 = self._monotonic()
                if (t0 - last_disk_check) >= self.disk_check_interval_s:
                    last_disk_check = t0
                    if not self._check_storage_before_write():
                        break

                try:
                    bgr = grab()
                except Exception as exc:
                    bgr = None
                    self._grab_errors += 1
                    err_msg = f"grab_failed: {type(exc).__name__}: {exc}"
                    if self._last_grab_error != err_msg:
                        self._last_grab_error = err_msg
                        self._log(f"[REC] Предупреждение захвата кадра: {err_msg}")

                if bgr is not None and isinstance(bgr, np.ndarray) and bgr.ndim == 3 and bgr.shape[2] == 3:
                    now = self._monotonic()
                    if writer is not None and segment_frames > 0 and (now - segment_started_mono) >= self.segment_duration_s:
                        finished_path = self._active_segment_path
                        self._close_writer(writer)
                        writer = None
                        self._active_segment_path = None
                        if finished_path is not None and finished_path.is_file():
                            sz_mb = finished_path.stat().st_size / (1024 * 1024)
                            self._log(
                                f"[REC] Фрагмент завершён: {finished_path.name} ({segment_frames} кадров, {sz_mb:.1f} МБ)"
                            )
                        segment_frames = 0
                        last_disk_check = now
                        if not self._check_storage_before_write():
                            break

                    if writer is None:
                        h, w = bgr.shape[:2]
                        if w > self.max_width:
                            scale = self.max_width / float(w)
                            tw = (int(round(w * scale)) // 2) * 2
                            th = (int(round(h * scale)) // 2) * 2
                        else:
                            tw = (w // 2) * 2
                            th = (h // 2) * 2
                        if tw >= 64 and th >= 64:
                            writer, actual = self._open_segment_writer(tw, th)
                            if writer is None or actual is None:
                                self._error = "video_writer_open_failed"
                                return
                            target_wh = (tw, th)
                            self._actual_path = actual
                            self._active_segment_path = actual
                            self._segments.append(actual)
                            segment_started_mono = now
                            segment_frames = 0

                    if writer is not None and target_wh is not None:
                        writer.write(self._prepare_frame(bgr, target_wh))
                        self._frames += 1
                        segment_frames += 1

                rem = period - (self._monotonic() - t0)
                if rem > 0:
                    self._stop.wait(rem)
        except Exception as exc:
            self._error = f"recorder_error: {exc}"
        finally:
            self._close_writer(writer)
            self._active_segment_path = None
            try:
                self._prune_old_segments()
            except Exception:
                pass
            close_grab()

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._frames = 0
        self._error = None
        self._stopped_reason = None
        self._grab_errors = 0
        self._last_grab_error = None
        self._segments = []
        self._deleted_segments = []
        self._preserved_segments = []
        self._actual_path = None
        self._active_segment_path = None
        self._warned_protected_over_quota = False
        self._started_mono = self._monotonic()
        self._thread = threading.Thread(target=self._run_loop, name="EDAPGameRecorder", daemon=True)
        self._thread.start()
        seg_min = self.segment_duration_s / 60.0
        self._log(
            f"[REC] Запись игры включена ({self.fps:.0f} FPS, фрагменты по {seg_min:.0f} мин, "
            f"лимит {_format_gib(self.max_total_bytes)}, стоп < {_format_gib(self.min_free_bytes)} "
            f"-> {self.out_path.parent / (self._base_stem + '_NNNN' + self._base_ext)})"
        )

    def stop(self, *, preserve_on_error: bool = False, error_reason: str = "") -> dict:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=5.0)
            self._thread = None
        dur = max(0.0, self._monotonic() - self._started_mono) if self._started_mono else 0.0
        if preserve_on_error:
            self.preserve_on_error(reason=error_reason)

        existing_segments = [p for p in self._segments if p.is_file()]
        total_size = 0
        for p in existing_segments:
            try:
                total_size += int(p.stat().st_size)
            except OSError:
                pass
        last_path = existing_segments[-1] if existing_segments else self._actual_path
        err = self._error
        if err is None and self._frames == 0:
            err = self._stopped_reason or self._last_grab_error or "no_frames_captured"

        info = {
            "enabled": True,
            "path": str(last_path) if last_path is not None else None,
            "segments": [str(p) for p in existing_segments],
            "segment_count": len(existing_segments),
            "segment_duration_s": self.segment_duration_s,
            "deleted_segments": [str(p) for p in self._deleted_segments],
            "preserved_segments": [str(p) for p in self._preserved_segments],
            "stopped_reason": self._stopped_reason,
            "max_total_bytes": self.max_total_bytes,
            "min_free_bytes": self.min_free_bytes,
            "frames": int(self._frames),
            "fps": self.fps,
            "duration_s": round(dur, 2),
            "size_bytes": int(total_size),
            "error": err,
        }
        if last_path is not None and total_size > 0:
            self._log(
                f"[REC] Видео сохранено: {len(existing_segments)} фрагм., последний {last_path.name} "
                f"({self._frames} кадров, {dur:.1f} с, {total_size / (1024 * 1024):.2f} МБ)"
            )
        elif err:
            self._log(f"[REC] Запись завершилась: {err}")
        return info

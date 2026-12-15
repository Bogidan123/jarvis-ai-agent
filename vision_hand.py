"""J.A.R.V.I.S. — Vision & Air Canvas (комп'ютерний зір + малювання в повітрі).

Модуль ізольований: не імпортує нічого з windows_agent.py / brain.py і працює
самостійно. Основний клас — `HandVisionController`:

    ctrl = HandVisionController()
    ctrl.start()               # відкриває вебкамеру + трекінг кистей у фоні
    ctrl.clear_canvas()        # очищає полотно
    ctrl.save_canvas("m.png")  # зберігає малюнок у PNG
    ctrl.stop()                # закриває камеру й вікно OpenCV

Логіка жестів:
  * тільки вказівний піднятий  -> малювання згладженою лінією;
  * вказівний + середній       -> режим вибору (наведення на верхню панель);
  * відкрита долоня (5 пальців) 1.2 с -> очищення полотна;
  * кулак або рука зникла      -> розрив поточної лінії.

Залежності: opencv-python, mediapipe, numpy.
"""

from __future__ import annotations

import ctypes
import datetime
import os
import threading
import time
from typing import Any, Callable

import cv2
import numpy as np

try:  # mediapipe потрібен лише для реального трекінгу — імпорт не ламає модуль
    import mediapipe as mp
except Exception:  # pragma: no cover
    mp = None  # type: ignore[assignment]


# ==========================================
# ПАЛІТРА ТА КОНСТАНТИ
# ==========================================

# BGR (OpenCV), не RGB.
PALETTE: list[tuple[str, tuple[int, int, int]]] = [
    ("CYAN", (255, 240, 0)),
    ("RED", (60, 60, 255)),
    ("GREEN", (120, 230, 60)),
    ("YELLOW", (0, 220, 255)),
    ("ERASER", (235, 235, 235)),
    ("CLEAR", (90, 90, 240)),
]

# Скелет кисті: 21 точка MediaPipe.
HAND_CONNECTIONS: list[tuple[int, int]] = [
    (0, 1), (1, 2), (2, 3), (3, 4),
    (0, 5), (5, 6), (6, 7), (7, 8),
    (5, 9), (9, 10), (10, 11), (11, 12),
    (9, 13), (13, 14), (14, 15), (15, 16),
    (13, 17), (17, 18), (18, 19), (19, 20),
    (0, 17),
]

BONE_COLOR = (255, 240, 0)    # бірюза
JOINT_COLOR = (0, 200, 255)   # золото


class HandVisionController:
    """Комп'ютерний зір + Air Canvas у фоновому потоці (без блокування Tkinter HUD)."""

    WINDOW_NAME = "J.A.R.V.I.S. // VISION & AIR CANVAS"
    PANEL_H = 46                # висота верхньої панелі вибору кольору
    SMOOTHING = 0.55            # згладжування координат (0..1)
    PALM_HOLD_SEC = 1.2         # скільки тримати відкриту долоню для очищення
    BRUSH_SIZE = 5              # товщина пензля
    DRAW_ALPHA = 0.9            # накладання полотна на кадр

    def __init__(
        self,
        camera_index: int = 0,
        logger: Callable[[str], None] | None = None,
        status_callback: Callable[[str, str], None] | None = None,
        window_name: str | None = None,
    ) -> None:
        self.camera_index = int(camera_index)
        self.window_name = window_name or self.WINDOW_NAME
        self._logger = logger
        self._status_cb = status_callback

        self._lock = threading.RLock()
        self._cap: Any = None
        self._hands: Any = None
        self._thread: threading.Thread | None = None
        self._running = False
        self._window_placed = False

        self.canvas: np.ndarray | None = None
        self._last_frame: np.ndarray | None = None
        self._prev_point: tuple[int, int] | None = None
        self._smooth_point: tuple[int, int] | None = None
        self._selected = 0            # індекс у PALETTE
        self._erasing = False
        self._palm_since = 0.0
        self._status = "IDLE"
        self.last_error: str = ""

    # ---------- лог / статус ----------

    def _log(self, message: str) -> None:
        if self._logger is None:
            return
        try:
            self._logger(message)
        except Exception:
            pass

    def _set_status(self, state: str, text: str) -> None:
        self._status = text
        if self._status_cb is None:
            return
        try:
            self._status_cb(state, text)
        except Exception:
            pass

    @property
    def status(self) -> str:
        return self._status

    @property
    def is_running(self) -> bool:
        return self._running

    # ==========================================
    # ЗАПУСК / ЗУПИНКА
    # ==========================================

    def start(self) -> bool:
        """Відкриває камеру й запускає фоновий потік трекінгу. True — запущено."""
        with self._lock:
            if self._running:
                return True
            if mp is None:
                self.last_error = "mediapipe не встановлено (pip install mediapipe)."
                self._log(f"Камера не запущена: {self.last_error}")
                return False
            if not hasattr(mp, "solutions") or not hasattr(mp.solutions, "hands"):
                self.last_error = "У цій збірці mediapipe немає solutions.hands."
                self._log(f"Камера не запущена: {self.last_error}")
                return False
            try:
                self._cap = cv2.VideoCapture(self.camera_index)
            except Exception as exc:
                self.last_error = str(exc)
                self._log(f"Камера не запущена: {exc}")
                return False
            if not self._cap or not self._cap.isOpened():
                self.last_error = "Не вдалося відкрити вебкамеру."
                try:
                    if self._cap:
                        self._cap.release()
                except Exception:
                    pass
                self._cap = None
                self._log("Камера не запущена: не вдалося відкрити вебкамеру.")
                return False
            try:
                self._hands = mp.solutions.hands.Hands(
                    static_image_mode=False,
                    max_num_hands=1,
                    min_detection_confidence=0.6,
                    min_tracking_confidence=0.5,
                )
            except Exception as exc:
                self.last_error = str(exc)
                self._log(f"Камера не запущена: MediaPipe Hands недоступний ({exc}).")
                self._release_camera()
                return False
            self._running = True
            self.last_error = ""
            self._thread = threading.Thread(target=self._run, daemon=True, name="jarvis-vision")
            self._thread.start()
        self._log("Камера активована: трекінг кистей у фоні.")
        self._set_status("vision", "КАМЕРА: ВКЛ")
        return True

    def stop(self) -> None:
        """Коректно зупиняє потік, відпускає камеру й закриває вікно OpenCV."""
        with self._lock:
            self._running = False
            thread = self._thread
            self._thread = None
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=5.0)
        self._release_camera()
        try:
            cv2.destroyWindow(self.window_name)
        except Exception:
            pass
        self._window_placed = False
        self._prev_point = None
        self._smooth_point = None
        self._set_status("idle", "КАМЕРА: ВИМК")
        self._log("Камеру вимкнено.")

    def _release_camera(self) -> None:
        with self._lock:
            cap = self._cap
            self._cap = None
            hands = self._hands
            self._hands = None
        if hands is not None:
            try:
                hands.close()
            except Exception:
                pass
        if cap is not None:
            try:
                cap.release()
            except Exception:
                pass

    # ==========================================
    # ГОЛОВНИЙ ЦИКЛ
    # ==========================================

    def _run(self) -> None:
        try:
            while self._running:
                cap = self._cap
                if cap is None:
                    break
                ret, frame = cap.read()
                if not ret or frame is None:
                    time.sleep(0.03)
                    continue
                frame = cv2.flip(frame, 1)  # дзеркало: рука праворуч = праворуч на екрані
                try:
                    out = self._process(frame)
                except Exception as exc:
                    self.last_error = str(exc)
                    self._log(f"Камера: помилка обробки кадру ({exc}).")
                    continue
                try:
                    cv2.imshow(self.window_name, out)
                    if not self._window_placed:
                        self._place_window(out.shape[1], out.shape[0])
                except Exception:
                    # cv2.imshow може впасти без GUI — тоді просто крутимось далі.
                    pass
                try:
                    key = cv2.waitKey(1) & 0xFF
                    if key in (27, ord("q")):   # ESC / Q — закрити
                        self._running = False
                    elif key == ord("c"):
                        self.clear_canvas()
                    elif key == ord("s"):
                        self.save_canvas()
                except Exception:
                    pass
        except Exception as exc:
            self.last_error = str(exc)
            self._log(f"Камера: потік зупинено ({exc}).")
        finally:
            try:
                cv2.destroyWindow(self.window_name)
            except Exception:
                pass

    def _place_window(self, w: int, h: int) -> None:
        """Ставить вікно камери в праву частину екрана, щоб не перекривати лівий HUD."""
        try:
            screen_w = int(ctypes.windll.user32.GetSystemMetrics(0))
            screen_h = int(ctypes.windll.user32.GetSystemMetrics(1))
        except Exception:
            screen_w, screen_h = 1920, 1080
        win_w = max(320, min(w, screen_w - 460))
        win_h = max(240, min(h, screen_h - 120))
        x = max(0, screen_w - win_w - 20)
        y = 60
        try:
            cv2.moveWindow(self.window_name, x, y, win_w, win_h)
            self._window_placed = True
        except Exception:
            pass

    # ==========================================
    # ОБРОБКА КАДРУ ТА ЖЕСТИ
    # ==========================================

    def _process(self, frame: np.ndarray) -> np.ndarray:
        h, w = frame.shape[:2]
        with self._lock:
            if self.canvas is None or self.canvas.shape[:2] != (h, w):
                self.canvas = np.zeros_like(frame)
            self._last_frame = frame

        pts = self._detect_points(frame, w, h)
        state = self._detect_state(pts)

        if state == "palm":
            self._handle_palm()
            self._prev_point = None
        elif state == "select":
            self._handle_select(pts, w)
            self._prev_point = None
        elif state == "draw":
            self._handle_draw(pts)
        else:
            # Кулак або руки немає — рвемо лінію, щоб не було паразитних штрихів.
            self._prev_point = None
            self._smooth_point = None
            self._palm_since = 0.0

        # Композит: кадр + полотно.
        with self._lock:
            canvas = self.canvas
        if canvas is None:
            out = frame.copy()
        else:
            out = cv2.addWeighted(frame, 1.0, canvas, self.DRAW_ALPHA, 0)

        if pts:
            self._draw_skeleton(out, pts)
        self._draw_panel(out)
        self._draw_status(out)
        return out

    def _detect_points(self, frame: np.ndarray, w: int, h: int) -> list[tuple[int, int]] | None:
        hands = self._hands
        if hands is None:
            return None
        try:
            rgb = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
            results = hands.process(rgb)
        except Exception:
            return None
        if not results or not getattr(results, "multi_hand_landmarks", None):
            return None
        landmarks = results.multi_hand_landmarks[0].landmark
        return [(int(lm.x * w), int(lm.y * h)) for lm in landmarks]

    # ---------- аналіз жестів ----------

    @staticmethod
    def _finger_up(pts: list[tuple[int, int]], tip: int, pip: int) -> bool:
        """Палець піднятий, якщо кінчик вище за другий суглоб (координати екрана)."""
        return pts[tip][1] < pts[pip][1]

    @staticmethod
    def _dist(a: tuple[int, int], b: tuple[int, int]) -> float:
        return float(((a[0] - b[0]) ** 2 + (a[1] - b[1]) ** 2) ** 0.5)

    def _detect_state(self, pts: list[tuple[int, int]] | None) -> str:
        """'palm' | 'select' | 'draw' | 'none'."""
        if not pts or len(pts) < 21:
            return "none"
        index_up = self._finger_up(pts, 8, 6)
        middle_up = self._finger_up(pts, 12, 10)
        ring_up = self._finger_up(pts, 16, 14)
        pinky_up = self._finger_up(pts, 20, 18)
        # Великий палець: кінчик далі від основи вказівного, ніж суглоб.
        thumb_up = self._dist(pts[4], pts[5]) > self._dist(pts[3], pts[5]) * 1.15

        if index_up and middle_up and ring_up and pinky_up and thumb_up:
            return "palm"
        if index_up and middle_up:
            return "select"
        if index_up and not middle_up:
            return "draw"
        return "none"

    # ---------- дії жестів ----------

    def _handle_draw(self, pts: list[tuple[int, int]] | None) -> None:
        if not pts:
            return
        raw = pts[8]  # кінчик вказівного
        if self._smooth_point is None:
            self._smooth_point = raw
        else:
            a = self.SMOOTHING
            self._smooth_point = (
                int(self._smooth_point[0] * (1 - a) + raw[0] * a),
                int(self._smooth_point[1] * (1 - a) + raw[1] * a),
            )
        point = self._smooth_point
        with self._lock:
            canvas = self.canvas
        if canvas is None:
            return
        if self._prev_point is None:
            self._prev_point = point
            return
        color = (0, 0, 0) if self._erasing else PALETTE[self._selected][1]
        cv2.line(canvas, self._prev_point, point, color, self.BRUSH_SIZE, cv2.LINE_AA)
        cv2.circle(canvas, point, self.BRUSH_SIZE // 2, color, -1, cv2.LINE_AA)
        self._prev_point = point

    def _handle_select(self, pts: list[tuple[int, int]] | None, w: int) -> None:
        """Вказівний + середній: вибір кольору/режиму наведенням на верхню панель."""
        if not pts:
            return
        hx = (pts[8][0] + pts[12][0]) // 2
        hy = (pts[8][1] + pts[12][1]) // 2
        if hy >= self.PANEL_H:
            self._set_status("vision", "КАМЕРА: ВКЛ")
            return
        idx = self._panel_index(hx, w)
        if idx is None or idx == self._selected:
            return
        self._selected = idx
        name = PALETTE[idx][0]
        if name == "ERASER":
            self._erasing = True
            self._set_status("vision", "ЕРИЗАР")
        elif name == "CLEAR":
            self._erasing = False
            self.clear_canvas()
            self._set_status("vision", "ПОЛНОТНО ОЧИЩЕНО")
        else:
            self._erasing = False
            self._set_status("vision", f"КОЛІР: {name}")
        self._log(f"Камера: вибрано {name}.")

    def _handle_palm(self) -> None:
        """Відкрита долоня 1.2 с -> очищення полотна."""
        now = time.time()
        if self._palm_since <= 0:
            self._palm_since = now
            self._set_status("vision", "ДОЛОНЯ — УТРИМУЙТЕ")
            return
        if now - self._palm_since >= self.PALM_HOLD_SEC:
            self._palm_since = 0.0
            self.clear_canvas()
            self._set_status("vision", "CANVAS CLEARED")
            self._log("CANVAS CLEARED")

    def _panel_index(self, x: int, w: int) -> int | None:
        n = len(PALETTE)
        slot = max(1, w // n)
        idx = x // slot
        return idx if 0 <= idx < n else None

    # ==========================================
    # ПОЛНОТНО: очищення та збереження
    # ==========================================

    def clear_canvas(self) -> bool:
        """Очищає полотно (малюнок зникає)."""
        with self._lock:
            if self.canvas is None:
                return False
            self.canvas[:] = 0
            self._prev_point = None
            self._smooth_point = None
        return True

    def save_canvas(self, path: str = "") -> dict[str, Any]:
        """Зберігає поточний малюнок у PNG (за замовчуванням — Pictures/AirCanvas).
        Args:
            path: Шлях до файлу або папки. Порожньо — стандартна папка.
        """
        stamp = datetime.datetime.now().strftime("air_canvas_%Y%m%d_%H%M%S.png")
        with self._lock:
            canvas = self.canvas
            frame = self._last_frame
        if canvas is None:
            return {"status": "error", "error": "Немає полотна: камера ще не запущена."}
        try:
            if not path:
                target = os.path.join(os.path.expanduser("~"), "Pictures", "AirCanvas", stamp)
            else:
                target = os.path.abspath(os.path.expanduser(path))
                if os.path.isdir(target):
                    target = os.path.join(target, stamp)
                elif not target.lower().endswith(".png"):
                    target += ".png"
            parent = os.path.dirname(target)
            if parent:
                os.makedirs(parent, exist_ok=True)
            if frame is not None and frame.shape[:2] == canvas.shape[:2]:
                image = cv2.addWeighted(frame, 1.0, canvas, self.DRAW_ALPHA, 0)
            else:
                image = canvas.copy()
            if not cv2.imwrite(target, image):
                return {"status": "error", "error": f"Не вдалося зберегти: {target}"}
        except Exception as exc:
            return {"status": "error", "error": str(exc)}
        self._log(f"Малюнок збережено: {target}")
        return {"status": "ok", "saved_to": target}

    # ==========================================
    # ОТРИСОВКА
    # ==========================================

    def _draw_skeleton(self, out: np.ndarray, pts: list[tuple[int, int]]) -> None:
        for a, b in HAND_CONNECTIONS:
            if a < len(pts) and b < len(pts):
                cv2.line(out, pts[a], pts[b], BONE_COLOR, 2, cv2.LINE_AA)
        for idx, p in enumerate(pts):
            color = JOINT_COLOR if idx in (4, 8, 12, 16, 20) else BONE_COLOR
            cv2.circle(out, p, 4 if color == JOINT_COLOR else 3, color, -1, cv2.LINE_AA)

    def _draw_panel(self, out: np.ndarray) -> None:
        """Напівпрозора панель вибору кольору вгорі кадру."""
        h, w = out.shape[:2]
        ph = min(self.PANEL_H, max(24, h // 10))
        n = len(PALETTE)
        slot = max(1, w // n)
        overlay = out[0:ph, 0:w].copy()
        for i, (name, color) in enumerate(PALETTE):
            x0 = i * slot
            x1 = min(w, x0 + slot - 2)
            if x1 <= x0:
                continue
            active = i == self._selected
            fill = tuple(int(c * 0.35) for c in color)
            cv2.rectangle(overlay, (x0, 4), (x1, ph - 6), fill, -1, cv2.LINE_AA)
            cv2.rectangle(overlay, (x0, 4), (x1, ph - 6), color, 2 if active else 1, cv2.LINE_AA)
            scale = 0.42
            (tw, th), _ = cv2.getTextSize(name, cv2.FONT_HERSHEY_SIMPLEX, scale, 1)
            tx = x0 + max(2, (x1 - x0 - tw) // 2)
            ty = (ph + th) // 2 - 2
            cv2.putText(overlay, name, (tx, ty), cv2.FONT_HERSHEY_SIMPLEX, scale,
                        color, 1, cv2.LINE_AA)
        out[0:ph, 0:w] = cv2.addWeighted(overlay, 0.75, out[0:ph, 0:w], 0.25, 0)

    def _draw_status(self, out: np.ndarray) -> None:
        h, w = out.shape[:2]
        text = self._status
        if not text:
            return
        y = h - 18
        cv2.rectangle(out, (8, y - 18), (min(w - 8, 24 + 9 * len(text))), y + 8), (10, 10, 20), -1)
        cv2.putText(out, text, (14, y), cv2.FONT_HERSHEY_SIMPLEX, 0.5,
                    (255, 240, 0), 1, cv2.LINE_AA)


# ==========================================
# ОКРЕМИЙ ЗАПУСК (для тесту без HUD)
# ==========================================

def main() -> None:
    ctrl = HandVisionController(logger=lambda m: print(f"[VISION] {m}"))
    if not ctrl.start():
        print(f"Не вдалося запустити камеру: {ctrl.last_error}")
        return
    print("Камера запущена. ESC / Q — вихід, C — очистити, S — зберегти.")
    try:
        while ctrl.is_running:
            time.sleep(0.2)
    except KeyboardInterrupt:
        pass
    finally:
        ctrl.stop()


if __name__ == "__main__":
    main()

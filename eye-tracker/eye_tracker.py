"""Webcam eye tracker: shows a see-through circle where you are looking.

Ctrl+Shift+F8  correct (look at the mouse pointer and click)
Ctrl+Shift+F9  calibrate
Ctrl+Shift+F10 quit
Esc cancels a calibration or correction.
"""
import argparse
import ctypes
import math
import os
import sys
import threading
import time
import tkinter as tk
from collections import deque
from pathlib import Path
from tkinter import messagebox, ttk

os.environ.setdefault("OPENCV_VIDEOIO_MSMF_ENABLE_HW_TRANSFORMS", "0")  # much faster camera start
import cv2
import mediapipe as mp
import numpy as np
from mediapipe.tasks.python import BaseOptions, vision

WINDOWS = sys.platform == "win32"
MODEL = Path(__file__).with_name("face_landmarker.task")

# Face-mesh points per eye: image-left corner, image-right corner, upper lid, lower lid, iris centre
EYES = ((33, 133, 159, 145, 468), (362, 263, 386, 374, 473))
BLINK = 0.12  # lid gap / eye width below this counts as closed


def grid(n):
    """n x n dots in a zigzag, as fractions of the screen."""
    steps = [0.05 + 0.9 * i / (n - 1) for i in range(n)]
    return [(x, y) for row, y in enumerate(steps) for x in (steps if row % 2 == 0 else steps[::-1])]


# Calibration lengths: name -> dots to look at
LENGTHS = {
    "Short (about 20 s)": grid(3),
    "Normal (about 35 s)": grid(4),
    "Long (about 50 s)": grid(5),
    "Very long (about 1 min 40 s)": grid(5) + grid(5)[::-1],
}
DEFAULT_LENGTH = "Normal (about 35 s)"
SETTLE = 0.9    # seconds for the eyes to reach a new dot
COLLECT = 1.0   # seconds of samples per dot
MIN_SAMPLES = 10

CAMERA_WAIT = 4.0  # seconds a camera gets to deliver its first picture
BACKENDS = ([("DirectShow", cv2.CAP_DSHOW), ("Media Foundation", cv2.CAP_MSMF)]
            if WINDOWS else [("default", cv2.CAP_ANY)])


def face_features(landmarks, matrix, width, height):
    """Numbers describing eye direction and head pose, or None during a blink."""
    pts = np.array([(p.x * width, p.y * height) for p in landmarks])
    eyes, gaps = [], []
    for left, right, top, bottom, iris in EYES:
        axis = pts[right] - pts[left]
        size = np.linalg.norm(axis)
        if size < 1:
            return None
        axis = axis / size
        offset = (pts[iris] - (pts[left] + pts[right]) / 2) / size
        eyes += [offset @ axis, offset @ np.array([-axis[1], axis[0]])]
        gaps.append(np.linalg.norm(pts[top] - pts[bottom]) / size)
    if max(gaps) < BLINK:
        return None
    r = np.asarray(matrix)
    yaw = math.atan2(r[0, 2], r[2, 2])
    pitch = math.asin(max(-1.0, min(1.0, -r[1, 2])))
    # Fixed scales, so a head kept still in calibration doesn't get huge weights.
    return np.array([*(e / 0.05 for e in eyes), (sum(gaps) / 2 - 0.3) / 0.1,
                     yaw / 0.2, pitch / 0.2,
                     r[0, 3] / 10, r[1, 3] / 10, (r[2, 3] + 50) / 20])


class GazeModel:
    """Ridge regression from face features to screen position (0..1)."""

    def __init__(self, features, targets, ridge):
        a = self._expand(np.asarray(features))
        penalty = np.eye(a.shape[1]) * ridge * len(a)
        penalty[0, 0] = 0
        self.weights = np.linalg.solve(a.T @ a + penalty, a.T @ np.asarray(targets))

    @staticmethod
    def _expand(f):
        x, y = (f[:, 0] + f[:, 2]) / 2, (f[:, 1] + f[:, 3]) / 2
        return np.column_stack([np.ones(len(f)), f, x * x, y * y, x * y])

    def predict(self, f):
        return (self._expand(np.atleast_2d(f)) @ self.weights).squeeze()


def fit_gaze(features, targets, screen):
    """Best model for the samples, and its average error in pixels.

    The error is measured on dots the model was not trained on, so it is an honest estimate.
    """
    features, targets = np.array(features), np.array(targets)
    dots = np.unique(targets, axis=0)
    best = (math.inf, None)
    for ridge in (0.0003, 0.001, 0.003, 0.01, 0.03, 0.1):
        errors = []
        for dot in dots:
            held_out = (targets == dot).all(axis=1)
            model = GazeModel(features[~held_out], targets[~held_out], ridge)
            guess = np.median(model.predict(features[held_out]).reshape(-1, 2), axis=0)
            errors.append(np.linalg.norm((guess - dot) * screen))
        best = min(best, (float(np.mean(errors)), ridge))
    return GazeModel(features, targets, best[1]), best[0]


class Corrections:
    """Shifts the gaze by what the user's clicks showed, mostly near each clicked spot."""

    REACH = 0.15    # how far a correction dominates, as a fraction of the screen
    REPLACE = 0.12  # a new correction this close to an old one replaces it

    def __init__(self):
        self.items = []  # (raw gaze, shift, clicked spot)

    def add(self, raw, spot):
        spot = np.asarray(spot)
        self.items = [i for i in self.items if np.linalg.norm(i[2] - spot) > self.REPLACE]
        self.items.append((raw, spot - raw, spot))

    def apply(self, raw):
        if not self.items:
            return raw
        distance = np.array([np.sum((raw - i[0]) ** 2) for i in self.items])
        weight = np.exp(-(distance - distance.min()) / (2 * self.REACH ** 2))
        return raw + weight @ np.array([i[1] for i in self.items]) / weight.sum()


class Smoother:
    """One Euro filter: steady while you fixate, quick when your eyes jump."""

    def __init__(self):
        self.set_steadiness(5)
        self.value = None

    def set_steadiness(self, level):
        """1 = fast but shaky, 10 = calm but slow."""
        factor = 2 ** ((5 - level) / 2)
        self.min_cutoff, self.beta = 0.7 * factor, 2.5 * factor

    def __call__(self, value, now):
        if self.value is None or now - self.time > 0.5:
            self.value, self.speed, self.time = value, np.zeros(2), now
            return value
        dt = max(now - self.time, 1e-3)
        self.time = now
        self.speed += self._alpha(1.0, dt) * ((value - self.value) / dt - self.speed)
        cutoff = self.min_cutoff + self.beta * np.linalg.norm(self.speed)
        self.value = self.value + self._alpha(cutoff, dt) * (value - self.value)
        return self.value

    @staticmethod
    def _alpha(cutoff, dt):
        return 1 / (1 + 1 / (2 * math.pi * cutoff * dt))


class Camera(threading.Thread):
    """Reads the webcam in the background; `latest` is (time, features or None)."""

    def __init__(self, index):
        super().__init__(daemon=True)
        self.index = index
        self.latest = (0.0, None)
        self.error = None
        self.ready = False
        self.stopping = threading.Event()

    def run(self):
        try:
            self._loop()
        except Exception as e:
            self.error = str(e)

    def _open(self):
        """Find a camera that really delivers pictures, trying every number and backend."""
        silent = set()
        for name, backend in BACKENDS:
            for index in range(5) if self.index is None else [self.index]:
                for hd in (True, False):  # some cameras stop working when asked for 720p
                    if self.stopping.is_set():
                        return None
                    cap = cv2.VideoCapture(index, backend)
                    if not cap.isOpened():
                        cap.release()
                        break
                    if hd:
                        cap.set(cv2.CAP_PROP_FRAME_WIDTH, 1280)
                        cap.set(cv2.CAP_PROP_FRAME_HEIGHT, 720)
                    deadline = time.monotonic() + CAMERA_WAIT
                    while time.monotonic() < deadline and not self.stopping.is_set():
                        if cap.read()[0]:
                            print(f"Using camera {index} ({name})", flush=True)
                            return cap
                        time.sleep(0.05)
                    cap.release()
                    silent.add(index)
        if silent:
            raise RuntimeError(
                f"Found camera {', '.join(map(str, sorted(silent)))}, but it sends no picture.\n\n"
                "Close other apps that may be using it (Discord, Teams, OBS, a browser), "
                "open its privacy shutter, then try again.")
        raise RuntimeError(
            "No camera found.\n\n"
            "1. Open the Windows Camera app. If it shows no picture either, the problem is the "
            "camera, its cable or its driver.\n"
            "2. In Windows Settings > Privacy & security > Camera, turn on 'Camera access' and "
            "'Let desktop apps access your camera'.")

    def _loop(self):
        cap = self._open()
        if cap is None:
            return
        self.ready = True
        try:
            options = vision.FaceLandmarkerOptions(
                base_options=BaseOptions(model_asset_buffer=MODEL.read_bytes()),
                running_mode=vision.RunningMode.VIDEO,
                output_facial_transformation_matrixes=True)
            with vision.FaceLandmarker.create_from_options(options) as detector:
                start, last_ms, failures = time.monotonic(), -1, 0
                while not self.stopping.is_set():
                    ok, frame = cap.read()
                    if not ok:
                        failures += 1
                        if failures > 30:
                            raise RuntimeError("The camera stopped sending pictures.")
                        time.sleep(0.05)
                        continue
                    failures = 0
                    now = time.monotonic()
                    last_ms = max(last_ms + 1, int((now - start) * 1000))
                    rgb = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
                    result = detector.detect_for_video(
                        mp.Image(image_format=mp.ImageFormat.SRGB, data=rgb), last_ms)
                    features = None
                    if result.face_landmarks:
                        features = face_features(
                            result.face_landmarks[0], result.facial_transformation_matrixes[0],
                            frame.shape[1], frame.shape[0])
                    self.latest = (now, features)
        finally:
            cap.release()


class App:
    KEY = "#010203"  # this colour is made fully transparent by Windows

    def __init__(self, camera, size):
        self.camera, self.size = camera, size
        self.root = tk.Tk()
        self.width, self.height = self.root.winfo_screenwidth(), self.root.winfo_screenheight()
        self.mode = "track"  # or "calibrate" / "correct"
        self.model, self.error = None, 0
        self.corrections = Corrections()
        self.smooth = Smoother()
        self.recent = deque(maxlen=60)  # (time, features) of the last moments
        self.seen = self.last_face = 0.0
        self.keys_down = set()
        self.note = ""
        self._make_panel()
        self._make_circle()
        self._make_calibration()
        self._make_correction()
        self.tick()

    # ---- windows ----

    def _make_panel(self):
        root = self.root
        root.title("Eye tracker")
        root.resizable(False, False)
        root.protocol("WM_DELETE_WINDOW", self.quit)
        f = ttk.Frame(root, padding=14)
        f.pack()
        self.status = tk.StringVar()
        ttk.Label(f, textvariable=self.status, width=46, wraplength="7c").grid(
            columnspan=2, sticky="w", pady=(0, 12))

        ttk.Label(f, text="Calibration length").grid(row=1, column=0, sticky="w")
        self.length = tk.StringVar(value=DEFAULT_LENGTH)
        ttk.Combobox(f, textvariable=self.length, values=list(LENGTHS), state="readonly",
                     width=26).grid(row=1, column=1, sticky="e")
        ttk.Button(f, text="Calibrate", command=self.start_calibration).grid(
            row=2, columnspan=2, sticky="ew", pady=(6, 14))

        self.correct_button = ttk.Button(f, text="Correct: look at a spot and click it",
                                         command=self.start_correction)
        self.correct_button.grid(row=3, columnspan=2, sticky="ew")
        self.clear_button = ttk.Button(f, text="Remove corrections", command=self.clear_corrections)
        self.clear_button.grid(row=4, columnspan=2, sticky="ew", pady=(4, 14))

        ttk.Label(f, text="Circle size").grid(row=5, column=0, sticky="w")
        size = ttk.Scale(f, from_=40, to=400, value=self.size, length=170,
                         command=lambda v: self.set_size(int(float(v))))
        size.grid(row=5, column=1, sticky="e")
        ttk.Label(f, text="Steadiness").grid(row=6, column=0, sticky="w", pady=(6, 0))
        ttk.Scale(f, from_=1, to=10, value=5, length=170,
                  command=lambda v: self.smooth.set_steadiness(float(v))).grid(
            row=6, column=1, sticky="e", pady=(6, 0))
        ttk.Label(f, foreground="gray40", justify="left",
                  text="Ctrl+Shift+F8 correct   F9 calibrate   F10 quit").grid(
            row=7, columnspan=2, sticky="w", pady=(14, 0))

    def _make_circle(self):
        w = self.circle = tk.Toplevel(self.root, bg=self.KEY)
        w.overrideredirect(True)
        w.attributes("-topmost", True, "-alpha", 0.55)
        if WINDOWS:
            w.attributes("-transparentcolor", self.KEY)
        self.ring = tk.Canvas(w, bg=self.KEY, highlightthickness=0)
        self.ring.pack()
        self.hide_circle()
        self.set_size(self.size)
        w.update()
        if WINDOWS:
            # Let mouse clicks pass through, never take focus, stay out of Alt+Tab.
            user32 = ctypes.windll.user32
            user32.GetAncestor.restype = ctypes.c_void_p
            hwnd = ctypes.c_void_p(user32.GetAncestor(ctypes.c_void_p(w.winfo_id()), 2))
            style = user32.GetWindowLongW(hwnd, -20)
            # WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE
            user32.SetWindowLongW(hwnd, -20, style | 0x80000 | 0x20 | 0x80 | 0x8000000)

    def set_size(self, size):
        self.size = size
        edge = max(3, size // 16)
        self.ring.config(width=size, height=size)
        self.ring.delete("all")
        self.ring.create_oval(edge, edge, size - edge, size - edge, outline="#00d0ff", width=edge)

    def hide_circle(self):
        self.circle.geometry("+-2000+-2000")

    def _fullscreen(self, color):
        w = tk.Toplevel(self.root, bg=color)
        w.withdraw()
        w.overrideredirect(True)
        w.geometry(f"{self.width}x{self.height}+0+0")
        w.attributes("-topmost", True)
        w.bind("<Escape>", lambda _: self.back_to_tracking("Cancelled."))
        return w

    def _make_calibration(self):
        self.window = self._fullscreen("#202020")
        self.canvas = tk.Canvas(self.window, bg="#202020", highlightthickness=0)
        self.canvas.pack(fill="both", expand=True)

    def _make_correction(self):
        w = self.shade = self._fullscreen("black")
        w.attributes("-alpha", 0.3)
        w.config(cursor="crosshair")
        w.bind("<Button-1>", self.correction_click)
        w.bind("<Button-3>", lambda _: self.back_to_tracking("Cancelled."))
        h = self.hint = tk.Toplevel(self.root, bg="#202020")
        h.withdraw()
        h.overrideredirect(True)
        h.attributes("-topmost", True)
        self.hint_text = tk.StringVar()
        tk.Label(h, textvariable=self.hint_text, bg="#202020", fg="white", padx=20, pady=10,
                 font=("Segoe UI", 14)).pack()

    def back_to_tracking(self, note=""):
        self.window.withdraw()
        self.shade.withdraw()
        self.hint.withdraw()
        self.smooth.value = None
        self.mode, self.note = "track", note

    # ---- correction ----

    def start_correction(self):
        if self.model is None or self.mode != "track":
            return
        self.mode = "correct"
        self.hide_circle()
        self.shade.deiconify()
        self.shade.lift()
        self.shade.focus_force()
        self.show_hint("Move the mouse to a spot, look at the pointer, then click.  Esc = cancel")

    def show_hint(self, text):
        self.hint_text.set(text)
        self.hint.update_idletasks()
        self.hint.geometry(f"+{(self.width - self.hint.winfo_reqwidth()) // 2}+20")
        self.hint.deiconify()
        self.hint.lift()

    def correction_click(self, event):
        now = time.monotonic()
        looks = [f for t, f in self.recent if now - t < 0.5]
        if len(looks) < 4:
            self.show_hint("I couldn't see your eyes. Keep looking at the pointer and click again.")
            return
        raw = np.median(self.model.predict(np.array(looks)), axis=0)
        self.corrections.add(raw, (event.x_root / self.width, event.y_root / self.height))
        self.back_to_tracking("Correction added.")

    def clear_corrections(self):
        self.corrections = Corrections()
        self.note = "Corrections removed."

    # ---- calibration ----

    def start_calibration(self):
        if self.mode != "track":
            return
        self.mode = "calibrate"
        self.hide_circle()
        self.dots = LENGTHS[self.length.get()]
        self.features, self.targets = [], []
        self.index, self.point = 0, []
        self.point_start = None
        self.window.deiconify()
        self.window.lift()
        self.window.focus_force()

    def calibrate(self, now, fresh, features):
        """One step of calibration: show a dot, let the eyes settle, collect samples."""
        if self.point_start is None:  # first dot waits until a face is visible
            if features is not None:
                self.point_start = now + 1.5
            self.draw_dot(0, features is not None)
            return
        elapsed = now - self.point_start - SETTLE
        if fresh and features is not None and elapsed > 0:
            self.point.append(features)
        self.draw_dot(max(0.0, min(1.0, elapsed / COLLECT)),
                      now - self.last_face < 1.0)
        if elapsed < COLLECT or len(self.point) < MIN_SAMPLES:
            return
        # Drop the samples furthest from the median (glances away, half blinks).
        points = np.array(self.point)
        distance = np.linalg.norm(points - np.median(points, axis=0), axis=1)
        points = points[np.argsort(distance)[:max(1, len(points) * 3 // 4)]]
        self.features += list(points)
        self.targets += [self.dots[self.index]] * len(points)
        self.index, self.point, self.point_start = self.index + 1, [], now
        if self.index == len(self.dots):
            self.model, self.error = fit_gaze(self.features, self.targets,
                                              (self.width, self.height))
            self.corrections = Corrections()
            self.back_to_tracking()

    def draw_dot(self, progress, face_visible):
        c = self.canvas
        c.delete("all")
        x, y = self.dots[self.index]
        x, y = x * self.width, y * self.height
        r = 26 - 18 * progress
        c.create_oval(x - r, y - r, x + r, y + r, fill="#00d0ff", outline="")
        c.create_oval(x - 3, y - 3, x + 3, y + 3, fill="black", outline="")
        if not self.camera.ready:
            text = "Starting the camera...  this can take a moment"
        elif not face_visible:
            text = "Looking for your face...  sit facing the camera, with light on your face"
        elif self.index == 0:
            text = "Look at the dot and follow it with your eyes.  Esc = cancel"
        else:
            text = f"{self.index + 1} / {len(self.dots)}"
            c.create_text(self.width / 2, self.height * 0.62, text=text, fill="#606060",
                          font=("Segoe UI", 12))
            return
        c.create_text(self.width / 2, self.height * 0.4, text=text, fill="white",
                      font=("Segoe UI", 18))

    # ---- main loop ----

    def tick(self):
        if self.camera.error:
            self.back_to_tracking()
            self.hide_circle()
            if not messagebox.askretrycancel("Eye tracker", self.camera.error):
                return self.quit()
            self.camera = Camera(self.camera.index)
            self.camera.start()
        if self.hotkeys():
            return
        now = time.monotonic()
        seen, features = self.camera.latest
        fresh, self.seen = seen != self.seen, seen
        if features is not None:
            self.last_face = seen
            if fresh:
                self.recent.append((seen, features))
        if self.mode == "calibrate":
            self.calibrate(now, fresh, features)
        elif self.mode == "track" and self.model is not None:
            if fresh and features is not None:
                gaze = self.corrections.apply(self.model.predict(features))
                x, y = np.clip(self.smooth(gaze, seen), 0, 1)
                self.circle.geometry(f"+{int(x * self.width - self.size / 2)}"
                                     f"+{int(y * self.height - self.size / 2)}")
            elif now - self.last_face > 1.0:
                self.hide_circle()
        self.update_panel(now)
        self.root.after(10, self.tick)

    def update_panel(self, now):
        if not self.camera.ready:
            text = "Starting the camera..."
        elif now - self.last_face > 1.0:
            text = "I can't see your face."
        elif self.model is None:
            text = "Ready. Press Calibrate to begin."
        else:
            text = f"Tracking. Average error about {self.error:.0f} pixels after calibration."
            if self.corrections.items:
                text += f" Corrections: {len(self.corrections.items)}."
        text = f"{text}\n{self.note}"
        if text != self.status.get():
            self.status.set(text)
        self.correct_button.state(["disabled" if self.model is None else "!disabled"])
        self.clear_button.state(["!disabled" if self.corrections.items else "disabled"])

    def hotkeys(self):
        """Global shortcuts. Returns True when quitting."""
        if not WINDOWS:
            return False
        down = lambda key: ctypes.windll.user32.GetAsyncKeyState(key) & 0x8000
        held = down(0x11) and down(0x10)  # Ctrl + Shift
        keys = {key for key in (0x77, 0x78, 0x79) if held and down(key)}
        pressed, self.keys_down = keys - self.keys_down, keys
        if 0x79 in pressed:
            self.quit()
            return True
        if 0x78 in pressed:
            self.start_calibration()
        elif 0x77 in pressed:
            self.start_correction()
        return False

    def quit(self):
        self.camera.stopping.set()
        self.root.destroy()


def main():
    parser = argparse.ArgumentParser(description="Shows a circle where you look.")
    parser.add_argument("--camera", type=int, help="camera number (default: first one that works)")
    parser.add_argument("--size", type=int, default=110, help="circle size in pixels")
    args = parser.parse_args()
    if WINDOWS:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)  # use real pixels on scaled displays
    camera = Camera(args.camera)
    camera.start()
    app = App(camera, args.size)
    app.root.mainloop()
    app.camera.stopping.set()
    app.camera.join(timeout=3)


if __name__ == "__main__":
    main()

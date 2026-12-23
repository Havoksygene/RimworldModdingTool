"""Webcam eye tracker: shows a see-through circle where you are looking.

Ctrl+Shift+F9  recalibrate
Ctrl+Shift+F10 quit          (Esc also quits during calibration)
"""
import argparse
import ctypes
import math
import os
import sys
import threading
import time
import tkinter as tk
from pathlib import Path
from tkinter import messagebox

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

# Calibration targets as fractions of the screen
GRID = [(x, y) for y in (0.05, 0.5, 0.95) for x in (0.05, 0.5, 0.95)]
TARGETS = [(0.5, 0.5)] + [p for p in GRID if p != (0.5, 0.5)] + [
    (x, y) for y in (0.275, 0.725) for x in (0.275, 0.725)]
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

    def __init__(self, features, targets, ridge=0.003):
        a = self._expand(np.asarray(features))
        penalty = np.eye(a.shape[1]) * ridge * len(a)
        penalty[0, 0] = 0
        self.weights = np.linalg.solve(a.T @ a + penalty, a.T @ np.asarray(targets))

    @staticmethod
    def _expand(f):
        x, y = (f[:, 0] + f[:, 2]) / 2, (f[:, 1] + f[:, 3]) / 2
        return np.column_stack([np.ones(len(f)), f, x * x, y * y, x * y])

    def predict(self, f):
        return (self._expand(f[None]) @ self.weights)[0]


class Smoother:
    """One Euro filter: steady while you fixate, quick when your eyes jump."""

    def __init__(self, min_cutoff=0.7, beta=2.5):
        self.min_cutoff, self.beta = min_cutoff, beta
        self.value = None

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
        self.root.withdraw()
        self.width, self.height = self.root.winfo_screenwidth(), self.root.winfo_screenheight()
        self.seen = 0.0
        self.keys_down = False
        self._make_circle()
        self._make_calibration()
        self.start_calibration()
        self.tick()

    def _make_circle(self):
        w = self.circle = tk.Toplevel(self.root, bg=self.KEY)
        w.overrideredirect(True)
        w.attributes("-topmost", True, "-alpha", 0.55)
        if WINDOWS:
            w.attributes("-transparentcolor", self.KEY)
        c = tk.Canvas(w, width=self.size, height=self.size, bg=self.KEY, highlightthickness=0)
        c.pack()
        edge = max(3, self.size // 16)
        c.create_oval(edge, edge, self.size - edge, self.size - edge, outline="#00d0ff", width=edge)
        self.hide_circle()
        w.update()
        if WINDOWS:
            # Let mouse clicks pass through, never take focus, stay out of Alt+Tab.
            user32 = ctypes.windll.user32
            user32.GetAncestor.restype = ctypes.c_void_p
            hwnd = ctypes.c_void_p(user32.GetAncestor(ctypes.c_void_p(w.winfo_id()), 2))
            style = user32.GetWindowLongW(hwnd, -20)
            # WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE
            user32.SetWindowLongW(hwnd, -20, style | 0x80000 | 0x20 | 0x80 | 0x8000000)

    def hide_circle(self):
        self.circle.geometry(f"+{-self.size * 4}+{-self.size * 4}")

    def _make_calibration(self):
        w = self.window = tk.Toplevel(self.root, bg="#202020")
        w.withdraw()
        w.overrideredirect(True)
        w.geometry(f"{self.width}x{self.height}+0+0")
        w.attributes("-topmost", True)
        w.bind("<Escape>", lambda _: self.quit())
        self.canvas = tk.Canvas(w, bg="#202020", highlightthickness=0)
        self.canvas.pack(fill="both", expand=True)

    def start_calibration(self):
        self.hide_circle()
        self.model = None
        self.smooth = Smoother()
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
        self.targets += [TARGETS[self.index]] * len(points)
        self.index, self.point, self.point_start = self.index + 1, [], now
        if self.index == len(TARGETS):
            self.model = GazeModel(self.features, self.targets)
            self.window.withdraw()

    def draw_dot(self, progress, face_visible):
        c = self.canvas
        c.delete("all")
        x, y = TARGETS[self.index][0] * self.width, TARGETS[self.index][1] * self.height
        r = 26 - 18 * progress
        c.create_oval(x - r, y - r, x + r, y + r, fill="#00d0ff", outline="")
        c.create_oval(x - 3, y - 3, x + 3, y + 3, fill="black", outline="")
        if not self.camera.ready:
            text = "Starting the camera...  this can take a moment"
        elif not face_visible:
            text = "Looking for your face...  sit facing the camera, with light on your face"
        elif self.index == 0:
            text = "Look at the dot and follow it with your eyes.  Esc = quit"
        else:
            return
        c.create_text(self.width / 2, self.height * 0.35, text=text, fill="white",
                      font=("Segoe UI", 18))

    last_face = 0.0

    def tick(self):
        if self.camera.error:
            self.window.withdraw()
            messagebox.showerror("Eye tracker", self.camera.error)
            return self.quit()
        if self.hotkeys():
            return
        now = time.monotonic()
        seen, features = self.camera.latest
        fresh, self.seen = seen != self.seen, seen
        if features is not None:
            self.last_face = seen
        if self.model is None:
            self.calibrate(now, fresh, features)
        elif fresh and features is not None:
            x, y = np.clip(self.smooth(self.model.predict(features), seen), 0, 1)
            self.circle.geometry(f"+{int(x * self.width - self.size / 2)}"
                                 f"+{int(y * self.height - self.size / 2)}")
        elif now - self.last_face > 1.0:
            self.hide_circle()
        self.root.after(10, self.tick)

    def hotkeys(self):
        """Global shortcuts. Returns True when quitting."""
        if not WINDOWS:
            return False
        down = lambda key: ctypes.windll.user32.GetAsyncKeyState(key) & 0x8000
        held = down(0x11) and down(0x10)  # Ctrl + Shift
        f9, f10 = held and down(0x78), held and down(0x79)
        if f10:
            self.quit()
            return True
        if f9 and not self.keys_down:
            self.start_calibration()
        self.keys_down = bool(f9)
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
    App(camera, args.size).root.mainloop()
    camera.stopping.set()
    camera.join(timeout=3)


if __name__ == "__main__":
    main()

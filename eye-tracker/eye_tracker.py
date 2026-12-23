"""Webcam eye tracker: shows a see-through circle where you are looking.

Ctrl+Shift+F7  follow the mouse pointer with your eyes, click to finish
Ctrl+Shift+F8  correct (look at the mouse pointer and click)
Ctrl+Shift+F9  calibrate
Ctrl+Shift+F10 quit
Esc cancels a calibration or correction.
"""
import argparse
import ctypes
import importlib.util
import json
import math
import os
import sys
import threading
import time
import tkinter as tk
from collections import deque
from pathlib import Path
from tkinter import colorchooser, messagebox, ttk

os.environ.setdefault("OPENCV_VIDEOIO_MSMF_ENABLE_HW_TRANSFORMS", "0")  # much faster camera start
import cv2
import mediapipe as mp
import numpy as np
from mediapipe.tasks.python import BaseOptions, vision

WINDOWS = sys.platform == "win32"
SETTINGS = Path(__file__).with_name("settings.json")
MODEL = Path(__file__).with_name("face_landmarker.task")

# Face-mesh points per eye: 5 for the iris, then 16 around the lids starting at one corner
# (the lid points 0 and 8 are the corners, 4 and 12 the middle of the lower and upper lid).
EYES = (
    [468, 469, 470, 471, 472,
     33, 7, 163, 144, 145, 153, 154, 155, 133, 173, 157, 158, 159, 160, 161, 246],
    [473, 474, 475, 476, 477,
     362, 382, 381, 380, 374, 373, 390, 249, 263, 466, 388, 387, 386, 385, 384, 398])
IRIS, LIDS = slice(0, 5), slice(5, 21)
BLINK = 0.12  # lid gap / eye width below this counts as closed
LOOK_SHAPES = slice(9, 23)  # MediaPipe's blink, look-direction, squint and wide-eye scores

def grid(n):
    """n x n dots in a zigzag, as fractions of the screen."""
    steps = [0.03 + 0.94 * i / (n - 1) for i in range(n)]
    return [(x, y) for row, y in enumerate(steps) for x in (steps if row % 2 == 0 else steps[::-1])]


# Calibration lengths: name -> dots to look at
LENGTHS = {
    "Short (about 20 s)": grid(3),
    "Normal (about 35 s)": grid(4),
    "Long (about 50 s)": grid(5),
    "Very long (about 1 min 40 s)": grid(5) + grid(5)[::-1],
}
DEFAULT_LENGTH = "Long (about 50 s)"
SETTLE = 0.9    # seconds for the eyes to reach a new dot
COLLECT = 1.0   # seconds of samples per dot
MIN_SAMPLES = 10

CAMERA_WAIT = 4.0  # seconds a camera gets to deliver its first picture
BACKENDS = ([("DirectShow", cv2.CAP_DSHOW), ("Media Foundation", cv2.CAP_MSMF)]
            if WINDOWS else [("default", cv2.CAP_ANY)])


def face_features(result, width, height):
    """(numbers describing eye direction and head pose, how open the eyes are)."""
    points = np.array([(p.x * width, p.y * height) for p in result.face_landmarks[0]])
    eyes = [points[index] for index in EYES]
    # Measure in a frame that turns and scales with the head: x runs from eye to eye.
    centers = [(eye[5] + eye[13]) / 2 for eye in eyes]
    across = centers[1] - centers[0]
    size = np.linalg.norm(across)
    across = across / size
    down = np.array([-across[1], across[0]])
    shape, gaps = [], []
    for eye, center in zip(eyes, centers):
        offset = (eye - center) / size
        shape += [offset @ across, offset @ down]
        gaps.append(np.linalg.norm(eye[9] - eye[17]) / np.linalg.norm(eye[5] - eye[13]))
    r = np.asarray(result.facial_transformation_matrixes[0])
    yaw = math.atan2(r[0, 2], r[2, 2])
    pitch = math.asin(max(-1.0, min(1.0, -r[1, 2])))
    # Fixed scales, so a head kept still in calibration doesn't get huge weights.
    head = [yaw / 0.2, pitch / 0.2, r[0, 3] / 10, r[1, 3] / 10, (r[2, 3] + 50) / 20]
    looks = [s.score / 0.2 for s in result.face_blendshapes[0][LOOK_SHAPES]]
    return np.concatenate([*(v / 0.02 for v in shape), head, looks]), sum(gaps) / 2


MESH = 103  # length of face_features(); anything after it comes from NeuralGaze


class NeuralGaze:
    """Optional second engine: the pretrained network of the GazeFollower project.

    It looks at the pictures of the face and both eyes instead of at outlines. Only the network
    file of the installed `gazefollower` package is used (license: CC BY-NC-SA 4.0).
    """

    @classmethod
    def load(cls):
        try:
            package = importlib.util.find_spec("gazefollower")
            if package is None:
                raise ImportError("gazefollower is not installed")
            network = Path(package.origin).parent / "res" / "model_weights" / "base.mnn"
            engine = cls(network)
            engine._run(*(np.zeros((n, n, 3), np.uint8) for n in (224, 112, 112)), np.zeros(12))
            return engine
        except Exception as e:
            print(f"Neural engine not available, using eye outlines only: {e}", flush=True)
            return None

    def __init__(self, network):
        import MNN
        self.mnn = MNN
        threads = max(1, min(4, (os.cpu_count() or 2) // 2))  # leave room for other programs
        runtime = MNN.nn.create_runtime_manager(
            ({"precision": "low", "backend": 0, "numThread": threads},))
        self.net = MNN.nn.load_module_from_file(
            str(network), ["face", "left", "right", "rect"], ["output_0"], runtime_manager=runtime)
        self.boxes = None

    def _run(self, face, left, right, rect):
        inputs = []
        for picture, size in ((face, 224), (left, 112), (right, 112)):
            picture = cv2.resize(picture, (size, size)).astype(np.float32) / 255
            if len(inputs) == 2:
                picture = cv2.flip(picture, 1)  # the network expects the right eye mirrored
            inputs.append((picture[None], (1, size, size, 3)))
        variables = []
        for data, shape in inputs:
            variable = self.mnn.expr.placeholder(shape, self.mnn.expr.NHWC)
            variable.write(np.ascontiguousarray(data))
            variables.append(variable)
        variable = self.mnn.expr.placeholder((1, 12))
        variable.write(rect.reshape(1, 12).astype(np.float32))
        output = self.net.onForward([*variables, variable])[0].read()
        return np.array(output, dtype=float).ravel()

    def __call__(self, rgb, landmarks):
        """The network's features, or None if the face is partly outside the picture."""
        height, width = rgb.shape[:2]
        p = np.array([(q.x * width, q.y * height) for q in landmarks])
        # Same crops as the network was trained with: x, y, width, height of face and eyes.
        low, high = np.clip(p.min(0), 0, None), np.minimum(p.max(0), (width, height))
        inset = ((high - low)[0] - (high - low)[1]) / 4
        low, high = low + [inset, -inset], high + [-inset, inset]
        boxes = [[*low, *(high - low)]]
        padding = 0.2 * abs(p[362, 0] - p[133, 0])
        for a, b in ((33, 133), (362, 263)):
            left, w = p[a, 0] - padding, p[b, 0] - p[a, 0] + 2 * padding
            boxes.append([left, (p[a, 1] + p[b, 1]) / 2 - 0.45 * w, w, 0.75 * w])
        boxes = np.array(boxes)
        if self.boxes is not None and np.abs(boxes - self.boxes).max() < 0.05 * width:
            boxes = 0.5 * boxes + 0.5 * self.boxes  # steadier crops
        self.boxes = boxes
        pictures, rect = [], []
        for i, (x, y, w, h) in enumerate(boxes.round().astype(int)):
            if i == 0:  # the face may touch the border of the picture, the eyes may not
                x, y, right, bottom = max(x, 0), max(y, 0), min(x + w, width), min(y + h, height)
                w, h = right - x, bottom - y
            if x < 0 or y < 0 or w < 5 or h < 5 or x + w > width or y + h > height:
                self.boxes = None
                return None
            pictures.append(rgb[y:y + h, x:x + w])
            rect += [w / width, h / height, x / width, y / height]
        return self._run(*pictures, np.array(rect))


class BlinkFilter:
    """Says when the eyes are too closed to trust, including the frames right after a blink."""

    def __init__(self):
        self.history = deque(maxlen=15)
        self.skip = 0

    def __call__(self, openness):
        self.history.append(openness)
        if openness < BLINK or openness < 0.65 * np.median(self.history):
            self.skip = 2
            return True
        self.skip -= 1
        return self.skip >= 0


def iris_position(features):
    """Iris centre relative to the eyelids, averaged over both eyes: (n, 2)."""
    shape = features[:, :84].reshape(-1, 2, 2, 21)  # sample, eye, x/y, point
    return (shape[..., IRIS].mean(-1) - shape[..., LIDS].mean(-1)).mean(1)


class GazeModel:
    """Ridge regression from face features to screen position (0..1)."""

    def __init__(self, features, targets, ridge, kind):
        self.kind = kind  # "outline", "curved" (plus squares of the iris position) or "neural"
        self.scale = 1
        if kind == "neural":
            self.scale = math.sqrt(features[:, MESH:].var(0).mean()) + 1e-9
        iris = iris_position(features)
        self.iris_mean, self.iris_scale = iris.mean(0), iris.std(0) / 2 + 1e-6
        a = self._expand(features)
        self.mean, self.target_mean = a.mean(0), targets.mean(0)
        a = a - self.mean
        self.weights = np.linalg.solve(a.T @ a + ridge * len(a) * np.eye(a.shape[1]),
                                       a.T @ (targets - self.target_mean))

    def _expand(self, f):
        if self.kind == "neural":
            return f[:, MESH:] / self.scale
        f = f[:, :MESH]
        if self.kind == "outline":
            return f
        x, y = ((iris_position(f) - self.iris_mean) / self.iris_scale).T
        return np.column_stack([f, x * x, y * y, x * y])

    def predict(self, f):
        return (self._expand(np.atleast_2d(f)) - self.mean) @ self.weights + self.target_mean


class AverageModel:
    """The mean of several models is steadier and more accurate than each alone.

    `offsets` is an optional (gaze points, shifts) map of what is still off in each area.
    """

    REACH = 0.15  # how far one offset point matters, as a fraction of the screen
    report = ""   # how the engines compared

    def __init__(self, models, offsets=None):
        self.models, self.offsets = models, offsets

    def predict(self, f):
        gaze = np.mean([m.predict(f) for m in self.models], axis=0)
        if self.offsets is not None:
            gaze = self.shift(gaze, *self.offsets)
        return gaze.squeeze()

    @classmethod
    def shift(cls, gaze, points, shifts):
        distance = ((gaze[:, None] - points[None]) ** 2).sum(-1)
        weight = np.exp(-distance / (2 * cls.REACH ** 2))
        # The +1 fades the shift out where nothing was measured.
        return gaze + weight @ shifts / (weight.sum(1, keepdims=True) + 1)


RIDGES = (1e-6, 1e-5, 1e-4, 1e-3, 1e-2, 1e-1, 1)


def held_out_guesses(a, targets, groups):
    """For every ridge, guesses for each group by a model that never saw that group."""
    a, middle = a - a.mean(0), targets.mean(0)
    targets = targets - middle
    stats = [(len(a[g]), a[g].sum(0), targets[g].sum(0), a[g].T @ a[g], a[g].T @ targets[g])
             for g in groups]
    total = [sum(parts) for parts in zip(*stats)]
    guesses = np.empty((len(RIDGES), *targets.shape))
    for g, own in zip(groups, stats):
        n, sum_a, sum_t, aa, at = (t - o for t, o in zip(total, own))
        values, vectors = np.linalg.eigh(aa - np.outer(sum_a, sum_a) / n)
        right = vectors.T @ (at - np.outer(sum_a, sum_t) / n)
        left = (a[g] - sum_a / n) @ vectors
        for i, ridge in enumerate(RIDGES):
            guesses[i][g] = left / (np.maximum(values, 0) + ridge * n) @ right + sum_t / n + middle
    return guesses


def fit_gaze(features, targets, groups, screen, use_offsets=False):
    """(model, average error, jitter), the last two in pixels.

    `groups` numbers the samples by dot, or by short stretch of following the pointer. Errors are
    measured on groups the model was not trained on, so they are honest estimates.
    """
    features, targets, groups = np.array(features), np.array(targets), np.array(groups)
    screen = np.array(screen)
    groups = [groups == g for g in np.unique(groups)]

    def misses(guesses):
        return np.array([np.median((targets - guesses)[g], axis=0) for g in groups])

    def error(missed):
        return float(np.linalg.norm(missed * screen, axis=1).mean())

    models, chosen = {}, {}
    for kind in ("outline", "curved") + (("neural",) if features.shape[1] > MESH else ()):
        expanded = GazeModel(features, targets, 1, kind)._expand(features)
        guesses = held_out_guesses(expanded, targets, groups)
        best = int(np.argmin([error(misses(g)) for g in guesses]))
        models[kind] = GazeModel(features, targets, RIDGES[best], kind)
        chosen[kind] = guesses[best]
    # Let the engines compete on this user's own eyes, alone and averaged.
    teams = {"outlines": ["outline", "curved"]}
    if "neural" in models:
        teams.update({"neural": ["neural"], "both": ["outline", "curved", "neural", "neural"]})
    results = {name: np.mean([chosen[k] for k in kinds], axis=0) for name, kinds in teams.items()}
    scores = {name: error(misses(g)) for name, g in results.items()}
    winner = min(scores, key=scores.get)
    guesses = results[winner]
    models = [models[k] for k in teams[winner]]
    report = ""
    if len(scores) > 1:
        report = f"Using {winner} (" + ", ".join(f"{k} {v:.0f}" for k, v in scores.items()) + " px)."
        print(report, flush=True)
    missed = misses(guesses)
    wobble = targets - guesses
    jitter = np.mean([np.linalg.norm((wobble[g] - wobble[g].mean(0)) * screen, axis=1).mean()
                      for g in groups])
    if not use_offsets:
        model = AverageModel(models)
        model.report = report
        return model, error(missed), float(jitter)
    points = np.array([np.median(guesses[g], axis=0) for g in groups])
    others = ~np.eye(len(points), dtype=bool)
    after = np.array([missed[i] + points[i] - AverageModel.shift(
        points[i:i + 1], points[others[i]], missed[others[i]])[0] for i in range(len(points))])
    model = AverageModel(models, (points, missed))
    model.report = report
    return model, error(after), float(jitter)


def match_pointer(looks, path, model):
    """Pair eye samples with where the pointer was: (features, targets, times).

    looks: [(time, features)], path: [(time, x, y)]. Eyes and pointer are never exactly in step
    and the camera adds delay, so the best time shift is searched for. Moments where the eyes
    were clearly elsewhere, or the pointer raced, are dropped.
    """
    path = np.array(path)
    times = np.array([t for t, _ in looks])
    features = np.array([f for _, f in looks])
    keep = (times > path[0, 0] + 0.5) & (times < path[-1, 0] - 0.3)
    times, features = times[keep], features[keep]
    if len(times) < 60:
        return None
    guess = np.column_stack([model.predict(features), np.ones(len(times))])

    def pointer(at):
        return np.column_stack([np.interp(at, path[:, 0], path[:, i]) for i in (1, 2)])

    best = None
    for lag in sorted(np.arange(-6, 7) * 0.05, key=abs):
        targets = pointer(times + lag)
        fit = np.linalg.lstsq(guess, targets, rcond=None)[0]
        miss = np.linalg.norm(guess @ fit - targets, axis=1)
        if best is None or np.median(miss) < best[0] * 0.98:
            best = (np.median(miss), lag, targets, miss)
    middle, lag, targets, miss = best
    speed = np.linalg.norm(pointer(times + lag + 0.05) - pointer(times + lag - 0.05), axis=1) / 0.1
    keep = (miss < 3 * middle + 1e-6) & (speed < 1.0)
    # Resting in one place must not outweigh the rest of the screen.
    cells = (np.clip(targets, 0, 0.999) * [12, 8]).astype(int) @ [1, 12]
    for cell in np.unique(cells[keep]):
        here = np.flatnonzero(keep & (cells == cell))
        if len(here) > 40:
            keep[here] = False
            keep[here[np.linspace(0, len(here) - 1, 40).astype(int)]] = True
    return (features[keep], targets[keep], times[keep]) if keep.sum() >= 60 else None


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


class Glide:
    """Moves a point towards its target like a damped spring: no jumps, no overshoot."""

    def __init__(self):
        self.position = self.target = np.array([0.5, 0.5])
        self.velocity = np.zeros(2)
        self.duration = 0.12

    def jump(self, target):
        self.position, self.target, self.velocity = target, target, np.zeros(2)

    def step(self, dt):
        w = 2 / self.duration
        offset = self.position - self.target
        pull = (self.velocity + w * offset) * dt
        decay = math.exp(-w * dt)
        self.velocity = (self.velocity - w * pull) * decay
        self.position = self.target + (offset + pull) * decay
        return self.position


class Fixation:
    """Keeps the circle still while the eyes rest on something, and lets it go when they move.

    Works in pixels. `jitter` is how much the tracking shakes for this user.
    """

    def __init__(self):
        self.jitter = 50.0
        self.level = 6
        self.reset()

    def reset(self):
        self.last, self.resting, self.shown = [], [], None

    def __call__(self, gaze):
        leave = (0.1 + 0.4 * self.level) * self.jitter   # further than this = the eyes moved
        ignore = 0.13 * self.level * self.jitter         # smaller drifts are not shown at all
        self.last = (self.last + [gaze])[-5:]
        center = np.mean(self.resting, axis=0) if self.resting else gaze
        if len(self.last) >= 3 and self._away(self.last[-3:], center) > 2 * leave:
            self.resting = self.last[-2:]
        elif len(self.last) == 5 and self._away(self.last, center) > leave:
            self.resting = self.last[-4:]
        else:
            self.resting = (self.resting + [gaze])[-30:]
        center = np.mean(self.resting, axis=0)
        if self.shown is None or np.linalg.norm(center - self.shown) > ignore:
            self.shown = center
        return self.shown

    @staticmethod
    def _away(samples, center):
        return np.linalg.norm(np.median(samples, axis=0) - center)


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
                output_facial_transformation_matrixes=True,
                output_face_blendshapes=True)
            with vision.FaceLandmarker.create_from_options(options) as detector:
                blinking = BlinkFilter()
                neural = NeuralGaze.load()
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
                        features, openness = face_features(result, frame.shape[1], frame.shape[0])
                        if blinking(openness):
                            features = None
                        elif neural:
                            extra = neural(rgb, result.face_landmarks[0])
                            features = None if extra is None else np.append(features, extra)
                    self.latest = (now, features)
        finally:
            cap.release()


DEFAULTS = {"style": "Ring", "color": "#00d0ff", "opacity": 30, "size": 110, "thickness": 6,
            "smoothness": 6}
LIMITS = {"opacity": (5, 100), "size": (30, 400), "thickness": (1, 40), "smoothness": (1, 10)}
STYLES = ("Ring", "Bubble", "Glow", "Disc")


def load_settings():
    settings = dict(DEFAULTS)
    try:
        saved = json.loads(SETTINGS.read_text())
        for key, (low, high) in LIMITS.items():
            settings[key] = min(high, max(low, int(saved.get(key, settings[key]))))
        if saved.get("style") in STYLES:
            settings["style"] = saved["style"]
        color = saved.get("color", "")
        if len(color) == 7 and color[0] == "#":
            int(color[1:], 16)
            settings["color"] = color
    except (OSError, ValueError, TypeError, AttributeError):
        pass  # no settings yet, or a damaged file: keep what was readable
    return settings


def circle_opacity(style, size, thickness):
    """Opacity (0..1) of every pixel of the circle, with smooth edges."""
    axis = np.arange(size) - (size - 1) / 2
    d = np.hypot(axis[:, None], axis[None, :])
    radius = size / 2 - 1
    thickness = min(thickness, radius)
    disc = np.clip(radius - d + 0.5, 0, 1)
    ring = np.clip(thickness / 2 - np.abs(d - (radius - thickness / 2)) + 0.5, 0, 1)
    if style == "Ring":
        return ring
    if style == "Bubble":
        return np.maximum(ring, disc * (0.1 + 0.35 * np.minimum(d / radius, 1) ** 3))
    if style == "Glow":
        return np.clip(1 - (d / radius) ** 2, 0, 1) ** 2
    return disc


class WindowsCircle:
    """A click-through window with real per-pixel transparency."""

    class Blend(ctypes.Structure):
        _fields_ = [(n, ctypes.c_ubyte) for n in ("op", "flags", "alpha", "format")]

    class Point(ctypes.Structure):
        _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]

    class BitmapInfo(ctypes.Structure):
        _fields_ = [("size", ctypes.c_uint32), ("width", ctypes.c_int32),
                    ("height", ctypes.c_int32), ("planes", ctypes.c_uint16),
                    ("bits", ctypes.c_uint16), ("rest", ctypes.c_uint32 * 7)]

    def __init__(self, root):
        ptr, num = ctypes.c_void_p, ctypes.c_int
        self.user, self.gdi = ctypes.WinDLL("user32"), ctypes.WinDLL("gdi32")
        for f, result, args in (
                (self.user.CreateWindowExW, ptr, [ctypes.c_uint32, ctypes.c_wchar_p,
                 ctypes.c_wchar_p, ctypes.c_uint32, num, num, num, num, ptr, ptr, ptr, ptr]),
                (self.user.UpdateLayeredWindow, num,
                 [ptr, ptr, ptr, ptr, ptr, ptr, ctypes.c_uint32, ptr, ctypes.c_uint32]),
                (self.user.ShowWindow, num, [ptr, num]),
                (self.user.SetWindowPos, num, [ptr, ptr, num, num, num, num, ctypes.c_uint32]),
                (self.gdi.CreateCompatibleDC, ptr, [ptr]),
                (self.gdi.CreateDIBSection, ptr, [ptr, ptr, ctypes.c_uint32, ptr, ptr,
                                                  ctypes.c_uint32]),
                (self.gdi.SelectObject, ptr, [ptr, ptr]),
                (self.gdi.DeleteObject, num, [ptr])):
            f.restype, f.argtypes = result, args
        # LAYERED | TRANSPARENT (clicks pass through) | TOPMOST | TOOLWINDOW | NOACTIVATE, POPUP
        self.hwnd = self.user.CreateWindowExW(0x80000 | 0x20 | 0x8 | 0x80 | 0x8000000, "Static",
                                              "Gaze circle", 0x80000000, 0, 0, 1, 1,
                                              None, None, None, None)
        self.dc = self.gdi.CreateCompatibleDC(None)
        self.bitmap = None
        self.visible = False

    def draw(self, look):
        size = self.size = look["size"]
        alpha = circle_opacity(look["style"], size, look["thickness"]) * look["opacity"] / 100
        red, green, blue = (int(look["color"][i:i + 2], 16) for i in (1, 3, 5))
        pixels = (alpha[..., None] * [blue, green, red, 255] + 0.5).astype(np.uint8).tobytes()
        info = self.BitmapInfo(40, size, -size, 1, 32)
        bits = ctypes.c_void_p()
        bitmap = self.gdi.CreateDIBSection(self.dc, ctypes.byref(info), 0, ctypes.byref(bits),
                                           None, 0)
        if not bitmap:
            return
        ctypes.memmove(bits, pixels, len(pixels))
        self.gdi.SelectObject(self.dc, bitmap)
        if self.bitmap:
            self.gdi.DeleteObject(self.bitmap)
        self.bitmap = bitmap

    def show(self, x, y, fade):
        """Centre the circle on x, y; fade is 0 (gone) to 1."""
        if fade <= 0:
            if self.visible:
                self.user.ShowWindow(self.hwnd, 0)
                self.visible = False
            return
        place = self.Point(round(x - self.size / 2), round(y - self.size / 2))
        self.user.UpdateLayeredWindow(
            self.hwnd, None, ctypes.byref(place), ctypes.byref(self.Point(self.size, self.size)),
            self.dc, ctypes.byref(self.Point(0, 0)), 0,
            ctypes.byref(self.Blend(0, 0, round(255 * fade), 1)), 2)
        if not self.visible:
            self.user.ShowWindow(self.hwnd, 8)  # show without taking focus
            # Back on top of other topmost windows; keep size and place, don't activate.
            self.user.SetWindowPos(self.hwnd, -1, 0, 0, 0, 0, 0x1 | 0x2 | 0x10)
            self.visible = True


class SimpleCircle:
    """Plain version for other systems."""

    def __init__(self, root):
        self.window = tk.Toplevel(root)
        self.window.overrideredirect(True)
        self.window.attributes("-topmost", True)
        self.canvas = tk.Canvas(self.window, bg="black", highlightthickness=0)
        self.canvas.pack()
        self.window.withdraw()
        self.visible = False

    def draw(self, look):
        size, edge = look["size"], look["thickness"]
        self.size, self.opacity = size, look["opacity"] / 100
        self.canvas.config(width=size, height=size)
        self.canvas.delete("all")
        self.canvas.create_oval(edge, edge, size - edge, size - edge, outline=look["color"],
                                width=edge, fill="" if look["style"] == "Ring" else look["color"])

    def show(self, x, y, fade):
        if (fade > 0) != self.visible:
            self.visible = fade > 0
            (self.window.deiconify if self.visible else self.window.withdraw)()
        if self.visible:
            self.window.attributes("-alpha", self.opacity * fade)
            self.window.geometry(f"+{round(x - self.size / 2)}+{round(y - self.size / 2)}")


class App:
    def __init__(self, camera):
        self.camera = camera
        self.look = load_settings()
        self.root = tk.Tk()
        self.width, self.height = self.root.winfo_screenwidth(), self.root.winfo_screenheight()
        self.mode = "track"  # or "calibrate" / "correct" / "follow"
        self.model, self.error = None, 0
        self.corrections = Corrections()
        self.fixation = Fixation()
        self.glide = Glide()
        self.fade = 0.0  # 0 = circle hidden, 1 = fully shown
        self.last_tick = time.monotonic()
        self.preview_until = 0.0
        self.redraw = False
        self.save_job = None
        self.recent = deque(maxlen=60)  # (time, features) of the last moments
        self.seen = self.last_face = 0.0
        self.keys_down = set()
        self.note = ""
        self._make_panel()
        self.circle = (WindowsCircle if WINDOWS else SimpleCircle)(self.root)
        self.circle.draw(self.look)
        self.set_smoothness()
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

        self.correct_button = ttk.Button(f, text="Correct a spot: look at it and click",
                                         command=self.start_correction)
        self.correct_button.grid(row=4, columnspan=2, sticky="ew", pady=(4, 0))
        self.follow_button = ttk.Button(f, text="Follow the pointer: improves the whole screen",
                                        command=self.start_follow)
        self.follow_button.grid(row=3, columnspan=2, sticky="ew")
        self.clear_button = ttk.Button(f, text="Remove corrections", command=self.clear_corrections)
        self.clear_button.grid(row=5, columnspan=2, sticky="ew", pady=(4, 14))

        box = ttk.LabelFrame(f, text="Circle", padding=10)
        box.grid(row=6, columnspan=2, sticky="ew")
        box.columnconfigure(1, weight=1)
        ttk.Label(box, text="Style").grid(row=0, column=0, sticky="w")
        self.style = tk.StringVar(value=self.look["style"])
        styles = ttk.Combobox(box, textvariable=self.style, values=STYLES, state="readonly")
        styles.grid(row=0, column=1, sticky="ew", padx=(12, 0))
        styles.bind("<<ComboboxSelected>>", lambda _: self.set_look("style", self.style.get()))
        ttk.Label(box, text="Color").grid(row=1, column=0, sticky="w")
        self.swatch = tk.Button(box, bg=self.look["color"], activebackground=self.look["color"],
                                relief="flat", command=self.pick_color)
        self.swatch.grid(row=1, column=1, sticky="ew", padx=(12, 0), pady=6)
        self.sliders = {}
        for row, (key, (low, high)) in enumerate(LIMITS.items(), 2):
            ttk.Label(box, text=key.capitalize()).grid(row=row, column=0, sticky="w", pady=3)
            slider = self.sliders[key] = ttk.Scale(
                box, from_=low, to=high, value=self.look[key],
                command=lambda v, key=key: self.set_look(key, round(float(v))))
            slider.grid(row=row, column=1, sticky="ew", padx=(12, 0))
        ttk.Button(box, text="Reset to default", command=self.reset_look).grid(
            row=9, columnspan=2, sticky="ew", pady=(8, 0))
        ttk.Label(f, foreground="gray40", justify="left",
                  text="Ctrl+Shift+  F7 follow   F8 correct   F9 calibrate   F10 quit").grid(
            row=7, columnspan=2, sticky="w", pady=(14, 0))

    # ---- circle look ----

    def set_look(self, key, value):
        if self.look[key] == value:
            return
        self.look[key] = value
        if key == "smoothness":
            self.set_smoothness()
        else:
            self.redraw = True  # done once per frame, however fast a slider moves
        self.preview_until = time.monotonic() + 1.5
        if self.save_job:
            self.root.after_cancel(self.save_job)
        self.save_job = self.root.after(500, self.save_look)

    def set_smoothness(self):
        level = self.look["smoothness"]
        self.fixation.level = level
        self.glide.duration = 0.02 + 0.02 * level

    def pick_color(self):
        color = colorchooser.askcolor(self.look["color"], parent=self.root, title="Circle color")[1]
        if color:
            self.swatch.config(bg=color, activebackground=color)
            self.set_look("color", color)

    def reset_look(self):
        for key, value in DEFAULTS.items():
            self.set_look(key, value)
        for key, slider in self.sliders.items():
            slider.set(DEFAULTS[key])
        self.style.set(DEFAULTS["style"])
        self.swatch.config(bg=DEFAULTS["color"], activebackground=DEFAULTS["color"])

    def save_look(self):
        self.save_job = None
        try:
            SETTINGS.write_text(json.dumps(self.look, indent=1))
        except OSError as e:
            self.note = f"Couldn't save the settings: {e.strerror}"

    def animate(self, now, tracking):
        """Move and fade the circle a little; runs on every screen refresh or so."""
        dt, self.last_tick = min(now - self.last_tick, 0.1), now
        if self.redraw:
            self.redraw = False
            self.circle.draw(self.look)
        preview = self.mode == "track" and not tracking and now < self.preview_until
        if preview:
            self.glide.jump(np.array([0.5, 0.5]))
        if self.mode != "track":
            self.fade = 0.0  # must not distract while calibrating or correcting
        else:
            self.fade = min(1.0, max(0.0, self.fade + (dt if tracking or preview else -dt) / 0.25))
        x, y = self.glide.step(dt)
        self.circle.show(x * self.width, y * self.height, self.fade)

    # ---- full-screen windows ----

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
        self.map = tk.Canvas(w, bg="black", highlightthickness=0)
        self.map.pack(fill="both", expand=True)
        h = self.hint = tk.Toplevel(self.root, bg="#202020")
        h.withdraw()
        h.overrideredirect(True)
        h.attributes("-topmost", True)
        self.hint_text = tk.StringVar()
        tk.Label(h, textvariable=self.hint_text, bg="#202020", fg="white", padx=20, pady=10,
                 font=("Segoe UI", 14)).pack()
        for window in (w, h):
            window.bind("<Button-1>", self.shade_click)
            window.bind("<Button-3>", lambda _: self.back_to_tracking("Cancelled."))

    def back_to_tracking(self, note=""):
        self.window.withdraw()
        self.shade.withdraw()
        self.hint.withdraw()
        self.fixation.reset()
        self.mode, self.note = "track", note

    # ---- correction ----

    def open_shade(self, mode, text):
        self.mode = mode
        self.map.delete("all")
        self.shade.deiconify()
        self.shade.lift()
        self.shade.focus_force()
        self.hint_text.set(text)
        self.place_hint()
        self.hint.deiconify()
        self.hint.lift()

    def place_hint(self):
        """Top of the screen, or the bottom while the pointer is near the top."""
        self.hint.update_idletasks()
        low = self.root.winfo_pointery() < self.height * 0.3
        self.hint.geometry(f"+{(self.width - self.hint.winfo_reqwidth()) // 2}"
                           f"+{self.height - self.hint.winfo_reqheight() - 60 if low else 20}")

    def shade_click(self, event):
        if self.mode == "correct":
            self.correction_click(event)
        elif self.mode == "follow":
            self.finish_follow()

    def start_correction(self):
        if self.model is not None and self.mode == "track":
            self.open_shade("correct", "Move the mouse to a spot, look at the pointer, then click."
                                       "  Esc = cancel")

    def correction_click(self, event):
        now = time.monotonic()
        looks = [f for t, f in self.recent if now - t < 0.5]
        if len(looks) < 4:
            self.hint_text.set("I couldn't see your eyes. Keep looking at the pointer and click again.")
            return
        raw = np.median(self.model.predict(np.array(looks)), axis=0)
        self.corrections.add(raw, (event.x_root / self.width, event.y_root / self.height))
        self.back_to_tracking("Correction added.")

    # ---- following the pointer ----

    MAP = (8, 5)  # areas shown while following

    def start_follow(self):
        if self.model is None or self.mode != "track":
            return
        self.looks, self.path = [], []
        self.visits = np.zeros(self.MAP, int)
        self.open_shade("follow", "")

    def follow(self, now, fresh, features):
        """Record eyes and pointer; areas light up once they have enough samples."""
        x, y = self.root.winfo_pointerxy()
        x, y = min(max(x / self.width, 0), 1), min(max(y / self.height, 0), 1)
        self.path.append((now, x, y))
        if fresh and features is not None:
            self.looks.append((self.seen, features))
            columns, rows = self.MAP
            i, j = min(int(x * columns), columns - 1), min(int(y * rows), rows - 1)
            self.visits[i, j] += 1
            if self.visits[i, j] == 12:
                w, h = self.width / columns, self.height / rows
                self.map.create_rectangle(i * w, j * h, (i + 1) * w, (j + 1) * h,
                                          fill="#007040", outline="")
        done = (self.visits >= 12).mean()
        if now - self.last_face > 1.0:
            text = "I can't see your face."
        elif done < 1:
            text = ("Move the mouse slowly over the whole screen and keep looking at the pointer."
                    f"  {done:.0%} covered.  Click to finish, Esc = cancel")
        else:
            text = "Whole screen covered. Click to finish, or go on for more accuracy."
        if text != self.hint_text.get():
            self.hint_text.set(text)
        self.place_hint()

    def finish_follow(self):
        matched = match_pointer(self.looks, self.path, self.model) if self.looks else None
        if matched is None:
            self.back_to_tracking("Not enough to learn from. Follow slowly for at least 20 seconds.")
            return
        self.hint_text.set("Working...")
        self.hint.update_idletasks()
        features, targets, times = matched
        # Short stretches of time play the role that dots have in calibration.
        stretch = max(0.5, (times[-1] - times[0]) / 40)
        groups = max(self.groups) + 1 + ((times - times[0]) / stretch).astype(int)
        self.features += list(features)
        self.targets += [tuple(t) for t in targets]
        self.groups += groups.tolist()
        self.followed = True
        self.learn()
        self.back_to_tracking("Learned from the pointer. You can repeat this to improve further.")

    def learn(self):
        self.model, self.error, self.fixation.jitter = fit_gaze(
            self.features, self.targets, self.groups, (self.width, self.height), self.followed)
        self.corrections = Corrections()

    def clear_corrections(self):
        self.corrections = Corrections()
        self.note = "Corrections removed."

    # ---- calibration ----

    def start_calibration(self):
        if self.mode != "track":
            return
        self.mode = "calibrate"
        self.dots = LENGTHS[self.length.get()]
        self.new_samples = []  # (features, dot)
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
        self.new_samples += [(p, self.dots[self.index]) for p in points]
        self.index, self.point, self.point_start = self.index + 1, [], now
        if self.index == len(self.dots):
            self.features = [f for f, _ in self.new_samples]
            self.targets = [dot for _, dot in self.new_samples]
            self.groups = [self.dots.index(dot) for dot in self.targets]
            self.followed = False
            self.learn()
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
            self.circle.show(0, 0, 0)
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
        elif self.mode == "follow":
            self.follow(now, fresh, features)
        elif self.mode == "track" and self.model is not None and fresh and features is not None:
            gaze = self.corrections.apply(self.model.predict(features))
            screen = np.array([self.width, self.height])
            target = np.clip(self.fixation(gaze * screen) / screen, 0, 1)
            if self.fade == 0:
                self.glide.jump(target)
            self.glide.target = target
        self.animate(now, self.model is not None and now - self.last_face < 1.0)
        self.update_panel(now)
        self.root.after(5, self.tick)

    def update_panel(self, now):
        if not self.camera.ready:
            text = "Starting the camera..."
        elif now - self.last_face > 1.0:
            text = "I can't see your face."
        elif self.model is None:
            text = "Ready. Press Calibrate to begin."
        else:
            text = f"Tracking. Average error about {self.error:.0f} pixels."
            if self.model.report:
                text += f"\n{self.model.report}"
            if self.corrections.items:
                text += f" Corrections: {len(self.corrections.items)}."
        text = f"{text}\n{self.note}"
        if text != self.status.get():
            self.status.set(text)
        for button in (self.follow_button, self.correct_button):
            button.state(["disabled" if self.model is None else "!disabled"])
        self.clear_button.state(["!disabled" if self.corrections.items else "disabled"])

    def hotkeys(self):
        """Global shortcuts. Returns True when quitting."""
        if not WINDOWS:
            return False
        down = lambda key: ctypes.windll.user32.GetAsyncKeyState(key) & 0x8000
        held = down(0x11) and down(0x10)  # Ctrl + Shift
        keys = {key for key in (0x76, 0x77, 0x78, 0x79) if held and down(key)}
        pressed, self.keys_down = keys - self.keys_down, keys
        if 0x79 in pressed:
            self.quit()
            return True
        if 0x78 in pressed:
            self.start_calibration()
        elif 0x77 in pressed:
            self.start_correction()
        elif 0x76 in pressed:
            self.start_follow()
        return False

    def quit(self):
        if self.save_job:
            self.save_look()
        self.camera.stopping.set()
        self.root.destroy()


def main():
    parser = argparse.ArgumentParser(description="Shows a circle where you look.")
    parser.add_argument("--camera", type=int, help="camera number (default: first one that works)")
    args = parser.parse_args()
    if WINDOWS:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)  # use real pixels on scaled displays
        ctypes.windll.winmm.timeBeginPeriod(1)  # fine timers, for a fluid circle
    camera = Camera(args.camera)
    camera.start()
    app = App(camera)
    app.root.mainloop()
    app.camera.stopping.set()
    app.camera.join(timeout=3)


if __name__ == "__main__":
    main()

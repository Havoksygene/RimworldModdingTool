# Eye tracker

Shows a see-through circle on your screen where you are looking, using a normal webcam.
Clicks go through the circle, so you can keep using the PC as usual.

1. Install 64-bit [Python](https://www.python.org/downloads/) if you don't have it.
2. Double-click `run.bat`. The first start installs what it needs.
3. Press **Calibrate** and follow the dot with your eyes. The circle then appears.

In the window you can:

- **Calibration length**: longer uses more dots and is usually more accurate. The window shows the
  average error afterwards, so you can compare.
- **Follow the pointer**: after calibrating, move the mouse slowly over the whole screen, borders
  included, while looking at the pointer. Covered areas turn green. Click to finish. This improves
  accuracy everywhere and fixes offsets that differ between areas. Repeat it to improve further.
- **Correct a spot**: if the circle is off somewhere, press it, move the mouse to a spot, look at the pointer
  and click. Repeat in different places if needed. A new calibration or following the pointer
  starts without corrections.
- **Circle**: choose the style (ring, bubble, glow or disc), color, opacity, size and thickness.
  These are remembered.
- **Smoothness**: higher keeps the circle calmer and glides more softly, but it ignores
  smaller eye movements and follows more slowly.

| Shortcut | |
|---|---|
| Ctrl+Shift+F7 | Follow the pointer |
| Ctrl+Shift+F8 | Correct |
| Ctrl+Shift+F9 | Calibrate |
| Ctrl+Shift+F10 | Quit |

Webcam tracking is approximate: expect the circle to be near what you look at, not exactly on it.
For the best result, light your face from the front, keep your head fairly still, and calibrate again
if you move. It works on the main monitor. The video stays on your PC and is never saved.

Option: `run.bat --camera 1` uses camera number 1 if the wrong one is picked (they count from 0).

`face_landmarker.task` is Google's MediaPipe face model (Apache 2.0).

## Two engines

After calibrating, the app tests two ways of reading your eyes and keeps what works best for you:

- **outlines**: the shape of the eyes and position of the irises, from MediaPipe.
- **neural**: the pretrained network of [GazeFollower](https://github.com/GanchengZhu/GazeFollower),
  which `run.bat` downloads from PyPI. It is licensed CC BY-NC-SA 4.0: **not for commercial use**.

To use only the first one, run `.venv\Scripts\pip uninstall gazefollower`.

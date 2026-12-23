# Eye tracker

Shows a see-through circle on your screen where you are looking, using a normal webcam.
Clicks go through the circle, so you can keep using the PC as usual.

1. Install 64-bit [Python](https://www.python.org/downloads/) if you don't have it.
2. Double-click `run.bat`. The first start installs what it needs.
3. Follow the dot with your eyes (about 30 seconds). The circle then appears.

| Shortcut | |
|---|---|
| Ctrl+Shift+F9 | Calibrate again |
| Ctrl+Shift+F10 | Quit |

Webcam tracking is approximate: expect the circle to be near what you look at, not exactly on it.
For the best result, light your face from the front, keep your head fairly still, and calibrate again
if you move. It works on the main monitor. The video stays on your PC and is never saved.

Options: `run.bat --camera 1` uses camera number 1 if the wrong one is picked (they count from 0), `run.bat --size 160` changes the circle size.

`face_landmarker.task` is Google's MediaPipe face model (Apache 2.0).

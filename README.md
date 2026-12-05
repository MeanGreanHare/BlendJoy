# BlendJoy

Includes a visual controller view (a graphical layout of your controller that lights up as you use it, with tabs, pictures, text and drawing), named and colour-coded banks, controller presets, and trigger axes.

Map joystick, gamepad, wheel and throttle inputs to Blender drivers, so you can animate and control properties live with a physical controller.

BlendJoy is a Blender 5.x extension for Windows and Linux. It reads controllers through [pygame-ce](https://pyga.me/) (the maintained fork of pygame, SDL2) and publishes each input as a value that ordinary Blender drivers can read. No scripting or "Auto Run Python Scripts" is needed.

> Status: early release (0.7.0). Expect rough edges, and please report what you find.

## Features

- **Axes, buttons and hats** mapped to any property that can have a driver.
- **Right-click to drive:** right-click a property, choose *Drive with New Joystick Input*, move a control, done. Vector properties get a driver only on the component you clicked.
- **Learn mode** detects whichever axis or button you move.
- **Button pairs:** two buttons as one input, one pushing the value positive and the other negative, with the hat's Absolute, Speed and Increment modes.
- **Aliases:** give each controller an alias in the collapsible Devices section; Learn then names mappings after it (Stick.B6).
- **Multi-source:** one mapping built from two complete inputs side by side (each with its own settings, ranges and button modes), combined by average, add, subtract, multiply, lower or higher.
- **Advanced input:** pair any two axes, buttons or hats into one input (average, add, subtract, multiply, lower, higher), mixed and matched.
- **Actions:** keyframe all driven values with a controller button, and jump the timeline forward or back by a set number of frames with a button or hat.
- **Per-mapping tuning:** dead zone, invert, full or half axis range, output range, and hold, momentary (pulse), toggle or increment buttons.
- **Response curves** for axes (slow start, fast start, S-curve) and **timed ramps with easing** for buttons and hats.
- **Wave generator:** sine, triangle, square, sawtooth and random waves, started by a button or running continuously, with amplitude and frequency optionally controlled by another input.
- **Banks:** a button switches the same physical axes between different sets of mappings, with optional jump prevention.
- **Controller profiles:** save and load a mapping set for each controller, with optional auto-load when the controller connects.
- **Live monitor** of every axis, button and hat.
- **Performance stats** (inside the Live Monitor section) to see whether the plugin or Blender is the bottleneck.

See [`BlendJoy_Guide.txt`](BlendJoy_Guide.txt) for the full user guide.

## Requirements

- Blender 5.0 or newer
- Windows (x64) or Linux (x64)
- pygame-ce, available to Blender's Python (see below)
- A controller supported by SDL2

## Installation

1. On the Github page, click Code, and then Download Zip
2. Drag the downloaded Zip folder into Blender and activate
3. The add-on appears under the Scene section in the Properties view.
4. Check the box for the add-on.
5. A red button will appear if Pygame-ce is missing.  Click that to install it, and then restart Blender.

## Advanced installation (ignore if the above worked)

1. Get pygame-ce into Blender, using any of these methods:
   - **Install button:** enable BlendJoy's checkbox in the panel; if pygame-ce is missing, click **Install pygame-ce** (needs internet, downloads from PyPI).
   - **Bundled wheel:** download the pygame-ce wheel (`pygame_ce-...whl`) for your Blender's Python version and platform into `wheels/`, and make sure the file names match the `wheels` list in `blender_manifest.toml`. Check Blender's Python with `import sys; print(sys.version)` (Python 3.13 uses the `cp313` wheels).
   - **Install into Blender's Python:** in Blender's Python Console:

     ```python
     import subprocess, sys, bpy
     target = bpy.utils.user_resource('SCRIPTS', path="modules", create=True)
     subprocess.check_call([sys.executable, "-m", "ensurepip"])
     subprocess.check_call([sys.executable, "-m", "pip", "install",
                            "pygame-ce", "--target", target])
     ```

     then restart Blender. Do not have both `pygame` and `pygame-ce` installed; remove one. If you use this method, remove the `wheels` entry from `blender_manifest.toml`.
2. Build the extension from this folder:

   ```
   blender --command extension build
   ```

   Or simply zip the folder contents.
3. In Blender: **Preferences > Get Extensions > Install from Disk**, and choose the zip.

On Linux, Blender needs read access to `/dev/input/*`. If no devices appear, add your user to the `input` group or add a udev rule. Flatpak and Snap builds usually block device access.

## Note

On Linux, Blender needs read access to `/dev/input/*`. If no devices appear, add your user to the `input` group or add a udev rule. Flatpak and Snap builds usually block device access.

## Quick start

1. Open **Properties > Scene > BlendJoy** and tick the header checkbox.
2. Right-click any property and choose **Drive with New Joystick Input**.
3. Move an axis or press a button on your controller.

## Contributing and bug reports

Issues and pull requests are welcome. When reporting a problem, please include your Blender version, operating system, controller model, and any messages from Blender's terminal.

## License

BlendJoy is licensed under the **GNU General Public License v3.0 or later** (`GPL-3.0-or-later`). See [`LICENSE`](LICENSE).

BlendJoy uses third-party software that is not part of this repository:

- **pygame-ce** is licensed under the LGPL 2.1. The notice and source links are in `THIRD_PARTY_NOTICES.txt`; the license texts are in `licenses/`.
- **SDL2**, which is bundled inside pygame-ce's wheels, is licensed under the zlib license.

If you redistribute pygame-ce wheels together with BlendJoy, include their license notices.

## Project layout

The add-on is split into small modules (lowest layer first; each imports only from layers above it in this list):

| Module | Contents |
| --- | --- |
| `common.py` | shared runtime state, constants, carrier (Text datablock) helpers |
| `drivers.py` | creating drivers and finding the hovered property |
| `profiles.py` | controller profiles (JSON files) and auto-load |
| `devices.py` | pygame / SDL device handling, Learn detection |
| `processing.py` | dead zone, curves, ramps, wave generator |
| `banks.py` | bank switching |
| `keying.py` | keyframe actions, record while playing, frame jumps |
| `migrations.py` | one-time migrations of older files |
| `props.py` | property groups and their update callbacks |
| `tick.py` | the polling timer |
| `operators.py` | operators |
| `ui.py` | panels and lists |
| `__init__.py` | registration |

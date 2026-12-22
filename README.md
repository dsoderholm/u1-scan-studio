# U1 Scan Studio

3D scanning with the Snapmaker U1's built-in camera. You print a small turntable once. During a scan the nozzle
turns it, and the camera photographs the object from every side. The app then builds a printable 3D model
(STL / OBJ / colored PLY), or a 4 color 3MF ready for Snapmaker Orca.

No extra hardware: no motor, no electronics. Just the printer, two printed parts and a PC.

Windows 10/11, 64-bit, or Linux x86_64 (Ubuntu 22.04 or newer, Debian 12, Fedora 36 or similar).

**Building the 3D model needs an NVIDIA graphics card** (CUDA; tested down to 4 GB), **or on Linux an AMD one**
(ROCm, see [AMD graphics cards](#amd-graphics-cards-linux)).

<p align="center">
  <img src="docs/media/scan_timelapse.gif" height="300" alt="The U1 camera's view during a scan, with the markers and the disc the app tracks in each photo">
  <img src="docs/media/robot_spin.gif" height="300" alt="The 3D model built from that scan">
</p>
<p align="center"><sub>Left: the U1 camera's photos during a scan (12 views, 7 heights each) and what the app reads from each one:
markers (green), the 24 drive pockets (orange), the disc's centre and angle (yellow).
Right: the model it built.</sub></p>

<p align="center">
  <img src="docs/media/turntable_stroke_real.gif" height="240" alt="Recorded with the U1's camera: the bed rises to the toolhead, the disc and the figure turn 15 degrees, the bed lowers">
  <img src="docs/media/turntable_routine.gif" height="240" alt="The same stroke drawn with the toolhead see-through: the nozzle dips into a pocket, pushes the disc 15 degrees, lifts, returns">
</p>
<p align="center"><sub>How the printer turns the disc. Left: one stroke recorded with the U1's own camera (1.5× speed). Right: the same
stroke with the toolhead drawn see-through: the cold nozzle dips into a pocket on the rim, pushes the disc 15°, lifts,
and goes back to the next pocket.</sub></p>

## Example scans

Scanned with the U1's built-in camera at **Standard** detail (about 14 min of scanning, then 15 to 23 min of model
building). Raw results, not edited afterwards.

| The object, as the U1 camera sees it | The 3D model | |
|:---:|:---:|---|
| <img src="docs/media/robot_photo.jpg" width="260"> | <img src="docs/media/robot_spin.gif" width="260"> | **Small robot figure**, 13 × 16 × 10 cm. Thin wings, a sword and a lance. Built on an RTX 3050 Mobile (4 GB) in 23 min. |
| <img src="docs/media/figure_photo.jpg" width="260"> | <img src="docs/media/figure_spin.gif" width="260"> | **Jointed figure**, 16 cm tall. Built on an RTX 3080 Ti in 14 min. |
| <img src="docs/media/dog_photo.jpg" width="260"> | <img src="docs/media/dog_spin.gif" width="260"> | **Plush dog with a guitar**, 16 × 17 × 11 cm. |
| <img src="docs/media/cup_photo.jpg" width="260"> | <img src="docs/media/cup_spin.gif" width="260"> | **Cup**, 9 × 9 × 20 cm. |
| <img src="docs/media/clown_photo.jpg" width="260"> | <img src="docs/media/clown_spin.gif" width="260"> | **Small clown figure**, 9 × 6 × 4 cm. |

### Where it struggles

| The object | The 3D model | |
|:---:|:---:|---|
| <img src="docs/media/globe_photo.jpg" width="200"> | <img src="docs/media/globe_model.jpg" width="200"> | **Transparent:** a figure inside a clear plastic globe. The globe is mostly there, with holes where the camera saw through it. |
| <img src="docs/media/acrylic_photo.jpg" width="200"> | <img src="docs/media/acrylic_model.jpg" width="200"> | **Thin and clear:** an acrylic stand. Flat clear sheets give the camera almost nothing to match. Failed. |
| <img src="docs/media/pot_photo.jpg" width="200"> | <img src="docs/media/pot_model.jpg" width="200"> | **Part on a thin spring:** the pot and leaves came out well, the crocheted figure on top is missing. |

Shiny and very dark objects are harder too. Exposure brackets (extended firmware) help with shiny ones.

## The turntable

Two printed parts, no hardware: a disc with a dense pattern of ArUco markers, and a base that sits on the bed's two
pins (PEI sheet off). Both can be printed from the app (about 6.5 h, 245 g).

<p align="center"><img src="docs/media/turntable_parts.jpg" width="60%" alt="The two printed parts: the marker disc above its base"></p>
<p align="center"><sub>The two parts (disc lifted off its base).</sub></p>

The nozzle turns it (animations at the top): cold, it dips 2 mm into one of the 24 pockets on the rim, pushes the
disc 15° along, lifts, and goes back to the next pocket. Over 110 measured strokes the error against the wanted angle
was a median 0.035°, worst 0.16°.

## How it works

1. **Turning.** The nozzle turns the disc 15° per stroke (above). The printer's own motion is the drive.
2. **The views.** At each of 12 angles the bed sweeps from high to low, so the fixed camera sees the object from
   above and from the side. On the extended firmware each photo is also taken at two shorter exposures for shiny
   surfaces.
3. **Knowing where the disc is.** Every photo shows markers, so the app knows the disc's exact angle and position
   in each one (the camera model is calibrated on your printer in Setup). Nothing has to be perfectly placed. If the object shifts slightly
   on the disc between views, the build corrects it (shown per view in the scan's page).
4. **Safety around the object.** Before scanning, the app measures the object's height with the camera (the bed
   rises until the top crosses the camera's horizon). Before every stroke it checks, from the photos so far, that
   the toolhead's path is empty. It refuses to home with something on the disc, because homing presses the nozzle
   on the disc centre.
5. **The model.** A recording of the empty disc (made once, in Setup) separates the object from the background.
   A rough shape is carved from the silhouettes. Then a neural surface (a signed-distance field, NeuS-style) is
   trained on the GPU from all the photos, the views' positions are refined, the surface is extracted and colored
   from the photos, and the disc is cut off. The result is a closed, printable mesh.

<p align="center">
  <img src="docs/media/screenshot_scan.jpg" width="49%" alt="Scan page: live camera with the tracked disc, step-by-step checks">
  <img src="docs/media/screenshot_model.jpg" width="49%" alt="A finished scan: 3D viewer, downloads, per-view details">
</p>
<p align="center"><sub>Scan page with the live camera and the checks before a scan; a finished scan with downloads and per-view details.</sub></p>

### Build times (Standard detail)

| Graphics card | Model build |
|---|---|
| RTX 3080 Ti, 12 GB (desktop) | about 14.5 min |
| RTX 3050 Mobile, 4 GB | about 22 min (the app splits each training step to fit in 4 GB) |

Scanning itself takes about 14 min at Standard. Quick and Fine trade time for detail.

### Object size

The object must fit inside the dashed circle the app draws on the disc: 19 cm across. Tested up to 20 cm tall;
the app measures the height before each scan and refuses objects that are too tall.

## What you need

- **Printer:** Snapmaker U1, on the same network as the PC. Stock firmware or the extended (paxx12) firmware.
- **Filament:** Black and white PLA for the turntable (about 245 g; other colors work, less reliably).
- **PC for scanning:** Any Windows PC, or a Linux PC as above.
- **PC for building the model:** An NVIDIA graphics card with CUDA (tested: RTX 3080 Ti 12 GB, RTX 3050 Mobile 4 GB), or on Linux an AMD graphics card with ROCm (below). No such card: scan on this PC, then **Export** the scan and build it on a PC that has one.
- **Internet:** During setup only (about 150 MB, plus about 3 GB for model building, or about 17 GB on an AMD card).

### Stock or extended firmware

Both scan and build the same models.

| | Extended firmware | Stock firmware |
|---|---|---|
| Live camera | Video | Snapshots, about 5 per second |
| Scan speed | With SSH on, the printer records each sweep itself: about 30 s per sweep. Without SSH, each frame is fetched over the network: about 50 s per sweep. For a 10 cm figure at Standard: 13 min against 18 min. SSH is off by default: turn it on in the firmware's config page, `http://<printer>/firmware-config` | Slower: each frame is fetched over the network |
| Exposure brackets (shiny objects) | Yes | No |
| Install on the printer | The community firmware | Nothing |

The app detects the firmware by itself.

### AMD graphics cards (Linux)

On Linux, model building also runs on an AMD graphics card, through PyTorch's ROCm build. Setup installs that build
when it finds an AMD card with at least 4 GB of its own memory and no NVIDIA card. Integrated graphics in a Ryzen CPU
do not count. The build brings its own ROCm, so the PC needs only the kernel's `amdgpu` driver and access to
`/dev/kfd` (the `render` group on most distributions).

- **Cards:** the ROCm build carries code for the Radeon RX 5000, 6000, 7000 and 9000 series. Tried so far: RX 9060 XT
  16 GB.
- **Disk:** about 17 GB, because it carries the libraries for every AMD GPU family.
- **Windows:** not supported. Scan there, then build on Linux or on a PC with an NVIDIA card.
- **Free graphics memory:** the build shares the card. Close games and local AI model servers before building.

## Install

Downloads are on the [Releases](https://github.com/dlvkz/u1-scan-studio/releases) page.

**Windows installer:** run `U1ScanStudio-<version>-setup.exe`. No admin rights are needed. On a PC with an NVIDIA card,
tick *Build 3D models on this PC*. The first start opens a console window that downloads the app's own Python and
packages (a few minutes), then opens the app.

**From git:**
```
git clone https://github.com/dlvkz/u1-scan-studio
cd u1-scan-studio
setup.bat            (or: setup.bat -Gpu no   to skip model building)
```
Start it from the Start menu, the desktop shortcut, or `U1 Scan Studio.bat`.

**Linux:** unpack `U1ScanStudio-<version>-linux-x86_64.tar.gz` and run the installer. It needs no root. Model
building is added when an NVIDIA driver or an AMD graphics card (4 GB or more) is found (`--gpu no` skips it).
```
tar -xzf U1ScanStudio-<version>-linux-x86_64.tar.gz
cd u1-scan-studio-<version>
./install.sh
```
It installs to `~/.local/opt/u1-scan-studio`, adds *U1 Scan Studio* to the application menu and the
`u1-scan-studio` command. From git, run `./setup.sh` in the folder instead. If setup names missing system
libraries, install them with the `apt` or `dnf` line it prints. Uninstall: `~/.local/opt/u1-scan-studio/uninstall.sh`.

## First start

**Setup** walks you through five steps:

1. **Printer.** Type the printer's address, or press **Find**. The address is on the printer's screen under
   network settings, or in your router's device list. The app checks that it is a U1 and which firmware it runs.
2. **Print.** Choose which head holds the black filament and which holds the white. The app prints the disc
   (about 5 h) and the base (about 1.5 h). If you already have them, press *have it*.
3. **Install.** The app lowers the bed. Take the PEI sheet off, put the base on the bed's two pins, and put the
   disc on top. The app then checks that the camera sees the disc.
4. **Camera** (recommended). Every U1's camera sits a little differently in its holder, and a few tenths of a degree
   move the disc by millimetres. The app measures yours once, about 7 min: it homes on the disc, films the empty disc
   at several bed heights, moves the toolhead over a grid with the bed lowered, and fits the camera model to both. At
   the end the cold nozzle touches two pockets to check the result. The live view shows the overlay before and after.
   Calibrate again if the camera was knocked or replaced.
5. **Background** (recommended). The app films the empty disc once, about 20 min. Models come out cleaner, and no
   scan needs its own empty pass afterwards. Record it after the camera step.

## Scanning

On the **Scan** page:

1. Check the printer and turntable.
2. Place the object in the circle.
3. Pick a detail level.
4. Start.

Recent scans and **My scans** show the results. **Files** has STL / OBJ / PLY, the 3MFs and the model's folder.

**Open in Orca (N colors)** opens the model in Snapmaker Orca as a U1 project: its colors are grouped into its main
colors (up to 4, one per head) and painted on the model, with each filament set to its group's color. The swatches on
the button show what each head should hold. **Open in Orca (1 color)** opens it with one filament. **Files** has both
as 3MF files too.

<img src="docs/media/orca_colours.jpg" alt="The jointed figure sliced in Snapmaker Orca with 4 filaments: white, light grey, grey and blue" width="100%">

*The jointed figure opened with **Open in Orca (4 colors)** and sliced: white, light grey, grey and the blue head.*

**Safety:** the app homes and moves the printer. Keep the bed centre empty when it asks you to, and keep hands
out of the printer while it moves. **E-STOP** (top right) stops the printer at once.

**Updates:** once a day the app asks GitHub for the latest release. When there is a newer one, a small **Update** chip
appears in the header; it opens the release page, and × hides it until the next version.

## Moving scans between PCs

Use **Export** in a scan's page. It packs the scan, with its backgrounds, into a .zip in
`%LOCALAPPDATA%\U1 Scan Studio\exports` (Linux: `~/.local/share/u1-scan-studio/exports`). On the other PC, go to **My scans > Import scan...**, then
**Build the 3D model**.

## Where things are

| | Windows | Linux |
|---|---|---|
| Program | `%LOCALAPPDATA%\Programs\U1 Scan Studio` (installer) or the git folder | `~/.local/opt/u1-scan-studio` or the git folder |
| Scans, settings, logs, your background recording | `%LOCALAPPDATA%\U1 Scan Studio` (kept when you uninstall) | `~/.local/share/u1-scan-studio` (kept unless you uninstall with `--remove-data`) |

## Troubleshooting

- **"no printer set up" / "printer offline":** go to Setup > Printer. Check that the address shows the printer's
  web page (Fluidd) in a browser.
- **"the camera model does not match this printer's camera" / "the disc axis is … mm from its usual place":** run
  Setup > Camera. If the turntable is on its pins and the error stays, the base is not seated: take it off and put it
  back on both pins.
- **Camera not answering (stock firmware):** open the camera once on the printer's screen or in the Snapmaker app,
  then try again.
- **Build button says it needs an NVIDIA graphics card:** export the scan and build it elsewhere. If the PC does
  have an NVIDIA card, run *Repair or add model building* from the Start menu (Linux: `./setup.sh --gpu yes` in
  the program folder).
- **Linux, AMD card: "ROCm: False" at the end of setup, or no graphics card found:** check that
  `HSA_OVERRIDE_GFX_VERSION` is not set (`env | grep HSA`). Even set to the card's own version, it can leave ROCm
  with no GPU at all. Also check that you can open `/dev/kfd` (`sudo usermod -aG render,video $USER`, then log in
  again).
- **Linux: snapshots instead of live video:** the app window on Linux cannot play the printer's H.264 video, so the
  Scan page shows snapshots, 2 per second. For live video, open `http://127.0.0.1:8765` in Chrome or Brave while
  the app runs.
- **Linux: the window does not open:** run `u1-scan-studio` in a terminal to see why. Usually a system library is
  missing; `./setup.sh` in the program folder names them. Symbols such as ✋ need an emoji font
  (Ubuntu: `fonts-noto-color-emoji`).
- **Logs:** `%LOCALAPPDATA%\U1 Scan Studio\logs` (Linux: `~/.local/share/u1-scan-studio/logs`).

## License

GPL-3.0 (see [LICENSE](LICENSE)). The app uses pymeshlab and, on Linux, PyQt6, both GPL-3.0.

## Credits

- [NeuS](https://lingjie0206.github.io/papers/NeuS/) (Wang et al., 2021): the idea behind the surface reconstruction;
  the implementation here is written for this project.
- [OpenCV](https://opencv.org/) (ArUco markers, camera model), [PyTorch](https://pytorch.org/),
  [trimesh](https://trimesh.org/), [PyMeshLab](https://github.com/cnr-isti-vclab/PyMeshLab),
  [scikit-image](https://scikit-image.org/), [FastAPI](https://fastapi.tiangolo.com/),
  [pywebview](https://pywebview.flowrl.com/), [three.js](https://threejs.org/).
- Studio lighting in the 3D viewer: [brown_photostudio_02](https://polyhaven.com/a/brown_photostudio_02) from
  Poly Haven (CC0).
- The extended U1 firmware by [paxx12](https://github.com/paxx12) (optional): live video, faster scans, exposure
  brackets.

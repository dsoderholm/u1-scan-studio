"""U1 Scan Studio backend (2026-11-17): a local FastAPI server the desktop window (desktop.py) talks to.
- live camera: the window plays the printer's WebRTC stream directly (LAN, no STUN); /api/webrtc only proxies the
  signalling POSTs (CORS). Frames for tracking are grabbed from the decoded video IN THE WINDOW and posted to
  /api/track, so the overlay costs no Wi-Fi bandwidth (scans keep the link).
- /api/track: disc pose from the ArUco markers (hardware/turntable/track.py) + overlay geometry in image pixels:
  markers, disc ring, pockets, drive point, toolhead box (user-measured), gantry.
- /api/status: printer (Moonraker), camera controls, jobs; polled in a background thread.
- /api/scans: the scans folder (stations, poses, reconstructions, images, decimated meshes for the 3-D view).
- /api/jobs: scan / reference / library passes (tt_scan.py) and processing (process_scan.py) as subprocesses with
  live logs; a scan stops only between strokes (STOP file), processing is terminated (its own process tree only).
Printer motion only ever comes from the existing tools (their safety checks); the app has no jog/home buttons."""
import os, sys, json, time, glob, threading, subprocess, collections, urllib.request, urllib.parse, re, shutil
import numpy as np, cv2
from fastapi import FastAPI, Request, HTTPException, Body
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles

APP = os.path.dirname(os.path.abspath(__file__)); ROOT = os.path.abspath(os.path.join(APP, ".."))
TOOLS = os.path.join(ROOT, "tools"); TT = os.path.join(ROOT, "hardware", "turntable")
sys.path.insert(0, TOOLS); sys.path.insert(0, TT)
# program folder vs the user's data (tools/u1paths.py; 2026-11-23: an app anyone with a U1 can use): scans, setup,
# settings, the own background library and logs live in the data folder; the environment carries it to the tools
import u1paths
u1paths.ensure(); u1paths.export_env()
SCANS = u1paths.SCANS
import u1io, cam, track
CAM_FILE = u1paths.CAM_FILE
track.PAR = cam.load(CAM_FILE); PAR = track.PAR
def reload_camera():
    """after Setup's camera calibration: the overlay and the checks use the new model at once (jobs pick it up from
    u1paths.cam_file() when they start)"""
    global PAR, CAM_FILE
    CAM_FILE = u1paths.cam_file(); PAR = cam.load(CAM_FILE); track.PAR = PAR
TOOLBOX = json.load(open(os.path.join(ROOT, "data", "toolhead_box_user.json")))
DRIVE_B = 241.32   # front-left drive bearing (tt_scan.py); front = +30
DRIVES = {"frontleft": DRIVE_B, "back": DRIVE_B - 150, "front": DRIVE_B + 30}
AXIS_PINS = (135.64, 151.68)   # the disc axis with the base on the bed's pins (turn_test.CX, CY)

app = FastAPI(title="U1 Scan Studio")

# ------------------------------------------------------------------ printer status (background poll)
STATUS = dict(ok=False, err="starting", t=0)
HOMED_TT = [0.0]   # time the app homed with the turntable on (see LOAD_XY below); 0 = not
def _poll():
    # 2026-11-20: 1 s instead of 0.5 s (the idle app used ~30% of a core), camera controls every 5 s and NOT while
    # the printer prints (rule: leave the printer's camera alone during a print; the status query is read-only)
    cc = u1io.CameraControl(); tcam = 0
    while True:
        if not u1io.HOST:
            STATUS.clear(); STATUS.update(ok=False, err="no printer set up", setup=True, t=time.time()); time.sleep(1.0); continue
        try:
            r = u1io.query("toolhead=position,homed_axes,extruder&print_stats=state,filename,print_duration&virtual_sdcard=progress&idle_timeout=state&webhooks=state"
                           "&extruder=temperature,target&extruder1=temperature,target&extruder2=temperature,target&extruder3=temperature,target", timeout=3)["status"]
            ex = r["toolhead"].get("extruder") or "extruder"; head = 0 if ex == "extruder" else int(ex.replace("extruder", "") or 0)
            E = [r.get("extruder" if i == 0 else f"extruder{i}", {}) for i in range(4)]
            st = dict(ok=True, t=time.time(), pos=[round(v, 2) for v in r["toolhead"]["position"][:3]], homed=r["toolhead"]["homed_axes"],
                      print_state=r["print_stats"]["state"], idle=r["idle_timeout"]["state"], klipper=r["webhooks"]["state"],
                      head=head, temps=[round(e.get("temperature", 0)) for e in E], targets=[round(e.get("target", 0)) for e in E],
                      filename=r["print_stats"].get("filename") or "", progress=round((r.get("virtual_sdcard") or {}).get("progress", 0), 4),
                      print_duration=round(r["print_stats"].get("print_duration") or 0))
            globals().get("kit_watch", lambda _s: None)(st)   # defined further down (the poll thread starts first)
            if st["print_state"] in ("printing", "paused") or CAMERA.get("mode") != "extended": STATUS.pop("camera", None)
            elif time.time() - tcam > 5:
                try: STATUS["camera"] = cc.get(["exposure", "analogue_gain"]); tcam = time.time()
                except Exception: pass
            STATUS.update(st); STATUS.pop("err", None); STATUS.pop("setup", None); STATUS.pop("pending", None)
            if not CAMERA.get("mode") and time.time() - CAMERA.get("t", 0) > 20: threading.Thread(target=camera_detect, daemon=True).start()
            if st["homed"] != "xyz": HOMED_TT[0] = 0.0
        except Exception as e:
            # 2026-11-23 user: "it first said x isnt answering before going to connected. wait a bit before claiming not
            # answering": a new address (and the app's start) gets 15 s of "connecting" before a failure counts
            STATUS.update(ok=False, err=str(e)[:200], t=time.time(), pending=time.time() < PENDING_UNTIL[0])
        time.sleep(1.0)
# ------------------------------------------------------------------ printer + camera setup (2026-11-23)
# 2026-11-23, user: "make it a fully fleshed out app that anyone with a u1 can use. could you make it work on base
# firmware too?": the printer's address is set up in the app (Setup, step 0: typed, or found on the network), and
# the camera path is detected (u1io.detect_camera): the extended firmware's /webcam (live video, exposure control,
# exposure brackets) or the stock camera service (snapshots ~5 fps, no live video, no brackets).
# Printer-side recording (capture_local_step.py, the default sweep: 30 fps on the printer, frames fetched over SSH)
# needs the extended firmware's capture socket AND an SSH login (root / snapmaker by default, U1_SSH_USER/U1_SSH_PASS);
# without either, sweeps take HTTP snapshots (capture_step_sweep.py): slower, any firmware.
CAMERA = dict(mode=None, t=0.0, busy=False, local_rec=False)
def ssh_ok():
    try:
        import paramiko
        c = paramiko.SSHClient(); c.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        c.connect(u1io.HOST.split("//")[-1].split(":")[0], username=os.environ.get("U1_SSH_USER", "root"), password=os.environ.get("U1_SSH_PASS", "snapmaker"),
                  timeout=6, allow_agent=False, look_for_keys=False, banner_timeout=6, auth_timeout=6)
        _, o, _ = c.exec_command("test -S /tmp/capture-mipi-mjpeg.sock && echo yes", timeout=6); ok = o.read().strip() == b"yes"; c.close(); return ok
    except Exception: return False
def camera_detect():
    if CAMERA["busy"] or not u1io.HOST: return
    CAMERA["busy"] = True
    try:
        forced = u1paths.settings().get("camera_mode") or ""
        m = forced if forced in ("extended", "stock") else u1io.detect_camera()
        CAMERA.update(mode=m, t=time.time(), local_rec=bool(m == "extended" and ssh_ok())); u1io.CAMERA_MODE = m or ""
        if m: os.environ["U1_CAMERA_MODE"] = m
        else: os.environ.pop("U1_CAMERA_MODE", None)
    finally: CAMERA["busy"] = False

PENDING_UNTIL = [time.time() + 15]   # set_host / the app's start: "connecting" until the first answer, at most 15 s
u1io.AUTO_LIGHT = True   # every camera picture the app takes: the chamber light on first (u1io.light_on)
def set_host(h):
    u1io._light[0] = 0.0; u1io.HOST = h; os.environ["U1_HOST"] = h; u1io.CAMERA_MODE = ""; os.environ.pop("U1_CAMERA_MODE", None)
    CAMERA.update(mode=None, t=0.0); STATUS.clear(); STATUS.update(ok=False, err="connecting", pending=True, t=time.time())
    PENDING_UNTIL[0] = time.time() + 15

def _get_json(url, timeout=3):
    return json.load(urllib.request.urlopen(url, timeout=timeout))

def probe_printer(host, timeout=3):
    """what is at this address: Moonraker? a Snapmaker U1? which firmware, which camera path"""
    out = dict(host=host, reachable=False, moonraker=False, u1=False)
    try: info = _get_json(host + "/server/info", timeout)["result"]
    except Exception as e: out["error"] = f"no answer from {host} ({str(e)[:80]})"; return out
    out.update(reachable=True, moonraker=True, klippy=info.get("klippy_state"))
    try:
        pi = _get_json(host + "/machine/system_info", timeout)["result"]["system_info"].get("product_info") or {}
        out.update(machine=pi.get("machine_type") or pi.get("device_name"), firmware=pi.get("firmware_version"), serial_tail=(pi.get("serial_number") or "")[-4:])
        out["u1"] = "U1" in (pi.get("machine_type") or "") or pi.get("device_name") == "U1"
    except Exception: pass
    try:
        sv = _get_json(host + "/printer/info", timeout)["result"].get("software_version") or ""
        out["klipper_version"] = sv; out["extended"] = "paxx" in sv.lower()
    except Exception: pass
    try: out["login_required"] = bool(_get_json(host + "/access/info", timeout)["result"].get("login_required"))
    except Exception: pass
    return out

def _norm_host(h):
    h = (h or "").strip().rstrip("/")
    if not h: return ""
    if not h.startswith(("http://", "https://")): h = "http://" + h
    return h

# ---------------------------------------------------------------- version + update check
# 2026-11-24 user: "add versioning to the app. notifying about updates from github releases. simple prompt, not
# bothersome": GitHub's latest release, asked at most once a day in the background (no data sent beyond a plain request
# with a generic User-Agent); a failed check (offline, no release yet) stays silent. The header shows a small chip
# until the user dismisses that version (remembered in <data>/update.json). U1_NO_UPDATE_CHECK=1 turns it off.
from version import VERSION, REPO
UPD_FILE = os.path.join(u1paths.DATA, "update.json"); UPD_LOCK = threading.Lock(); UPD_DAY = 24 * 3600

def _vtuple(v):
    """'v0.10.2' -> (0, 10, 2); anything unparseable sorts lowest"""
    try: return tuple(int(x) for x in re.findall(r"\d+", v.split("-")[0].split("+")[0])[:3])
    except Exception: return ()

def _upd_load():
    try: return json.load(open(UPD_FILE, encoding="utf-8"))
    except Exception: return {}

def _upd_save(d):
    try:
        os.makedirs(os.path.dirname(UPD_FILE), exist_ok=True); tmp = UPD_FILE + ".tmp"
        json.dump(d, open(tmp, "w", encoding="utf-8"), indent=1); os.replace(tmp, UPD_FILE)
    except Exception: pass

def _upd_check():
    with UPD_LOCK:
        d = _upd_load()
        if time.time() - d.get("checked", 0) < UPD_DAY: return
        d["checked"] = time.time(); _upd_save(d)   # once a day, even when the check fails
    try:
        rq = urllib.request.Request(f"https://api.github.com/repos/{REPO}/releases/latest",
                                    headers={"Accept": "application/vnd.github+json", "User-Agent": f"U1-Scan-Studio/{VERSION}"})
        r = json.load(urllib.request.urlopen(rq, timeout=8))
        url = r.get("html_url") or ""
        if not url.startswith(f"https://github.com/{REPO}/"): return
        with UPD_LOCK:
            d = _upd_load(); d.update(latest=str(r.get("tag_name") or "").lstrip("vV"), url=url, name=r.get("name") or ""); _upd_save(d)
    except Exception: pass

@app.get("/api/version")
def version_get():
    d = _upd_load(); latest = d.get("latest") or ""
    if not os.environ.get("U1_NO_UPDATE_CHECK") and time.time() - d.get("checked", 0) >= UPD_DAY:
        threading.Thread(target=_upd_check, daemon=True).start()
    newer = bool(latest) and _vtuple(latest) > _vtuple(VERSION)
    return dict(version=VERSION, latest=latest or None, url=d.get("url") if newer else None,
                update=newer and d.get("dismissed") != latest)

@app.post("/api/version/dismiss")
def version_dismiss():
    with UPD_LOCK:
        d = _upd_load(); d["dismissed"] = d.get("latest"); _upd_save(d)
    return dict(msg="ok")

@app.post("/api/version/open")
def version_open():
    d = _upd_load(); url = d.get("url") or f"https://github.com/{REPO}/releases/latest"
    if not url.startswith(f"https://github.com/{REPO}/"): raise HTTPException(400, "unexpected release URL")
    show_folder(url); return dict(msg="opened the release page")

@app.get("/api/printer")
def printer_get():
    """the configured printer and what the app found there"""
    h = u1io.HOST
    return dict(host=h, configured=bool(h), camera=CAMERA.get("mode"), camera_checked=CAMERA.get("t", 0) > 0, local_rec=CAMERA.get("local_rec"),
                status_ok=bool(STATUS.get("ok")), data_dir=u1paths.DATA)

@app.post("/api/printer/check")
def printer_check(b: dict = Body(default={})):
    """probe an address without saving it (the Setup's connection step)"""
    h = _norm_host(b.get("host"))
    if not h: raise HTTPException(400, "enter the printer's address")
    out = probe_printer(h)
    if out.get("u1"):
        old_h, old_m = u1io.HOST, u1io.CAMERA_MODE
        try: u1io.HOST = h; u1io.CAMERA_MODE = ""; out["camera"] = u1io.detect_camera()
        finally: u1io.HOST, u1io.CAMERA_MODE = old_h, old_m
    return out

@app.post("/api/printer")
def printer_set(b: dict = Body(default={})):
    """save the printer's address (after a check) and switch to it; not while a printer job runs"""
    if any(j.running() and j.printer for j in JOBS.values()): raise HTTPException(409, "a scan is running")
    h = _norm_host(b.get("host"))
    if not h: raise HTTPException(400, "enter the printer's address")
    u1paths.save_settings(printer_host=h); set_host(h)
    threading.Thread(target=camera_detect, daemon=True).start()
    return dict(host=h)

@app.get("/api/printer/discover")
def printer_discover():
    """Snapmaker U1s on this PC's networks: every address of each local /24 asked for Moonraker's /server/info (port 80,
    0.6 s), then the answers checked for a U1 (machine type). ~5 s for one /24."""
    import socket, ipaddress
    from concurrent.futures import ThreadPoolExecutor
    nets = set()
    try:
        for fam, _, _, _, sa in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ip = sa[0]
            if not ip.startswith(("127.", "169.254.")): nets.add(ipaddress.ip_network(ip + "/24", strict=False))
    except Exception: pass
    try:   # the interface the default route uses
        sk = socket.socket(socket.AF_INET, socket.SOCK_DGRAM); sk.connect(("10.255.255.255", 1)); ip = sk.getsockname()[0]; sk.close()
        if not ip.startswith(("127.", "169.254.")): nets.add(ipaddress.ip_network(ip + "/24", strict=False))
    except Exception: pass
    hosts = [str(a) for n in nets for a in n.hosts()][:1024]
    def one(ip):
        try: _get_json(f"http://{ip}/server/info", 0.6); return ip
        except Exception: return None
    hosts += [h.strip() for h in os.environ.get("U1_DISCOVER_EXTRA", "").split(",") if h.strip()]   # tests: mock printers (host:port)
    with ThreadPoolExecutor(96) as ex: found = [ip for ip in ex.map(one, hosts) if ip]
    out = []
    for ip in found:
        p = probe_printer(f"http://{ip}", 2)
        out.append(dict(host=p["host"], u1=p.get("u1"), machine=p.get("machine"), firmware=p.get("firmware"), extended=p.get("extended"), klippy=p.get("klippy"), serial_tail=p.get("serial_tail")))
    out.sort(key=lambda r: (not r["u1"], r["host"]))
    return dict(found=out, nets=[str(n) for n in nets])

threading.Thread(target=_poll, daemon=True).start()

@app.get("/api/status")
def status():
    return dict(printer=STATUS, jobs=[j.brief() for j in JOBS.values()], host=u1io.HOST, camera=CAMERA.get("mode"))

@app.post("/api/webrtc")
async def webrtc(req: Request):
    body = await req.body()
    if not u1io.HOST: raise HTTPException(503, "no printer set up")
    u1io.light_on()   # live video: the chamber light on
    r = urllib.request.urlopen(urllib.request.Request(u1io.HOST + "/webcam/webrtc", data=body, headers={"Content-Type": "application/json"}), timeout=10)
    return Response(r.read(), media_type="application/json")

CLIENT = {}
@app.post("/api/clientlog")
async def clientlog(req: Request):
    CLIENT.clear(); CLIENT.update(await req.json(), t=time.time()); return {}
@app.get("/api/clientlog")
def clientlog_get(): return CLIENT

@app.post("/api/track_snap")
async def track_snap():
    """the tracker on a fresh printer snapshot (Setup's install check: no camera view on that page). Not during a
    printer job (the scan owns the camera then)."""
    if any(j.running() and j.printer for j in JOBS.values()): return dict(busy=True, job=True)
    import asyncio
    loop = asyncio.get_running_loop()
    try: data = await loop.run_in_executor(None, u1io.snapshot)
    except Exception as e: raise HTTPException(502, str(e)[:200])
    img = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR)
    if img is None: raise HTTPException(502, "no camera image")
    Z = float((STATUS.get("pos") or [0, 0, 0])[2])
    return await loop.run_in_executor(None, _track, img, Z, None)

@app.get("/api/snapshot")
def snapshot():
    try: return Response(u1io.snapshot(), media_type="image/jpeg", headers={"Cache-Control": "no-store"})
    except Exception as e: raise HTTPException(502, str(e)[:200])

# ------------------------------------------------------------------ tracking + overlay geometry
TRACK_LOCK = threading.Lock(); LAST_TRACK = {}

def proj(P):
    """world points (N, 3) -> image px; None where behind the camera"""
    uv, depth = cam.project(PAR, np.asarray(P, float).reshape(-1, 3))
    return [None if d <= 1 or u <= cam.OFF / 2 else [round(float(u), 1), round(float(v), 1)] for (u, v), d in zip(uv, depth)]

def box_edges(x0, x1, y0, y1, z0, z1):
    C = np.array([[x, y, z] for x in (x0, x1) for y in (y0, y1) for z in (z0, z1)], float)
    E = [(i, j) for i in range(8) for j in range(i + 1, 8) if bin(i ^ j).count("1") == 1]
    # each edge sampled densely and split where it leaves the camera model's valid field (a corner off to the side
    # used to fold back into the image: cam.r_valid); the pieces are separate polylines
    out = []
    for i, j in E:
        P = proj(C[i] + np.linspace(0, 1, 41)[:, None] * (C[j] - C[i])); run = []
        for p in P + [None]:
            if p is None:
                if len(run) > 1: out.append(run)
                run = []
            else: run.append(p)
    return out

@app.post("/api/track")
async def track_frame(req: Request):
    data = await req.body(); img = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR)
    if img is None: raise HTTPException(400, "not an image")
    Z = float(req.query_params.get("z") or (STATUS.get("pos") or [0, 0, 0])[2])
    import asyncio
    return await asyncio.get_running_loop().run_in_executor(None, _track, img, Z, req.query_params.get("hull"))

HULLS = {}
def hull_points(name):
    """carved hull of a scan (carve/hull.ply, station-0 printer coords, z above the disc top) -> (points, s0 pose)"""
    p = safe(name, "carve", "hull.ply"); pj = safe(name, "s0", "pose.json")
    if not (os.path.exists(p) and os.path.exists(pj)): return None
    key = (p, os.path.getmtime(p))
    if HULLS.get(name, (None,))[0] != key:
        import trimesh
        V = np.asarray(trimesh.load(p, process=False).vertices, float)
        V = V[np.random.default_rng(0).choice(len(V), min(len(V), 6000), replace=False)]
        HULLS[name] = (key, V, json.load(open(pj)))
    return HULLS[name][1:]

def hull_outline(name, s, Z, W, H):
    """the hull moved with the disc from its station-0 pose to the pose seen now, projected; outline polygons"""
    hp = hull_points(name)
    if hp is None: return None
    V, p0 = hp; a = np.radians(s["theta"] - p0["theta"]); Rz = np.array([[np.cos(a), -np.sin(a)], [np.sin(a), np.cos(a)]])
    xy = (V[:, :2] - [p0["cx"], p0["cy"]]) @ Rz.T + [s["cx"], s["cy"]]; z = V[:, 2] + (s["h"] - p0["h"]) - Z
    uv, depth = cam.project(PAR, np.c_[xy, z]); uv = uv[(depth > 1) & (uv[:, 0] > cam.OFF / 2)]
    f = 0.25; m = np.zeros((int(H * f), int(W * f)), np.uint8)
    q = np.round(uv * f).astype(int); ok = (q[:, 0] >= 0) & (q[:, 0] < m.shape[1]) & (q[:, 1] >= 0) & (q[:, 1] < m.shape[0])
    m[q[ok, 1], q[ok, 0]] = 255; m = cv2.morphologyEx(cv2.dilate(m, np.ones((5, 5), np.uint8)), cv2.MORPH_CLOSE, np.ones((9, 9), np.uint8))
    cs, _ = cv2.findContours(m, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    return [(c.reshape(-1, 2) / f).round(1).tolist() for c in cs if cv2.contourArea(c) > 20]

TT_SEEN = [0.0]   # last time the tracker found the turntable (>= 3 markers used): step 1 stays done while the bed is down
def _track(img, Z, hull=None):
    if not TRACK_LOCK.acquire(blocking=False): return dict(busy=True)
    try:
        # live overlay: markers detected at HALF resolution (263 vs 480 ms; vs full res 0.003 deg, 0.1 mm), full res if
        # that finds too few. The scan tools always use full resolution.
        t0 = time.time(); H, W = img.shape[:2]; scale = 0.5
        ids, C = track.detect(cv2.resize(img, None, fx=scale, fy=scale, interpolation=cv2.INTER_AREA))
        if len(ids) < 8: scale = 1.0; ids, C = track.detect(img)
        elif len(ids): C = C / scale
        s = track.solve(img, Z, det=(ids, C))
        out = dict(iw=W, ih=H, Z=Z, n=s.get("n", 0), markers=[c.round(1).tolist() for c in C], ms=0, scale=scale)
        if "cx" in s:
            out.update({k: s[k] for k in ("cx", "cy", "theta", "h", "rms_px", "used", "sd")})
            if s.get("used", 0) >= 3: TT_SEEN[0] = time.time()
            hz = s["h"] - Z; a = np.radians(np.linspace(0, 360, 121))
            out["ring"] = proj(np.c_[s["cx"] + 132 * np.cos(a), s["cy"] + 132 * np.sin(a), np.full(len(a), hz)])
            out["pockets"] = [dict(k=k, uv=proj([[s["cx"] + track.R_POCKET * np.cos(np.radians(b)), s["cy"] + track.R_POCKET * np.sin(np.radians(b)), hz]])[0])
                              for k, b in track.pocket_bearings(s["theta"])]
            out["centre"] = proj([[s["cx"], s["cy"], hz]])[0]
            out["axis"] = [proj([[s["cx"], s["cy"], hz]])[0], proj([[s["cx"], s["cy"], hz + 80]])[0]]
            out["drives"] = {n: proj([[s["cx"] + track.R_POCKET * np.cos(np.radians(b)), s["cy"] + track.R_POCKET * np.sin(np.radians(b)), hz]])[0] for n, b in DRIVES.items()}
            # front drive keep-in: the toolhead box stays >= front_drive_min_r from the axis (data/toolhead_box_user.json)
            rk = TOOLBOX.get("front_drive_min_r", 98.2) - 3.0
            out["keepin"] = dict(r=rk, ring=proj(np.c_[s["cx"] + rk * np.cos(a), s["cy"] + rk * np.sin(a), np.full(len(a), hz)]))
            if hull:
                try: out["hull"] = hull_outline(hull, s, Z, W, H)
                except HTTPException: pass
        # the disc where the camera model EXPECTS it (base on the pins, top at Z 0), not where the markers put it: a model
        # that does not fit this printer's camera draws it beside the real disc (Setup step 4 Camera, 2026-11-30: the
        # estimated overlay before the calibration, the calibrated one after); pockets at the tracked angle
        ax, ay = AXIS_PINS; a2 = np.radians(np.linspace(0, 360, 181))
        out["expect"] = dict(ring=proj(np.c_[ax + 132 * np.cos(a2), ay + 132 * np.sin(a2), np.full(len(a2), -Z)]), centre=proj([[ax, ay, -Z]])[0])
        if "theta" in out:
            out["expect"]["pockets"] = [proj([[ax + track.R_POCKET * np.cos(np.radians(b)), ay + track.R_POCKET * np.sin(np.radians(b)), -Z]])[0] for _, b in track.pocket_bearings(out["theta"])]
        pos = STATUS.get("pos")
        if pos:   # toolhead: world z 0 = the nozzle tip plane
            X, Y = pos[0], pos[1]; bx, by, bz = TOOLBOX["x"], TOOLBOX["y"], TOOLBOX["z_above_tip"]
            out["toolhead"] = box_edges(X + bx[0], X + bx[1], Y + by[0], Y + by[1], bz[0], bz[1])
            out["nozzle"] = proj([[X, Y, 0.0]])[0]
            gy = TOOLBOX["gantry"]["y"]; out["gantry"] = box_edges(0, 270, Y + gy[0], Y + gy[1], TOOLBOX["gantry"]["z_from"], TOOLBOX["gantry"]["z_from"] + 20)
        out["ms"] = round((time.time() - t0) * 1000); LAST_TRACK.clear(); LAST_TRACK.update(out, t=time.time()); return out
    finally:
        TRACK_LOCK.release()

# ------------------------------------------------------------------ something on the disc already? (2026-11-24, user:
# "could you make it detect if theres already an object on the turntable? so it doesnt display home then lower bed button
# if something is on there already"). Homing presses the nozzle on the disc centre. From the tracked pose, every marker
# within DISC_R of the axis that the camera should see (inside the picture, >= 9 px, not behind the toolhead or the
# gantry) must still LOOK like a marker: strong black/white contrast, grey. Calibration (2026-11-24,
# tools/disc_check_calib.py, dev repo only): 382 empty-disc library frames, 0 positions failed; frames with an object (owl, cup, clown, plush):
# >= 11 failed. Full-quality snapshots only (the window's video is compressed).
DISC = dict(state="unknown", t=0.0)
DISC_R, DISC_STD, DISC_SAT, DISC_PX, DISC_MIN, DISC_OBJ = 60.0, 45.0, 60, 9.0, 20, 4
def _hull(P):
    uv = [p for p in proj(P) if p]
    return cv2.convexHull(np.array(uv, np.float32)) if len(uv) >= 3 else None
def disc_occupancy(img, Z):
    H, W = img.shape[:2]
    ids, C = track.detect(cv2.resize(img, None, fx=0.5, fy=0.5, interpolation=cv2.INTER_AREA))
    if len(ids) < 8: ids, C = track.detect(img)
    elif len(ids): C = C / 0.5
    s = track.solve(img, Z, det=(ids, C))
    if "cx" not in s or s.get("used", 0) < 3: return dict(state="unknown", why="disc not in view")
    hide, pos = [], STATUS.get("pos")
    if pos:   # what the toolhead and the gantry cover is no evidence either way
        X, Y = pos[0], pos[1]; bx, by, bz = TOOLBOX["x"], TOOLBOX["y"], TOOLBOX["z_above_tip"]; gy, gz = TOOLBOX["gantry"]["y"], TOOLBOX["gantry"]["z_from"]
        hide = [h for h in (_hull([[X + x, Y + y, z] for x in bx for y in by for z in bz]),
                            _hull([[x, Y + y, z] for x in (0, 270) for y in gy for z in (gz, gz + 20)])) if h is not None]
    a = np.radians(s["theta"]); Rr = np.array([[np.cos(a), -np.sin(a)], [np.sin(a), np.cos(a)]])
    g = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY); sat = cv2.cvtColor(img, cv2.COLOR_BGR2HSV)[..., 1]; n = odd = 0
    for i, m in track.MK.items():
        if np.hypot(m["x"], m["y"]) > DISC_R: continue
        Q = (Rr @ track.corners_disc(m).T).T + [s["cx"], s["cy"]]
        uv, dep = cam.project(track.PAR, np.c_[Q, np.full(4, s["h"] - Z)], clip=False)
        if (dep <= 0).any() or (uv < 4).any() or (uv[:, 0] > W - 4).any() or (uv[:, 1] > H - 4).any(): continue
        if np.mean(np.linalg.norm(np.roll(uv, -1, 0) - uv, axis=1)) < DISC_PX: continue
        c = uv.mean(0)
        if any(cv2.pointPolygonTest(h, (float(c[0]), float(c[1])), False) >= 0 for h in hide): continue
        x0, y0 = np.floor(uv.min(0)).astype(int); x1, y1 = np.ceil(uv.max(0)).astype(int)
        mk = np.zeros((y1 - y0 + 1, x1 - x0 + 1), np.uint8); cv2.fillConvexPoly(mk, np.round(uv - [x0, y0]).astype(np.int32), 1)
        px = g[y0:y1 + 1, x0:x1 + 1][mk > 0]; sp = sat[y0:y1 + 1, x0:x1 + 1][mk > 0]
        if len(px) <= 10: continue
        n += 1; odd += not (px.std() >= DISC_STD and np.median(sp) < DISC_SAT)
    if n < DISC_MIN: return dict(state="unknown", why="too little of the disc centre in view", cells=n)
    return dict(state="object" if odd >= DISC_OBJ else "empty", cells=n, odd=odd)

def disc_check_now():
    """a fresh snapshot, never during a print or a scan (the camera is theirs then)"""
    if STATUS.get("print_state") in ("printing", "paused") or any(j.running() and j.printer for j in JOBS.values()): return dict(state="busy")
    if not u1io.HOST: return dict(state="unknown", why="no printer set up")
    try:
        img = cv2.imdecode(np.frombuffer(u1io.snapshot(), np.uint8), cv2.IMREAD_COLOR)
        r = disc_occupancy(img, float((STATUS.get("pos") or [0, 0, 0])[2]))
    except Exception as e: r = dict(state="unknown", why=str(e)[:120])
    DISC.clear(); DISC.update(r, t=time.time()); return r

@app.post("/api/disc_check")
def disc_check():
    if MOTION.get("running"): return dict(state="busy")
    return dict(disc_check_now(), t=time.time())

# ------------------------------------------------------------------ scans
def safe(*parts):
    p = os.path.abspath(os.path.join(SCANS, *parts))
    if not p.startswith(SCANS + os.sep) and p != SCANS: raise HTTPException(400, "bad path")
    return p

def final_dir(sd):
    """the current model's folder: process.json "final", else the newest neus_p<N> (not an earlier version)"""
    pj = os.path.join(sd, "process.json")
    try: f = json.load(open(pj)).get("final") if os.path.exists(pj) else None
    except Exception: f = None
    if f and os.path.isdir(os.path.join(sd, f)): return f
    c = [d for d in glob.glob(os.path.join(sd, "neus_p[0-9]")) if os.path.isdir(d)]
    return os.path.basename(max(c, key=os.path.getmtime)) if c else None

def recon_dirs(sd):
    """reconstructions, the current model first, then earlier versions newest first (2026-11-20: rebuilding keeps
    the previous model as <dir>_prev<date>)"""
    out = []; fin = final_dir(sd)
    for d in glob.glob(os.path.join(sd, "neus*")):
        if not os.path.isdir(d): continue
        b = os.path.basename(d); rp = os.path.join(d, "report.json"); r = json.load(open(rp)) if os.path.exists(rp) else {}
        meshes = [os.path.basename(m) for m in glob.glob(os.path.join(d, "mesh*.ply")) if "view" not in m and not m.endswith(".tmp.ply")]
        if not meshes: continue
        cur = b == fin; prev = "_prev" in b or "before" in b
        label = "current model" if cur else ("earlier version" if prev else "other run") + f" · {time.strftime('%d %b %H:%M', time.localtime(os.path.getmtime(d)))}"
        out.append(dict(dir=b, psnr=r.get("heldout_psnr"), extent=r.get("extent_mm"), faces=r.get("faces"), meshes=meshes, current=cur, earlier=prev, label=label,
                        images=[os.path.basename(m) for m in glob.glob(os.path.join(d, "*.png"))], mtime=os.path.getmtime(d)))
    out.sort(key=lambda r: (not r["current"], -r["mtime"]))
    return out

def keep_previous(root):
    """before a rebuild: the current outputs (neus_p1, neus_p2, process.json) move to *_prev<YYYYMMDD_HHMM>, so a
    rebuild never loses a model (2026-11-20; the carve cache stays, process_scan re-carves when its settings changed)"""
    st = time.strftime("%Y%m%d_%H%M"); moved = []
    for d in ("neus_p1", "neus_p2"):
        p = os.path.join(root, d)
        if os.path.isdir(p):
            dst = p + "_prev" + st; k = 1
            while os.path.exists(dst): dst = p + f"_prev{st}_{k}"; k += 1
            os.rename(p, dst); moved.append(os.path.basename(dst))
    pj = os.path.join(root, "process.json")
    if os.path.exists(pj): os.replace(pj, os.path.join(root, f"process_prev{st}.json"))
    return moved

def movement_summary(proc):
    """the movement check in plain words for the scan page"""
    if not proc or not proc.get("passes"): return None
    rows = proc["passes"][0].get("stations") or []
    if not rows: return None
    md = max(r["deg"] for r in rows); mm = max(r["mm"] for r in rows); moved = [r["station"] for r in rows if r["moved"]]
    if not moved: return dict(level="ok", text=f"Object stayed still (max {md:.1f}° / {mm:.1f} mm)")
    return dict(level="warn", text=f"Object shifted at {len(moved)} of {len(rows)} views (max {md:.1f}° / {mm:.1f} mm), corrected",
                tip="If one part looks ragged, a soft part (arm, ear) may have sagged during the scan: rest it on the disc or against the body and scan again.")

def scan_created(sd):
    """when the scan was made: the folder's creation time (its mtime moves whenever a build or the model folder writes into
    it, so sorting by mtime put just-opened scans first; 2026-11-23, user: "recent scans shows recently opened scans, it
    should just be latest made ones")"""
    st = os.stat(sd)
    return getattr(st, "st_birthtime", None) or (st.st_ctime if os.name == "nt" else st.st_mtime)

@app.get("/api/scans")
def scans():
    out = []
    for sd in sorted(glob.glob(os.path.join(SCANS, "*")), key=scan_created, reverse=True):
        if not os.path.isdir(sd): continue
        st = [d for d in glob.glob(os.path.join(sd, "s[0-9]*")) if os.path.isdir(d) and re.fullmatch(r"s\d+", os.path.basename(d))]
        if not st and not os.path.exists(os.path.join(sd, "plan.json")): continue
        thumb = next((f for f in ("placed_small.jpg", "placed.jpg", "now_small.jpg") if os.path.exists(os.path.join(sd, f))), None)
        rd = recon_dirs(sd); best = next((r for r in rd if r["current"]), None)
        if not thumb:   # the current model's renders, else the first station's middle frame
            vc = next((r["dir"] + "/views_clean.png" for r in rd if "views_clean.png" in r["images"]), None)
            thumb = vc or ("thumb:s0" if os.path.exists(os.path.join(sd, "s0", "frames", "index.json")) else None)
        has_mesh = any(any("clean" in m for m in r["meshes"]) for r in rd)
        run = next((j for j in JOBS.values() if j.running() and os.path.basename(j.root or "") == os.path.basename(sd)), None)
        state = f"{run.kind}…" if run else ("ready" if has_mesh else ("not processed" if st else "not scanned"))
        out.append(dict(name=os.path.basename(sd), stations=len(st), ref=os.path.isdir(os.path.join(sd, "ref")), thumb=thumb,
                        hull=os.path.exists(os.path.join(sd, "carve", "hull.ply")),
                        recons=len(rd), psnr=best and best["psnr"], mtime=os.path.getmtime(sd), created=scan_created(sd), turntable=os.path.exists(os.path.join(sd, "plan.json")),
                        state=state, mesh=has_mesh, detail=(json.load(open(os.path.join(sd, "plan.json"))).get("detail") if os.path.exists(os.path.join(sd, "plan.json")) else None)))
    return out

@app.get("/api/scans/{name}")
def scan_detail(name: str):
    sd = safe(name)
    if not os.path.isdir(sd): raise HTTPException(404)
    model_folder_bg(name)   # Show folder / downloads ready without waiting (first export ~15 s for 400k faces)
    plan = json.load(open(os.path.join(sd, "plan.json"))) if os.path.exists(os.path.join(sd, "plan.json")) else None
    stations = []
    for d in sorted((d for d in glob.glob(os.path.join(sd, "s[0-9]*")) if os.path.isdir(d) and re.fullmatch(r"s\d+", os.path.basename(d))),
                    key=lambda d: int(os.path.basename(d)[1:])):
        pj = os.path.join(d, "pose.json"); ix = os.path.join(d, "frames", "index.json")
        p = json.load(open(pj)) if os.path.exists(pj) else {}
        ch = os.path.join(d, "to_s0_chain.json"); note = json.load(open(ch)).get("note") if os.path.exists(ch) else None
        stations.append(dict(name=os.path.basename(d), theta=p.get("theta"), cx=p.get("cx"), cy=p.get("cy"), h=p.get("h"),
                             frames=len(json.load(open(ix))) if os.path.exists(ix) else 0, chain_note=note))
    strokes = json.load(open(os.path.join(sd, "strokes.json"))) if os.path.exists(os.path.join(sd, "strokes.json")) else []
    proc = json.load(open(os.path.join(sd, "process.json"))) if os.path.exists(os.path.join(sd, "process.json")) else None
    imgs = sorted(os.path.basename(f) for f in glob.glob(os.path.join(sd, "*.jpg")) + glob.glob(os.path.join(sd, "*.png")))
    warn = []   # clearance warnings from the scan logs: the toolhead path near the object was not seen empty
    for lf in sorted(glob.glob(os.path.join(sd, "app_scan_*.log"))):
        for line in open(lf, encoding="utf-8", errors="replace"):
            w = scan_warning(line)
            if w: warn.append(w)
    return dict(name=name, plan=plan, stations=stations, strokes=len(strokes) if isinstance(strokes, list) else None,
                recons=recon_dirs(sd), process=proc, images=imgs, movement=movement_summary(proc), warnings=warn[-12:],
                minutes=proc.get("minutes") if proc else None)

def scan_warning(line):
    """tt_scan warning line -> {text, image}; clearance warnings get a plain sentence"""
    if "WARNING" not in line: return None
    m = re.search(r"WARNING: (\d+) points of the toolhead path not verified empty \(see (.*?\.jpg)\)", line)
    if m: return dict(kind="clearance", text=f"Toolhead path not seen empty before a turn ({m.group(1)} points): something may stick out towards the front of the disc.",
                      image=os.path.basename(m.group(2)))
    return dict(kind="other", text=line.split("WARNING", 1)[1].strip(" :")[:200], image=None)

@app.get("/api/thumb/{name}")
def scan_thumb(name: str):
    """one picture per scan for the cards: the current model's coloured front render (views_clean.png is 3 rows x
    [grey, colour, grey, colour] of 640x400; the first colour cell), cached as thumb_card.jpg; else the placement
    photo, else a station frame"""
    sd = safe(name); fin = final_dir(sd)
    vc = os.path.join(sd, fin, "views_clean.png") if fin else None
    if vc and os.path.exists(vc):
        tp = os.path.join(sd, fin, "thumb_card.jpg")
        if not os.path.exists(tp) or os.path.getmtime(tp) < os.path.getmtime(vc):
            im = cv2.imread(vc)
            if im is not None and im.shape[1] >= 1280 and im.shape[0] >= 400:
                c = im[0:400, 640:1280]; nz = np.argwhere(c.max(2) > 12)   # crop to the object, 16:9 around it
                if len(nz):
                    (y0, x0), (y1, x1) = nz.min(0), nz.max(0); cy, cx = (y0 + y1) / 2, (x0 + x1) / 2
                    h = min(400, max(y1 - y0 + 30, (x1 - x0 + 30) * 9 / 16)); w = h * 16 / 9
                    X0 = int(np.clip(cx - w / 2, 0, max(0, 640 - w))); Y0 = int(np.clip(cy - h / 2, 0, max(0, 400 - h)))
                    c = c[Y0:Y0 + int(h), X0:X0 + int(w)]
                cv2.imwrite(tp, cv2.resize(c, (384, 216)), [cv2.IMWRITE_JPEG_QUALITY, 88])
            else: tp = vc
        return FileResponse(tp, headers={"Cache-Control": "no-cache"})
    for f in ("placed_small.jpg", "placed.jpg", "now_small.jpg"):
        if os.path.exists(os.path.join(sd, f)): return FileResponse(os.path.join(sd, f))
    if os.path.exists(os.path.join(sd, "s0", "frames", "index.json")): return station_frame(name, "s0", 10)
    raise HTTPException(404)

@app.post("/api/open/{name}")
def open_folder(name: str):
    """show the scan folder (or its current model folder) in the file manager: this is a local desktop app"""
    sd = safe(name)
    if not os.path.isdir(sd): raise HTTPException(404)
    try: target = model_folder(name)   # the final model files only; no model yet: the scan folder
    except HTTPException: target = sd
    show_folder(target); return dict(msg=f"opened {os.path.relpath(target, SCANS)}")

@app.post("/api/open_exports")
def open_exports():
    d = os.path.join(u1paths.DATA, "exports"); os.makedirs(d, exist_ok=True); show_folder(d); return dict(msg="opened the exports folder")

def show_folder(p):
    """the system's file manager (2026-11-23: Linux build: xdg-open; os.startfile is Windows only)"""
    if os.name == "nt": os.startfile(p)
    else:
        try: subprocess.Popen(["open" if sys.platform == "darwin" else "xdg-open", p], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
        except FileNotFoundError: raise HTTPException(501, f"no file manager found (xdg-open): the folder is {p}")

@app.get("/api/file/{name}/{path:path}")
def scan_file(name: str, path: str):
    p = safe(name, path)
    if not os.path.isfile(p): raise HTTPException(404)
    return FileResponse(p)

@app.get("/api/frame/{name}/{station}/{k}")
def station_frame(name: str, station: str, k: int):
    ix = json.load(open(safe(name, station, "frames", "index.json"))); e = ix[max(0, min(k, len(ix) - 1))]
    return FileResponse(safe(name, station, "frames", e["file"]), headers={"X-Z": str(e["z"]), "X-Count": str(len(ix))})

MESH_LOCK = threading.Lock()
def view_mesh(src, faces=400000):
    """decimated copy (vertex colours kept) cached next to the mesh; made by app/mesh_view.py in its own process
    (2026-11-20: in-process it left ~700 MB in the app after one 4M-face owl)"""
    dst = src[:-4] + f"_view{faces // 1000}k.ply"
    with MESH_LOCK:
        if not os.path.exists(dst) or os.path.getmtime(dst) < os.path.getmtime(src):
            r = subprocess.run([PY, os.path.join(APP, "mesh_view.py"), src, dst, str(faces)], capture_output=True, text=True,
                               creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), timeout=600)
            if r.returncode != 0 or not os.path.exists(dst): raise HTTPException(500, "mesh preview failed: " + (r.stderr or r.stdout)[-300:])
    return dst

@app.get("/api/mesh/{name}/{recon}/{mesh}")
def mesh_view(name: str, recon: str, mesh: str, faces: int = 400000):
    src = safe(name, recon, mesh)
    if not os.path.exists(src): raise HTTPException(404)
    return FileResponse(view_mesh(src, faces))

def after_process(root):
    """after processing: the viewer copy of the new model, so the first view is instant"""
    fin = final_dir(root); src = os.path.join(root, fin, "mesh_clean.ply") if fin else None
    if src and os.path.exists(src):
        try: view_mesh(src)
        except Exception as e: print("view mesh:", e, flush=True)

# ------------------------------------------------------------------ jobs
class Job:
    def __init__(s, jid, kind, cmd, root, printer, env=None):
        s.id, s.kind, s.cmd, s.root, s.printer = jid, kind, cmd, root, printer
        s.lines = []; s.rc = None; s.t0 = time.time(); s.t1 = None; s.step = ""; s.stop_requested = False; s.warnings = []; s.kept = []
        s.marks = []; s.detail = "standard"; s.iters = 6000   # progress lines (time, line): stations, sweeps, steps, iterations
        # output goes to a FILE (not a pipe): a scan must survive the app window closing (a broken pipe would kill it
        # mid-stroke); the app tails the file
        ld = root if root and os.path.isdir(root) else u1paths.LOGS; os.makedirs(ld, exist_ok=True)
        s.logpath = os.path.join(ld, f"app_{kind}_{time.strftime('%Y%m%d_%H%M%S')}.log")
        e = dict(os.environ); e.update(env or {}); e["PYTHONUNBUFFERED"] = "1"; e["PYTHONIOENCODING"] = "utf-8"
        with open(s.logpath, "wb") as out:
            s.p = subprocess.Popen(cmd, cwd=os.path.dirname(next(c for c in cmd if c.endswith(".py"))), env=e, stdout=out, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                                   creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), start_new_session=os.name != "nt")   # Linux: own session, so closing the window cannot hang it up
        threading.Thread(target=s._read, daemon=True).start()
    def _read(s):
        f = open(s.logpath, "r", encoding="utf-8", errors="replace"); part = ""
        while True:
            chunk = f.read()
            if chunk:
                part += chunk; *done, part = part.split("\n")
                for line in done:
                    line = line.rstrip("\r"); s.lines.append(line)
                    if line.startswith("## step:") or line.startswith("== station"): s.step = line.strip("# =")
                    if PROG_RE.match(line): s.marks.append((time.time(), line))
                    w = scan_warning(line)
                    if w: s.warnings.append(w)
            elif s.p.poll() is not None:
                if part: s.lines.append(part)
                break
            else: time.sleep(0.2)
        f.close(); s.rc = s.p.returncode; s.t1 = time.time()
        if s.kind == "process" and s.rc == 0 and s.root: after_process(s.root)
        if s.kind == "camera" and s.rc == 0: reload_camera()
        if s.kind == "library" and s.rc == 0 and s.root and STATUS.get("head") is not None:
            try:   # record what the backgrounds show: the picked head and the disc colours (process_scan.pick_library)
                lp = os.path.join(s.root, "library.json"); lj = json.load(open(lp)); su = kit.setup_state()
                lj.update(scan_head=STATUS["head"], disc_colours=su.get("disc_colours"), disc_recommended=su.get("recommended", True))
                json.dump(lj, open(lp, "w"), indent=1)
            except Exception: pass
    def running(s): return s.rc is None
    def progress(s):
        """phase text, fraction done (0..1) and seconds left, from the log (2026-11-18: the guided Scan view)"""
        now = time.time(); M = s.marks; el = (s.t1 or now) - s.t0
        if s.kind in ("scan", "reference", "library"):
            plan = os.path.join(s.root, "library.json" if s.kind == "library" else "plan.json")
            n = len(json.load(open(plan))["thetas"]) if os.path.exists(plan) else 0
            pre, sub = ("s", "") if s.kind == "scan" else ("r", "ref" if s.kind == "reference" else "")
            done = sum(os.path.exists(os.path.join(s.root, sub, f"{pre}{k}", "pose.json")) for k in range(n))
            st = [t for t, l in M if l.startswith("== station")]; sw = [t for t, l in M if l.startswith("  sweep ")]
            if not n:
                meas = any(l.startswith("measuring the object height") for _, l in M)
                return dict(phase="Measuring the object height" if meas else "Starting", frac=0.02 if meas else 0.0, eta=None, el=round(el))
            cur = s.rc is None and len(sw) < len(st)   # a station under way
            frac = min(1.0, (done + (0.5 if cur else 0.0)) / n)
            per = (sw[-1] - st[0]) / len(sw) if sw else (LIB_EST_MIN * 60 / n if s.kind == "library" else EST_STATION_S.get(s.detail, 150))
            left = max(0.0, (n - done) * per - ((now - st[-1]) if cur and st else 0.0))
            ph = (f"Scanning: view {min(done + 1, n)} of {n}" if s.kind == "scan" else f"Empty disc: angle {min(done + 1, n)} of {n}")   # short: one line in the run panel
            return dict(phase=ph, frac=round(frac, 3), eta=None if s.rc is not None else round(left), el=round(el), stations=[done, n])
        if s.kind == "camera":   # capture: 7 disc heights + 6 grid rows (~2.5 min), fit: 4 passes (~2 min), touch: 2 x 19 probes (~2.5 min)
            L = s.lines; nd = sum(l.startswith("disc Z") for l in L); ng = sum(l.startswith("grid row") for l in L)
            nb = sum(l.startswith("  B") for l in L); fit = any(l.startswith("## step: fit") for l in L)
            touch = any(l.startswith("## step: touch") for l in L); nt = sum(l.startswith("  touch ") for l in L)
            frac = (0.35 * min(1.0, nd / 7 * 0.3 + ng / 6 * 0.7) if not fit else 0.35 + 0.3 * min(1.0, (nb + 0.5) / 4.5) if not touch
                    else 0.65 + 0.35 * min(1.0, nt / 38))
            ph = ("Touch check: probing two pockets" if touch else "Fitting the camera model" if fit
                  else f"Toolhead grid, row {ng + 1} of 6" if nd >= 7 or ng else "Empty disc, bed heights")
            eta = None if s.rc is not None or frac < 0.05 else round(el / frac * (1 - frac))
            return dict(phase=ph, frac=round(min(frac, 0.99 if s.rc is None else 1.0), 3), eta=eta, el=round(el))
        if s.kind == "process":
            steps = [l[len("## step: "):] for _, l in M if l.startswith("## step: ")]
            acc = 0.0; frac = 0.0
            for i, stp in enumerate(steps):
                w = next((v for k, v in PROC_WEIGHTS.items() if stp.startswith(k)), 0.05)
                if i < len(steps) - 1: acc += w; continue
                part = 0.5; its = [l for _, l in M if l.startswith("it ")]
                if stp.startswith("reconstruct") and its:
                    try: part = 0.3 + 0.7 * int(its[-1].split()[1]) / max(1, s.iters)
                    except ValueError: pass
                frac = acc + w * part
            frac = min(0.99 if s.rc is None else 1.0, frac / max(1e-6, PROC_TOTAL(steps))); eta = None
            if s.rc is None and frac > 0.08: eta = round(el / frac * (1 - frac))
            nice = next((v for k, v in STEP_TEXT.items() if steps and steps[-1].startswith(k)), steps[-1] if steps else "Starting")
            return dict(phase=nice, frac=round(frac, 3), eta=eta, el=round(el))
        return dict(phase=s.kind, frac=0.0, eta=None, el=round(el))
    def brief(s):
        try: pr = s.progress()
        except Exception as e: pr = dict(phase=s.step or s.kind, frac=0.0, eta=None, err=str(e)[:120])
        return dict(id=s.id, kind=s.kind, root=os.path.basename(s.root or ""), running=s.running(), rc=s.rc, step=s.step, n=len(s.lines), progress=pr, detail=s.detail,
                    warnings=s.warnings[-6:], kept=s.kept,
                    seconds=round((s.t1 or time.time()) - s.t0), printer=s.printer, stop_requested=s.stop_requested,
                    last=s.lines[-1] if s.lines else "", cmd=" ".join(os.path.basename(c) if i < 2 else c for i, c in enumerate(s.cmd)))
    def stop(s):
        s.stop_requested = True
        if s.printer:   # between strokes only: tt_scan.py checks <root>/STOP before each stroke and each sweep
            open(os.path.join(s.root, "STOP"), "w").write("app"); return "stop requested: the scan stops before its next stroke or sweep"
        if os.name == "nt": subprocess.run(["taskkill", "/PID", str(s.p.pid), "/T", "/F"], capture_output=True)
        else:   # its own process group (start_new_session): the job and the processes it started
            import signal
            try: os.killpg(s.p.pid, signal.SIGKILL)
            except ProcessLookupError: pass
        return "terminated"

JOBS = collections.OrderedDict(); JOB_N = [0]
PROG_RE = re.compile(r"^(== station|  sweep |## step: |## detail|it \d+ |measuring the object height|scan pass done|reference pass done)")
EST_STATION_S = {"quick": 75, "standard": 150, "fine": 190}   # capture seconds per station before the first is measured
# the empty-disc library (12 angles x 21 heights): ~20 min in all, the same figure the Record button shows (2026-11-23,
# user: "the text after starting background record says about 30 minutes left. when the button before said 20": the
# library used the scan default of 150 s per angle until the first angle was measured)
LIB_EST_MIN = 20
# processing time shares (cup/owl benchmarks 2026-11-18): build, carve, reconstruct, bake + re-carve, mesh, trim
PROC_WEIGHTS = {"build": 0.06, "carve": 0.06, "reconstruct pass 1": 0.55, "bake": 0.04, "reconstruct pass 2": 0.3, "mesh": 0.2, "trim": 0.03}
# 2026-11-20: processing is ONE pass by default (the movement corrections are learned in it; process_scan --passes 2
# brings the bake + second pass back), so pass 2 / bake only count when they show up in the log (PROC_TOTAL)
STEP_TEXT = {"build": "Preparing the photos", "carve": "Rough shape", "reconstruct pass 1": "Building the surface",
             "bake": "Correcting for object movement", "reconstruct pass 2": "Refining the surface", "mesh": "Making the mesh and colors",
             "trim": "Removing the disc"}
def PROC_TOTAL(steps):   # the expected total so far: a pass 2 only shows up once the movement check asks for it
    return sum(PROC_WEIGHTS.values()) - (0 if any(x.startswith("reconstruct pass 2") or x.startswith("bake") for x in steps) else PROC_WEIGHTS["bake"] + PROC_WEIGHTS["reconstruct pass 2"])
PY = sys.executable.replace("pythonw.exe", "python.exe")   # jobs run under python.exe (CREATE_NO_WINDOW: no console)

@app.get("/api/jobs")
def jobs(): return [j.brief() for j in JOBS.values()]

@app.get("/api/jobs/{jid}/log")
def job_log(jid: str, since: int = 0):
    j = JOBS.get(jid)
    if not j: raise HTTPException(404)
    return dict(lines=j.lines[since:], n=len(j.lines), job=j.brief())

@app.post("/api/jobs/{jid}/stop")
def job_stop(jid: str):
    j = JOBS.get(jid)
    if not j or not j.running(): raise HTTPException(404, "not running")
    return dict(msg=j.stop())

NAME_RE = re.compile(r"^[A-Za-z0-9_\-]{1,60}$")

def process_cmd(root, det, o=None):
    o = o or {}; cmd = [PY, "-u", os.path.join(TOOLS, "process_scan.py"), root, "--detail", det]
    if o.get("passes") not in (None, ""): cmd += ["--passes", str(int(o["passes"]))]
    for k, t in (("voxel", float), ("budget", float), ("iters", int), ("res", float)):   # Custom detail (2026-11-20)
        if o.get(k) not in (None, ""): cmd += ["--" + k, str(t(float(o[k])))]
    if o.get("skip_carve"): cmd += ["--skip-carve"]
    return cmd, {"U1_CAMERA": u1paths.cam_file(), "U1_TT_LIGHT": "1"}

# ------------------------------------------------------------------ guided flow (2026-11-18, user: "more streamlined,
# more approachable"): scan -> reference pass only if no empty-table library covers the scan's heights (the user is
# asked to take the object off first) -> processing at the same detail. State per scan name, kept while the app runs.
PIPE = {}
def needs_reference(root):
    import process_scan
    plan = json.load(open(os.path.join(root, "plan.json"))) if os.path.exists(os.path.join(root, "plan.json")) else {}
    return not os.path.isdir(os.path.join(root, "ref")) and process_scan.pick_library(plan, u1paths.cam_file(root)) is None

def pipeline_tick():
    for name, P in list(PIPE.items()):
        j = JOBS.get(P.get("job")); root = safe(name)
        if not j or j.running(): continue
        if j.rc != 0:
            P.update(stage="stopped" if j.stop_requested else "failed", msg=(j.lines[-1] if j.lines else "")[:300]); P.pop("job"); continue
        if P["stage"] == "scan":
            if needs_reference(root): P.update(stage="need_reference"); P.pop("job"); continue
            P["stage"] = "process"
        elif P["stage"] == "reference": P["stage"] = "process"
        elif P["stage"] == "process": P.update(stage="done"); P.pop("job"); continue
        if P["stage"] == "process":
            if any(x.running() and not x.printer for x in JOBS.values()): continue   # one GPU job at a time: wait
            kept = keep_previous(root); cmd, env = process_cmd(root, P["detail"], P.get("popts"))
            P["job"] = start_job("process", cmd, root, False, env, dict(P.get("popts") or {}, detail=P["detail"]))["id"]; JOBS[P["job"]].kept = kept

def _pipe_loop():
    while True:
        try: pipeline_tick()
        except Exception as e: print("pipeline:", e, flush=True)
        time.sleep(1.0)
threading.Thread(target=_pipe_loop, daemon=True).start()

@app.get("/api/pipeline")
def pipeline(): return PIPE

@app.post("/api/pipeline/{name}/continue")
def pipeline_continue(name: str):
    """the user took the object off the disc: run the reference pass, then processing"""
    P = PIPE.get(name)
    if not P or P["stage"] != "need_reference": raise HTTPException(409, "nothing to continue")
    for j in JOBS.values():
        if j.running() and j.printer: raise HTTPException(409, f"printer job {j.id} is running")
    if STATUS.get("print_state") == "printing": raise HTTPException(409, "the printer is printing")
    root = safe(name); cmd = [PY, "-u", os.path.join(TT, "tt_scan.py"), root, "--reference"]
    P.update(stage="reference", job=start_job("reference", cmd, root, True, {"U1_CAMERA": u1paths.cam_file()}, dict(detail=P["detail"]))["id"])
    return P

@app.post("/api/pipeline/{name}/dismiss")
def pipeline_dismiss(name: str): PIPE.pop(name, None); return {}

# ------------------------------------------------------------------ scan head + nozzle temperature (2026-11-20, user:
# "the app also should detect before starting is nozzle cold enough"; "for reference images, we grab one toolhead ...
# we should probably always use the same toolhead, so the background toolhead rack looks the same always")
# The empty-disc backgrounds (data/turntable_refs/front_full, 2026-11-18) were recorded with HEAD 4 (extruder3) picked
# (klippy log). tt_scan.py picks that head itself at the start of every pass (user: "its just something the app does in
# the background itself when we start a scan"); the app only checks that its nozzle is cold (it pushes the PLA disc).
COLD_C = 45
def scan_head(): return int(kit.setup_state().get("scan_head", 3))

def head_checks(st):
    """the nozzle that will push the disc (the scan head; tt_scan.py picks it itself at the start) must be cold"""
    if not st.get("ok") or not st.get("temps"): return []
    h = scan_head(); t, tg = st["temps"][h], st["targets"][h]; ok = t < COLD_C and tg == 0
    return [dict(key="cold", ok=ok, label=f"Nozzle cold ({t} °C)" if ok else (f"Nozzle hot ({t} °C)" if t >= COLD_C else f"Nozzle heating (target {tg} °C)"),
                 tip=f"Head {h + 1} turns the disc by pushing in its PLA pockets: below {COLD_C} °C only.")]

# ------------------------------------------------------------------ own background (2026-11-22, user: "the background could
# for sure change for other people setups. bundling my own scan for it is probably fine. but it should be an option to do
# the reference pass just once for users for better results down the line. not a reference pass every time"):
# an empty-disc library recorded once on this printer (tt_scan.py --library, full height like front_full: Z 255 -> 55,
# 12 angles x 10 mm since 2026-11-22, ~20 min; was 24 x 5 mm, ~50 min) into data/turntable_refs/own; process_scan.pick_library prefers it. A stopped recording continues
# where it stopped; recording again keeps the previous one as own_prev_<time>.
OWN_LIB = u1paths.OWN_LIB; BUNDLED_LIB = os.path.join(u1paths.REFS_BUNDLED, "front_full")
def lib_state(d):
    lp = os.path.join(d, "library.json")
    if not os.path.exists(lp): return None
    try: lj = json.load(open(lp))
    except Exception: return None
    n = len(lj.get("thetas", [])); done = sum(os.path.exists(os.path.join(d, f"r{k}", "pose.json")) for k in range(n))
    return dict(n=n, done=done, complete=n > 0 and done == n, t=os.path.getmtime(lp), disc_colours=lj.get("disc_colours"), disc_recommended=lj.get("disc_recommended"))

def own_job():
    return next((j for j in reversed(list(JOBS.values())) if j.kind == "library" and os.path.abspath(j.root) == os.path.abspath(OWN_LIB)), None)

@app.get("/api/background")
def background():
    import process_scan
    used = process_scan.pick_library(None); j = own_job()
    return dict(own=lib_state(OWN_LIB), bundled=lib_state(BUNDLED_LIB) is not None, using=os.path.basename(used) if used else None,
                job=j.brief() if j and (j.running() or j.rc) else None, est_min=LIB_EST_MIN, other_colours=kit.setup_state().get("recommended") is False)

@app.post("/api/background")
def background_record(b: dict = Body(default={})):
    st = STATUS
    if any(j.running() and j.printer for j in JOBS.values()): raise HTTPException(409, "a scan is running")
    if st.get("print_state") in ("printing", "paused"): raise HTTPException(409, "the printer is printing")
    if MOTION.get("running"): raise HTTPException(409, "the printer is moving")
    if st.get("homed") != "xyz": raise HTTPException(409, "not homed: home first, with the disc empty")
    hot = [c for c in head_checks(st) if c["key"] == "cold" and not c["ok"]]
    if hot: raise HTTPException(409, hot[0]["label"] + ": the nozzle pushes the PLA disc, wait until it is cold")
    s = lib_state(OWN_LIB)
    if s and s["complete"]:
        if not b.get("again"): raise HTTPException(409, "already recorded")
        os.rename(OWN_LIB, OWN_LIB + time.strftime("_prev_%Y%m%d_%H%M%S"))
    os.makedirs(OWN_LIB, exist_ok=True)
    cmd = [PY, "-u", os.path.join(TT, "tt_scan.py"), OWN_LIB, "--library", "--drive", "front", "--z-top", f"{u1io.Z_MAX:g}", "--z-end", "55", "--z-step", "10"]   # 12 angles x 21 heights (tt_scan.py LIB_PARITY)
    return start_job("library", cmd, OWN_LIB, True, {"U1_CAMERA": u1paths.cam_file()}, {})

# ------------------------------------------------------------------ camera calibration (2026-11-30, GitHub issue #1: on
# another U1 the bundled camera model put the disc 14.6 mm off and the scan stopped; the camera sits in a holder with
# some give, so every printer gets its own model). tools/calibrate_camera.py: the empty disc at 7 bed heights + the
# toolhead over a 6 x 6 grid with the bed low (nothing touches the disc), ~4 min, then a joint fit (~1 min).
CAM_EST_MIN = 7
def cam_job():
    return next((j for j in reversed(list(JOBS.values())) if j.kind == "camera"), None)

@app.get("/api/camera")
def camera_state():
    info = None
    if os.path.exists(u1paths.CAM_PRINTER):
        try: info = json.load(open(u1paths.CAM_INFO))
        except Exception: info = {}
    j = cam_job()
    # the touch check probes the PLA disc with the nozzle of the head on the carriage: it must be cold
    return dict(using="printer" if os.path.exists(u1paths.CAM_PRINTER) else "bundled", info=info, est_min=CAM_EST_MIN,
                job=j.brief() if j and (j.running() or j.rc) else None, err=(j.lines[-1] if j and j.rc not in (None, 0) and j.lines else None))

@app.post("/api/camera")
def camera_calibrate():
    st = STATUS
    if any(j.running() and j.printer for j in JOBS.values()): raise HTTPException(409, "a scan is running")
    if st.get("print_state") in ("printing", "paused"): raise HTTPException(409, "the printer is printing")
    if MOTION.get("running"): raise HTTPException(409, "the printer is moving")
    # Z 0 must be the disc top: only a homing the app ran with the turntable on counts (HOMED_TT)
    if st.get("homed") != "xyz" or not HOMED_TT[0]: raise HTTPException(409, "not homed on the disc: home first, with the turntable on and the disc empty")
    os.makedirs(u1paths.CALIB, exist_ok=True)
    return start_job("camera", [PY, "-u", os.path.join(TOOLS, "calibrate_camera.py")], u1paths.CALIB, True, {}, {})

@app.get("/api/ready")
def ready():
    """checks before a guided scan; each: ok, label (the STATE, short: 2026-11-20 user: "this should say like
    'printer printing'"), tip (what to do; shown on hover only)"""
    st = STATUS; busy = [j for j in JOBS.values() if j.running() and j.printer]
    lib_full = os.path.exists(os.path.join(BUNDLED_LIB, "library.json"))
    on = bool(st.get("ok")); kl = st.get("klipper"); ps = st.get("print_state")
    checks = [
        dict(key="printer", ok=on and kl == "ready", label="Printer connected" if on and kl == "ready" else ("Printer offline" if not on else f"Klipper {kl}"),
             tip="Switch the printer on and check it is on the same network." if not on else "Restart Klipper from the printer screen."),
        dict(key="idle", ok=on and ps not in ("printing", "paused"), label={"printing": "Printer printing", "paused": "Print paused"}.get(ps, "Printer idle") if on else "Print state unknown",
             tip="Wait for the print to finish."),
        dict(key="free", ok=not busy, label="No other scan running" if not busy else f"{busy[0].kind.capitalize()} running", tip="Wait for it or stop it." if busy else ""),
    ] + head_checks(st)
    return dict(checks=checks, ok=all(c["ok"] for c in checks), library_full=lib_full, scan_head=scan_head(), setup=kit.setup_state(),
                homed=st.get("homed") == "xyz", homing=bool(MOTION.get("running")), motion=MOTION.get("phase") if MOTION.get("running") else None,
                home_err=MOTION.get("err"), z=(st.get("pos") or [None] * 3)[2], view_z=VIEW_Z, view_range=VIEW_RANGE, homed_tt=HOMED_TT[0] > 0,
                load_z=u1io.Z_MAX, tt_seen=TT_SEEN[0] > 0, tt_age=round(time.time() - TT_SEEN[0]) if TT_SEEN[0] else None)

# ------------------------------------------------------------------ homing + "bring the disc into view" from the app
# (2026-11-21, user: "printer not homed should[n't] matter to start up ... it will home if needed when it starts";
# "turntable wont be able to detect if the bed isnt in frame. if z is in one of those edge cases, it should show a button
# to bring plate back into frame. but if not homed it should have a pop up saying that it will need to home, so no
# objects on the turntable").
# - Homing presses the nozzle on the disc centre: only with the disc empty (the app asks first). Not a step-1 check;
#   scans still refuse to start unhomed (job_start).
# - The camera sees the disc markers at Z ~55-155 (empty-disc frames front_full r0/r5: 160-300 markers at Z <= 125,
#   ~75 at 145, ~12 at 165, none from 175 on); with the bed very high (low Z) the camera looks along the disc. Out of
#   view: Z outside VIEW_RANGE. The view move goes to VIEW_Z with the toolhead at VIEW_XY (front left: the whole
#   toolhead box is >= 156 mm from the disc axis, the disc radius is 132; the gantry is then in front of the bed), in an
#   order that never brings the bed up under the toolhead: bed down first if it is above VIEW_Z, else toolhead first.
VIEW_Z, VIEW_RANGE, VIEW_XY = 120.0, (40.0, 140.0), (10.0, 10.0)
# where the view move goes (2026-11-22, user: Lower bed "goes all the way down ... lower than necessary, and also not the
# optimal height ... it should just go to the closest spot where the plate is in a good position, so it finishes
# quicker"): markers used per Z in the empty-disc frames (front_full r0/r6/r12/r18, turntable camera): Z 55: ~235,
# 65-95: 260-285 (best), 105: ~225, 115: ~190, 125: ~155, 145: ~75, 175: 0. The move goes to the nearest Z in VIEW_GOOD.
VIEW_GOOD = (60.0, 100.0)
# loading (2026-11-22, user: "when placing the subject on the turntable, z should be at its lowest ... a continue button
# after all checks complete, once pressed it lowers bed and says to put object in ... whenever you want subject in/out it
# should lower bed"): bed down to Z_MAX first (away from the toolhead: always safe), then the toolhead to the front
# position VIEW_XY (2026-11-22 user: the back park spot "put the toolhead here? it should stay in its front position":
# at the back it fills the camera picture).
LOAD_XY = VIEW_XY
# homed WITH the turntable (2026-11-22, user: "do we accept Z homing that came before the turntable placement. z before
# placing the turntable isnt what we usually use, so it should z home again. after all checks are good, continue button
# should z home then lower bed"): homing sets Z 0 by pressing the nozzle on the surface at the bed centre (the PEI sheet
# or the disc, ~10 mm apart). Only a homing the app ran (the user confirmed the turntable on, nothing on it) counts;
# forgotten when the printer is not homed any more, and on an app restart (the printer may have been homed elsewhere).
# The full G28 (the U1's homing_xyz_override module; G28 Z alone is untested there). HOMED_TT is defined next to STATUS.
MOTION = {}
def _gcode(script, timeout=400):
    for z in re.findall(r"\bZ(-?[0-9.]+)", script):
        if float(z) > u1io.Z_MAX: raise HTTPException(400, f"refusing Z {z}: above Z_MAX")
    urllib.request.urlopen(urllib.request.Request(u1io.HOST + "/printer/gcode/script?script=" + urllib.parse.quote(script), data=b""), timeout=timeout).read()

def _motion(home, view, load=False, tt=True, ignore_disc=False):
    st = STATUS
    if MOTION.get("running"): return dict(msg=MOTION.get("phase"))
    if not st.get("ok") or st.get("klipper") != "ready": raise HTTPException(409, "printer not ready")
    if st.get("print_state") in ("printing", "paused"): raise HTTPException(409, "the printer is printing")
    if any(j.running() and j.printer for j in JOBS.values()): raise HTTPException(409, "a scan is running")
    homed = st.get("homed") == "xyz"
    if not homed and not home: raise HTTPException(409, "not homed: homing needs the disc empty")
    if (not homed or home == "always") and not ignore_disc and disc_check_now().get("state") == "object":
        raise HTTPException(409, "something is on the disc: take it off first (homing presses the nozzle on the disc centre)")
    def run():
        try:
            # 2026-11-22: the stock idle timeout (~10 min) switched the motors off while the user placed the owl -> not
            # homed with an object on the disc (homing probes the centre: it has to come off again). Every app move keeps
            # the printer homed for an hour; a scan sets the same (tt_scan.py).
            try: _gcode("SET_IDLE_TIMEOUT TIMEOUT=3600")
            except Exception: pass
            if not homed or home == "always":
                MOTION["phase"] = "homing"; _gcode("G28")
                for _ in range(30):   # until the status poll sees it, so the app never reads "done but not homed"
                    if STATUS.get("homed") == "xyz": break
                    time.sleep(0.2)
                # tt=False: homed on whatever was on the bed (Setup: the PEI sheet or the turntable, unknown): not counted
                # as homed with the turntable, so a scan homes again (Z 0 on the sheet is ~10 mm below the disc top)
                HOMED_TT[0] = time.time() if tt else 0.0
            if view:
                MOTION["phase"] = "view"
                z = float(u1io.toolhead()["position"][2]); x, y = VIEW_XY
                zt = min(max(z, VIEW_GOOD[0]), VIEW_GOOD[1])   # the nearest good height (no move when already there)
                if z < zt: _gcode(f"G90\nG0 Z{zt:.1f} F900\nM400"); _gcode(f"G0 X{x:.1f} Y{y:.1f} F6000\nM400")
                else: _gcode(f"G90\nG0 X{x:.1f} Y{y:.1f} F6000\nM400"); _gcode(f"G0 Z{zt:.1f} F900\nM400")
                for _ in range(30):
                    if abs(((STATUS.get("pos") or [0, 0, -1])[2]) - zt) < 0.5: break
                    time.sleep(0.2)
            if load:
                MOTION["phase"] = "load"; x, y = LOAD_XY
                _gcode(f"G90\nG0 Z{u1io.Z_MAX:.1f} F900\nM400"); _gcode(f"G0 X{x:.1f} Y{y:.1f} F6000\nM400")
                for _ in range(30):
                    if abs(((STATUS.get("pos") or [0, 0, -1])[2]) - u1io.Z_MAX) < 0.5: break
                    time.sleep(0.2)
            MOTION.update(err=None)
        except Exception as e: MOTION.update(err=str(getattr(e, "detail", e))[:200])
        finally: MOTION["running"] = False
    MOTION.update(running=True, phase="homing" if (not homed or home == "always") else "view" if view else "load", t=time.time(), err=None)
    threading.Thread(target=run, daemon=True).start()
    return dict(msg=MOTION["phase"])

@app.post("/api/home")
def home(b: dict = Body(default={})):
    """Start's homing (disc empty, confirmed in the app), then the disc into view for placing the object"""
    return _motion(home="always" if b.get("always") else True, view=True, ignore_disc=bool(b.get("ignore_disc")))

@app.post("/api/load")
def load(b: dict = Body(default={})):
    """bed all the way down (toolhead to the front) to put the object on or take it off; home=true: home first (the
    app has asked: turntable on, nothing on it), so Z 0 is the disc top"""
    if STATUS.get("homed") != "xyz" and not b.get("home"): raise HTTPException(409, "not homed")
    return _motion(home="always" if b.get("home") else False, view=False, load=True, tt=not b.get("sheet"), ignore_disc=bool(b.get("ignore_disc")))

@app.post("/api/view")
def view(b: dict = Body(default={})):
    """bring the disc into the camera's view; home=true: home first if needed (the app has asked for an empty disc)"""
    return _motion(home=bool(b.get("home")), view=True, ignore_disc=bool(b.get("ignore_disc")))

# ------------------------------------------------------------------ turntable kit: first-start setup + printing the
# bundled turntable plates from any heads (2026-11-20, user: "it shows you loaded filament, recommending white and black
# and then printing once ready ... print the turntable files from filament in any toolhead ... other color filament ...
# optional non recommended option"). Logic in app/kit.py.
import kit
KIT_PRINT = {}   # the kit print we started: plate, file, map, t
KIT_LOCK = threading.Lock()
def kit_watch(st):
    """note a finished kit plate in data/setup.json (printed: {plate: time}); by file name, so a print started before
    an app restart counts too; each finished print once (noted: "<file>:<duration>")"""
    f = st.get("filename") or ""
    if st.get("print_state") != "complete" or not f.startswith(kit.UPLOAD_PREFIX): return
    tag = f"{f}:{st.get('print_duration')}"
    if KIT_PRINT.get("noted") == tag: return
    KIT_PRINT["noted"] = tag; su = kit.setup_state()
    if su.get("noted") == tag: return
    key = next((p["key"] for p in kit.manifest()["plates"] if f.endswith(p["file"])), None)
    if key: pr = su.get("printed", {}); pr[key] = time.time(); kit.save_setup(dict(printed=pr, noted=tag))

def kit_heads():
    return kit.heads(lambda q, timeout=4: u1io.query(q, timeout=timeout))

@app.get("/api/kit")
def kit_info():
    m = kit.manifest(); out = dict(kit=m, setup=kit.setup_state(), printing=None)
    try:
        H = kit_heads(); sug = kit.suggest(H); out.update(heads=H, suggest=sug, eval=kit.evaluate(H, sug) if sug else None)
    except Exception as e: out.update(heads=None, err=str(e)[:200])
    st = STATUS; f = st.get("filename") or ""
    if f.startswith(kit.UPLOAD_PREFIX) and st.get("print_state") in ("printing", "paused", "complete", "error", "cancelled"):
        out["printing"] = dict(file=f, state=st["print_state"], progress=st.get("progress"), seconds=st.get("print_duration"),
                               plate=next((p["key"] for p in m["plates"] if any(f.endswith(x) for x in [p["file"], *[v["file"] for v in (p.get("variants") or {}).values()]])), None))
    return out

@app.post("/api/kit/check")
async def kit_check(req: Request):
    b = await req.json(); H = kit_heads(); sel = {"dark": b.get("dark"), "light": b.get("light")}
    return kit.evaluate(H, sel)

@app.post("/api/kit/print")
def kit_print(b: dict = Body(...)):
    """upload the bundled plate (guards remapped) and start it with the head map. dry=true: everything but the upload
    and the start (returns the command). Sync (thread pool): the upload blocks."""
    m = kit.manifest()
    plate = next((p for p in m["plates"] if p["key"] == b.get("plate")), None)
    if not plate: raise HTTPException(400, "unknown plate")
    st = STATUS
    if not b.get("dry"):
        if not st.get("ok") or st.get("klipper") != "ready": raise HTTPException(409, "printer not ready")
        if st.get("print_state") in ("printing", "paused"): raise HTTPException(409, "the printer is printing")
        if any(j.running() and j.printer for j in JOBS.values()): raise HTTPException(409, "a scan is running")
        if LAST_TRACK.get("used", 0) >= 3 and time.time() - LAST_TRACK.get("t", 0) < 20:
            raise HTTPException(409, "the camera still sees the turntable on the bed: take it off and put the PEI sheet on")
    H = kit_heads(); sel = {"dark": b.get("dark"), "light": b.get("light")}; ev = kit.evaluate(H, sel)
    if not ev["ok"]: raise HTTPException(409, " ".join(ev["problems"]))
    if not ev["recommended"] and not b.get("allow_other"): raise HTTPException(409, "other colors need the 'use other colors' option")
    try: plate = kit.variant(plate, ev.get("material"))   # PLA or PETG file for the loaded filament
    except ValueError as e: raise HTTPException(409, str(e))
    mapping = {int(k): int(sel[r]) for k, r in plate["roles"].items()}
    data, n = kit.prepare(plate, mapping); fname = kit.UPLOAD_PREFIX + plate["file"]
    cmd = kit.start_command(plate, mapping, fname)
    if b.get("dry"): return dict(dry=True, command=cmd, guards=n, bytes=len(data), map=mapping, file=plate["file"], material=plate.get("material", "PLA"))
    def printer_free():   # fresh, not the 1 s poll: two clicks in a row must not start two prints
        r = u1io.query("print_stats=state&webhooks=state", timeout=4)["status"]
        if r["webhooks"]["state"] != "ready" or r["print_stats"]["state"] in ("printing", "paused"): raise HTTPException(409, "the printer is printing")
    with KIT_LOCK:
        printer_free(); kit.upload(u1io.HOST, fname, data)
        printer_free(); kit.send_gcode(u1io.HOST, cmd)
        STATUS["print_state"] = "printing"   # until the next poll
    KIT_PRINT.clear(); KIT_PRINT.update(plate=plate["key"], file=fname, map=mapping, t=time.time())
    kit.save_setup(dict(disc_colours=dict(dark=H[sel["dark"]]["colour"], light=H[sel["light"]]["colour"]), recommended=bool(ev["recommended"])))
    return dict(msg=f"{plate['name']} print started", command=cmd)

@app.get("/api/setup")
def setup_get(): return kit.setup_state()   # local file only: the app picks its start tab from it at once

@app.post("/api/setup")
async def setup_save(req: Request):
    b = await req.json(); keep = {k: b[k] for k in ("done", "skipped", "printed", "scan_head", "bg_skipped", "cam_skipped", "install_video_seen") if k in b}
    return kit.save_setup(keep)

@app.get("/kit/{fname}")
def kit_file(fname: str):
    p = os.path.join(APP, "turntable_kit", os.path.basename(fname))
    if not os.path.isfile(p): raise HTTPException(404)
    return FileResponse(p, filename=os.path.basename(p))

@app.get("/api/export/{name}")
def export_mesh(name: str, fmt: str = "stl", colours: int = 4):
    """the final mesh as STL / OBJ / PLY, from the scan's model folder; 3mf: a Snapmaker Orca project with the model
    painted in up to 4 colour groups (tools/colour3mf.py, made on first request, redone when the model changes)"""
    if fmt not in ("stl", "obj", "ply", "3mf"): raise HTTPException(400, "fmt: stl, obj, ply or 3mf")
    md = model_folder(name)
    if fmt == "3mf":   # colours=1: one filament (the same project, unpainted)
        f = colour_3mf(name, md, 1 if colours == 1 else 4)
        return FileResponse(f, filename=os.path.basename(f))
    return FileResponse(os.path.join(md, f"{name}.{fmt}"), filename=f"{name}.{fmt}")

C3MF_LOCK = {}; C3MF_BG = set()
def c3mf_path(md, name, k): return os.path.join(md, f"{name}_colour.3mf" if k > 1 else f"{name}_1colour.3mf")
def colour_3mf(name, md, k=4):
    """<model>/<name>_colour.3mf (k = 4: up to 4 colour groups) or <name>_1colour.3mf (k = 1), + .json palette; newer
    than the model's PLY or made now"""
    ply = os.path.join(md, f"{name}.ply"); out = c3mf_path(md, name, k)
    with C3MF_LOCK.setdefault((name, k), threading.Lock()):
        import colour3mf   # made again when the model or the exporter (colour3mf.py) is newer
        newest = max(os.path.getmtime(ply), os.path.getmtime(colour3mf.__file__))
        if not (os.path.exists(out) and os.path.exists(out + ".json") and os.path.getmtime(out) >= newest):
            try: colour3mf.export(ply, out, k, title=name)
            except ValueError as e: raise HTTPException(409, str(e))
    return out

def c3mf_fresh(sd, name, k):
    """the scan's colour 3MF (k colours) exists and is newer than its final mesh, its model PLY and the exporter"""
    import colour3mf
    f = c3mf_path(os.path.join(sd, "model"), name, k) + ".json"; src = final_mesh(sd); ply = os.path.join(sd, "model", f"{name}.ply")
    if not (src and os.path.exists(f) and os.path.exists(ply)): return False
    return os.path.getmtime(f) >= max(os.path.getmtime(src), os.path.getmtime(ply), os.path.getmtime(colour3mf.__file__))

def _c3mf_warm():
    """the colour 3MFs made ahead (2026-11-24 user: "the open in orca colours didnt show 4 colors and which they are until
    i clicked on it. it should show once i go into the scan"): every 30 s, the newest scan whose colour 3MF is missing or
    older than its model (a build just finished, or the exporter changed) gets both (colours, then 1 colour), one scan
    per round; not while a job runs (a scan's timing, a build's CPU)"""
    time.sleep(15)
    while True:
        try:
            if not any(j.running() for j in JOBS.values()):
                for sd in sorted(glob.glob(os.path.join(SCANS, "*")), key=os.path.getmtime, reverse=True):
                    name = os.path.basename(sd)
                    if not os.path.isdir(sd) or name in C3MF_BG or not final_mesh(sd): continue
                    todo = [k for k in (4, 1) if not c3mf_fresh(sd, name, k)]
                    if not todo: continue
                    C3MF_BG.add(name)
                    try:
                        md = model_folder(name)
                        for k in todo: colour_3mf(name, md, k)
                    except Exception: pass
                    finally: C3MF_BG.discard(name)
                    break
        except Exception: pass
        time.sleep(30)
threading.Thread(target=_c3mf_warm, daemon=True).start()

@app.get("/api/model3mf/{name}/{fname}")
def model_3mf(name: str, fname: str):
    """the colour 3MF at a path ending in .3mf: Snapmaker Orca's open link downloads it and needs the extension"""
    f = colour_3mf(name, model_folder(name), 1 if fname.endswith("_1colour.3mf") else 4)
    return FileResponse(f, filename=os.path.basename(f), media_type="application/octet-stream")

@app.post("/api/open_orca/{name}")
def open_orca(name: str, req: Request, colours: int = 4):
    """open the colour 3MF in Snapmaker Orca (2026-11-24 user: 'an alternative "open in snapmaker orca" button with a
    "snapmaker-orca://open?file=" link format'): the slicer's URL handler downloads the file from this app. Made here
    first, so the slicer's download does not wait on it. Launched from the backend: the app window does not follow
    custom-scheme links."""
    f = colour_3mf(name, model_folder(name), 1 if colours == 1 else 4)
    q = urllib.parse.quote
    url = f"http://127.0.0.1:{req.url.port or 8765}/api/model3mf/{q(name)}/{q(os.path.basename(f))}"
    link = "snapmaker-orca://open?file=" + q(url, safe="")
    try:
        if os.name == "nt": os.startfile(link)
        else: subprocess.Popen(["xdg-open", link], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError: raise HTTPException(409, "Snapmaker Orca is not installed (or does not handle snapmaker-orca:// links)")
    return dict(link=link)

@app.get("/api/palette/{name}")
def palette(name: str):
    """the colour 3MF's filament colours (its buttons say how many). null while it is being made: the first ask starts
    making it in the background (~15 s), so the count is there by the time it is wanted"""
    sd = safe(name); f = os.path.join(sd, "model", f"{name}_colour.3mf.json")
    if c3mf_fresh(sd, name, 4): return json.load(open(f))
    if name not in C3MF_BG and final_mesh(sd):
        C3MF_BG.add(name)
        def run():
            try: colour_3mf(name, model_folder(name), 4)
            except Exception: pass
            finally: C3MF_BG.discard(name)
        threading.Thread(target=run, daemon=True).start()
    return None

def final_mesh(sd):
    """the scan's final mesh: process.json "final", else the newest reconstruction"""
    pj = os.path.join(sd, "process.json")
    final = json.load(open(pj)).get("final") if os.path.exists(pj) else None
    cands = ([os.path.join(sd, final)] if final else []) + sorted(glob.glob(os.path.join(sd, "neus*")), key=os.path.getmtime, reverse=True)
    return next((os.path.join(d, m) for d in cands for m in ("mesh_clean.ply", "mesh.ply") if os.path.exists(os.path.join(d, m))), None)

MODEL_BUSY = set(); MODEL_LOCK = threading.Lock(); MODEL_BUILD = {}
def model_folder_bg(name):
    """make/refresh the model folder in a thread (once at a time per scan); errors (no mesh yet) are ignored"""
    with MODEL_LOCK:
        if name in MODEL_BUSY: return
        MODEL_BUSY.add(name)
    def run():
        try: model_folder(name)
        except Exception: pass
        finally:
            with MODEL_LOCK: MODEL_BUSY.discard(name)
    threading.Thread(target=run, daemon=True).start()

def model_folder(name):
    """<scan>/model/: only what matters (2026-11-22 user: "it should have a dedicated folder where final model files are
    stored for the scan, and the show folder leads there"): <name>.stl / .obj / .ply (colour) + preview.png, made from
    the final mesh; redone when the final mesh changes (model_source.json in the scan folder, not in model/)"""
    sd = safe(name); src = final_mesh(sd)
    if not src: raise HTTPException(404, "no mesh yet: process the scan first")
    md = os.path.join(sd, "model"); os.makedirs(md, exist_ok=True); mark = os.path.join(sd, "model_source.json")
    key = dict(src=os.path.relpath(src, sd), mtime=os.path.getmtime(src))
    old = json.load(open(mark)) if os.path.exists(mark) else None
    want = [os.path.join(md, f"{name}.{e}") for e in ("stl", "obj", "ply")]
    if old != key or not all(os.path.exists(f) for f in want):
      with MODEL_BUILD.setdefault(name, threading.Lock()):
        old = json.load(open(mark)) if os.path.exists(mark) else None
        if old == key and all(os.path.exists(f) for f in want): return md
        import trimesh
        m = trimesh.load(src, process=False)
        for f in want: m.export(f + ".part", file_type=f.rsplit(".", 1)[1]); os.replace(f + ".part", f)
        d = os.path.dirname(src)
        prev = next((os.path.join(d, f) for f in ("views_clean.png", "views.png", "thumb_card.jpg") if os.path.exists(os.path.join(d, f))), None)
        for f in glob.glob(os.path.join(md, "preview.*")): os.remove(f)
        if prev: shutil.copy2(prev, os.path.join(md, "preview" + os.path.splitext(prev)[1]))
        json.dump(key, open(mark, "w"))
    return md

# ------------------------------------------------------------------ building needs an NVIDIA GPU (2026-11-23)
# user: on PCs without one, "scan only, build elsewhere": scans work anywhere; Build checks the GPU first, and a scan
# can be exported (station build on the CPU + zip, tools/export_scan.py) and imported on a PC that has one.
# Linux also builds on an AMD GPU: PyTorch's ROCm build answers the same torch.cuda calls.
GPU = dict(checked=False, ok=False, name="", why="checking")
NO_GPU = "no NVIDIA graphics card with CUDA found" if os.name == "nt" else "no NVIDIA (CUDA) or AMD (ROCm) graphics card found"
NO_CARD = "no NVIDIA graphics card found" if os.name == "nt" else "no NVIDIA or AMD graphics card found"
def recon_python():
    p = os.path.join(ROOT, ".venv_recon", *(("Scripts", "python.exe") if os.name == "nt" else ("bin", "python")))
    return p if os.path.exists(p) else PY
def amd_gpu():   # Linux: an AMD GPU for ROCm with >= 4 GB of its own VRAM, as setup.sh (an iGPU reports its small carve-out)
    if not os.path.exists("/dev/kfd"): return False
    for f in glob.glob("/sys/class/drm/card*/device/mem_info_vram_total"):
        try:
            if open(os.path.join(os.path.dirname(f), "vendor")).read().strip() == "0x1002" and int(open(f).read()) >= 4 << 30: return True
        except (OSError, ValueError): pass
    return False
def gpu_check():
    if os.environ.get("U1_TEST_NO_GPU"):   # tests: the no-GPU path on a PC that has one
        GPU.update(ok=False, why=NO_GPU, checked=True); return
    try:
        r = subprocess.run([recon_python(), "-c", "import torch\nok = torch.cuda.is_available()\nprint('GPU', torch.cuda.get_device_name(0) if ok else '-')\nimport skimage, trimesh, pymeshlab\nprint('LIBS ok')\nimport triton\nprint('TRITON ok')"],
                           capture_output=True, text=True, timeout=180, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        out = r.stdout + r.stderr; name = next((l[4:].strip() for l in out.splitlines() if l.startswith("GPU ")), "")
        if "No module named 'torch'" in out:   # no PyTorch: no supported card, or installed without model building
            nv = shutil.which("nvidia-smi") or os.path.exists(os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "nvidia-smi.exe"))
            nv = nv or (os.name != "nt" and amd_gpu())
            GPU.update(ok=False, why=("model building is not installed on this PC: Start menu > U1 Scan Studio > Repair or add model building" if os.name == "nt"
                                      else "model building is not installed on this PC: run ./setup.sh --gpu yes in the app folder") if nv
                       else NO_CARD)
        elif name in ("", "-"): GPU.update(ok=False, why=NO_GPU)
        elif "LIBS ok" not in out: GPU.update(ok=False, name=name, why="model-building components incomplete: " + (out.strip().splitlines() or ["?"])[-1][:160])
        else: GPU.update(ok=True, name=name, why="", slow="TRITON ok" not in out)   # no triton: eager PyTorch (surface_recon), ~6x slower
    except Exception as e: GPU.update(ok=False, why=f"check failed: {str(e)[:120]}")
    GPU["checked"] = True
threading.Thread(target=gpu_check, daemon=True).start()

@app.get("/api/gpu")
def gpu_get(): return GPU

@app.post("/api/scans/{name}/export")
def scan_export(name: str):
    root = safe(name)
    if not os.path.isdir(root): raise HTTPException(404, "no such scan")
    if any(j.running() and not j.printer for j in JOBS.values()): raise HTTPException(409, "another build or export is running")
    out = os.path.join(u1paths.DATA, "exports", name + ".zip")
    return start_job("export", [PY, "-u", os.path.join(TOOLS, "export_scan.py"), root, out], root, False, {}, {}) | dict(out=out)

@app.post("/api/scans/import")
async def scan_import(req: Request):
    """a scan exported on another PC (zip from export_scan.py): unpacked into the scans folder under a free name"""
    import zipfile, tempfile
    form = await req.form(); up = form.get("file")
    if up is None: raise HTTPException(400, "no file")
    tmpd = tempfile.mkdtemp(prefix="u1import_", dir=u1paths.DATA); zp = os.path.join(tmpd, "in.zip")
    try:
        with open(zp, "wb") as f:
            while True:
                chunk = await up.read(1 << 22)
                if not chunk: break
                f.write(chunk)
        with zipfile.ZipFile(zp) as z:
            names = [n for n in z.namelist() if not n.endswith("/")]
            tops = {n.split("/")[0] for n in names}
            if len(tops) != 1: raise HTTPException(400, "not a scan export (one folder expected)")
            top = tops.pop()
            if not any(n == f"{top}/plan.json" or n.startswith(f"{top}/s0/") for n in names): raise HTTPException(400, "not a scan export (no plan.json / s0)")
            base = re.sub(r"[^A-Za-z0-9_-]", "_", top)[:60] or "imported"; name = base; k = 2
            while os.path.exists(os.path.join(SCANS, name)): name = f"{base}_{k}"; k += 1
            dst = os.path.join(SCANS, name); real = os.path.realpath(dst)
            for n in names:   # no paths out of the scan folder (zip slip)
                rel = n[len(top) + 1:]
                if not rel: continue
                p = os.path.realpath(os.path.join(dst, rel))
                if not p.startswith(real + os.sep): raise HTTPException(400, "bad path in the zip")
            tmpx = os.path.join(tmpd, "x"); z.extractall(tmpx)
            shutil.move(os.path.join(tmpx, top), dst)
        return dict(name=name)
    finally: shutil.rmtree(tmpd, ignore_errors=True)

@app.post("/api/jobs")
async def job_start(req: Request):
    b = await req.json(); kind = b.get("kind"); name = b.get("name", "")
    if not NAME_RE.match(name or ""): raise HTTPException(400, "scan name: letters, digits, - and _ only")
    root = safe(name); o = b.get("options", {})
    printer = kind in ("scan", "reference", "library")
    for j in JOBS.values():
        if j.running() and (j.printer and printer): raise HTTPException(409, f"printer job {j.id} is running")
        if j.running() and (not j.printer and not printer): raise HTTPException(409, f"processing job {j.id} is running (one GPU job at a time)")
    if printer:
        if STATUS.get("print_state") in ("printing", "paused"): raise HTTPException(409, "the printer is printing")
        if kind in ("scan", "reference", "library"):
            if STATUS.get("homed") != "xyz": raise HTTPException(409, "not homed: Start homes first, with the disc empty")
            hot = [c for c in head_checks(STATUS) if c["key"] == "cold" and not c["ok"]]
            if hot: raise HTTPException(409, hot[0]["label"] + ": the nozzle pushes the PLA disc, wait until it is cold")   # never overridable
        cmd = [PY, "-u", os.path.join(TT, "tt_scan.py"), root]
        if kind == "scan":
            det = o.get("detail") or "standard"   # capture preset (tt_scan.py CAPTURE); fields below override it
            if det not in ("quick", "standard", "fine"): raise HTTPException(400, "detail: quick, standard or fine")
            cmd += ["--detail", det, "--drive", o.get("drive", "front")]
            for k in ("stations", "per"):
                if o.get(k) not in (None, ""): cmd += ["--" + k, str(int(o[k]))]
            for k in ("z_top", "z_end", "z_step"):
                if o.get(k) not in (None, ""): cmd += ["--" + k.replace("_", "-"), str(float(o[k]))]
            if o.get("brackets"): cmd += ["--brackets", str(o["brackets"])]
            if o.get("local_rec") and CAMERA.get("local_rec"): cmd += ["--local-rec"]   # else HTTP snapshot sweeps (any firmware)
            if o.get("trust_r") not in (None, "", 0, "0"): cmd += ["--trust-r", str(float(o["trust_r"]))]   # USER-confirmed object radius only
        elif kind == "reference": cmd += ["--reference"]
        elif kind == "library": cmd += ["--library", "--drive", o.get("drive", "front")]
        os.makedirs(root, exist_ok=True)
        env = {"U1_CAMERA": u1paths.cam_file()}
    elif kind == "process":
        if not os.path.isdir(root): raise HTTPException(404, "no such scan")
        if GPU["checked"] and not GPU["ok"]:
            raise HTTPException(409, f"Building the 3D model needs an NVIDIA graphics card{'' if os.name == 'nt' else ' or an AMD one'} ({GPU['why']}). Export the scan and build it on a PC that has one.")
        det = o.get("detail") or "standard"   # processing preset (process_scan.py DETAIL)
        if det not in ("quick", "standard", "fine"): raise HTTPException(400, "detail: quick, standard or fine")
        cmd, env = process_cmd(root, det, o)
    else: raise HTTPException(400, "unknown job kind")
    kept = keep_previous(root) if kind == "process" else []   # a rebuild keeps the previous model as an earlier version
    b = start_job(kind, cmd, root, printer, env, o); JOBS[b["id"]].kept = kept; b["kept"] = kept
    return b

def start_job(kind, cmd, root, printer, env, o):
    JOB_N[0] += 1; jid = f"j{JOB_N[0]}"; j = Job(jid, kind, cmd, root, printer, env)
    j.detail = o.get("detail") or (json.load(open(os.path.join(root, "plan.json"))).get("detail") if os.path.exists(os.path.join(root, "plan.json")) else None) or "standard"
    j.iters = int(float(o.get("iters") or 0)) or {"quick": 2500, "standard": 5000, "fine": 6000}.get(j.detail, 6000)
    JOBS[jid] = j
    if kind == "scan" and o.get("auto_process"):   # guided flow: scan -> (reference pass) -> process, see pipeline_tick
        po = o.get("process") or None   # Custom: the build settings (detail preset + overrides) for the process step
        PIPE[os.path.basename(root)] = dict(detail=(po or {}).get("detail") or j.detail, stage="scan", job=jid, t=time.time(), popts=po,
                                            custom=bool(po and set(po) - {"detail"} or any(k in o for k in ("stations", "per", "z_step", "z_top", "z_end", "brackets", "trust_r"))))
    return j.brief()

@app.post("/api/estop")
def estop():
    """Klipper emergency stop (heaters + motors off immediately; Klipper needs a FIRMWARE_RESTART afterwards)."""
    if not u1io.HOST: raise HTTPException(409, "no printer set up")
    urllib.request.urlopen(urllib.request.Request(u1io.HOST + "/printer/emergency_stop", data=b""), timeout=5).read()
    return dict(msg="emergency stop sent")

@app.get("/")
def index(): return FileResponse(os.path.join(APP, "static", "index.html"), headers={"Cache-Control": "no-store"})
class _Static(StaticFiles):
    """2026-11-23: no Cache-Control made the window keep an old style.css / app.js after an update (heuristic caching,
    even across a reload): revalidate every time (ETag -> 304, no download when unchanged)"""
    async def get_response(self, path, scope):
        r = await super().get_response(path, scope); r.headers["Cache-Control"] = "no-cache"; return r
app.mount("/static", _Static(directory=os.path.join(APP, "static")), name="static")

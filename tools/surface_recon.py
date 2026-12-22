"""Repeatable detailed-surface reconstruction for a U1 turn scan (v2 of neus_recon.py). One command:
    .venv_recon\\Scripts\\python tools\\surface_recon.py <root> [options]
<root> = a turn-scan folder with registered stations s0..sN (to_s0_chain.json) and carve/hull_voxels.npz (carve_multi.py).
Steps: prep (pixels + cameras, cached in <out>/data.pt) -> train -> extract -> photo texture -> renders + report.

Model: neural SDF rendered NeuS-style, multi-resolution hash grid (pure PyTorch, torch.compile'd: ~6x faster than eager;
needs triton-windows, installed in .venv_recon). Cameras: the fixed U1 camera; per frame the object pose = bed Z, plate
tilt and the station registration, plus a learned per-station pose correction (s0 fixed). Rendered colour = object +
(1 - opacity) * empty-plate photo. Quality measures over v1:
  - coarse-to-fine: hash levels are switched on progressively, the finite-difference step follows the finest level
  - curvature loss (mean |Laplacian of the SDF|) against lumps on untextured areas
  - lighting-aware colour: the colour net also sees the normal and view direction in the CHASSIS frame (the chamber
    light is fixed to the chassis while the object turns), so shading is not baked into the shape
  - held-out frames (every 10th) give an honest PSNR; mesh colours are projected from the photos (visibility-tested)
options: --iters 30000 --rays 1024 (2048 overflows 12 GB with the pixel data -> 10x slower) --curv 5e-4 --res 0.25 --out neus2
         --steps prep,train,eval,extract,texture,render  --budget 150e6 (pixels kept; video frames are subsampled)
Data (recon_data.py): station sweeps (snapshots, or video with exposure passes) and push videos (per-frame poses).
outputs (<root>/<out>/): mesh.ply (photo colours), mesh_net.ply (network colours), model.pt, poses.json, report.json,
views.png, log.txt"""
import os, sys, json, time, math
import numpy as np, cv2, torch, torch.nn as nn, torch.nn.functional as F
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__))); import cam
from neus_recon import ray_box, neus_alpha, weights_from_alpha, skew_exp, par
import recon_data
# ROCm: TF32 off (hipBLASLt rejects it on RDNA4 and retries every matmul without it)
torch.backends.cuda.matmul.allow_tf32 = torch.version.hip is None; dev = "cuda"
import torch._dynamo; torch._dynamo.config.cache_size_limit = 64
SC = 50.0  # mm per normalised unit
# U1_POSE_FROM=200: free the per-station pose corrections from that iteration (default: after 2000 / iters//4). Early
# freeing lets the coarse levels find object movement between stations (2026-11-17 plush) before the surface sets.
POSE_FROM = {} if "U1_POSE_FROM" not in os.environ else type("D", (dict,), {"get": lambda self, k, d: int(os.environ["U1_POSE_FROM"])})()
LOG_EVERY = 500
ACC_ENT = float(os.environ.get("U1_ACC_ENT", "0"))  # ray-opacity entropy weight (2026-11-20 test; 0 = off)
TOOLS = os.path.dirname(os.path.abspath(__file__))

def arg(a, k, d): return type(d)(a[a.index(k) + 1]) if k in a else d

# ---------------------------------------------------------------- model
class HashGrid(nn.Module):
    def __init__(s, L=16, Fd=2, T=2 ** 19, base=16, finest=640):
        super().__init__(); b = math.exp(math.log(finest / base) / (L - 1)); s.res = [int(base * b ** l) for l in range(L)]; s.T = T; s.L = L
        s.emb = nn.Parameter(torch.empty(L, T, Fd).uniform_(-1e-4, 1e-4))
        s.register_buffer("off", torch.tensor([[i >> 2 & 1, i >> 1 & 1, i & 1] for i in range(8)]))
        s.register_buffer("lmask", torch.ones(L)); s.out_dim = L * Fd; s.Fd = Fd
    def set_active(s, n): s.lmask.copy_((torch.arange(s.L, device=s.lmask.device) < n).float())
    def forward(s, x):
        out = []
        for l, r in enumerate(s.res):
            p = x * r; p0 = torch.floor(p); w = p - p0; c = p0.long()[:, None, :] + s.off
            if (r + 2) ** 3 <= s.T: idx = (c[..., 0] * (r + 2) + c[..., 1]) * (r + 2) + c[..., 2]
            else: idx = (c[..., 0] ^ (c[..., 1] * 2654435761) ^ (c[..., 2] * 805459861)) % s.T
            wf = torch.where(s.off.bool(), w[:, None, :], 1 - w[:, None, :]); wc = wf[..., 0] * wf[..., 1] * wf[..., 2]
            out.append((F.embedding(idx.clamp(0, s.T - 1), s.emb[l]) * wc[..., None]).sum(1) * s.lmask[l])
        return torch.cat(out, -1)

class SDFNet(nn.Module):
    def __init__(s, lo, hi):
        super().__init__(); s.register_buffer("lo", lo); s.register_buffer("hi", hi); s.enc = HashGrid()
        s.mlp = nn.Sequential(nn.Linear(3 + s.enc.out_dim, 64), nn.Softplus(beta=100), nn.Linear(64, 64), nn.Softplus(beta=100), nn.Linear(64, 16))
    def forward(s, x):
        h = s.mlp(torch.cat([x, s.enc(((x - s.lo) / (s.hi - s.lo)).clamp(0, 1))], -1)); return h[:, :1], h[:, 1:]

K6 = torch.tensor([[1, 0, 0], [-1, 0, 0], [0, 1, 0], [0, -1, 0], [0, 0, 1], [0, 0, -1.0]])
def sdf_fd(fn, x, eps):
    """central differences: sdf, feature, gradient and Laplacian from 7 evaluations."""
    P = torch.cat([x, (x[:, None] + eps * K6.to(x.device)).reshape(-1, 3)]); d, f = fn(P); n = len(x)
    d0, dn = d[:n], d[n:].reshape(n, 6)
    g = torch.stack([dn[:, 0] - dn[:, 1], dn[:, 2] - dn[:, 3], dn[:, 4] - dn[:, 5]], -1) / (2 * eps)
    lap = (dn.sum(1, keepdim=True) - 6 * d0) / eps ** 2
    return d0, f[:n], g, lap

class ColorNet(nn.Module):
    def __init__(s, nst, emb=8):
        super().__init__(); s.emb = nn.Embedding(nst, emb); nn.init.zeros_(s.emb.weight)
        s.mlp = nn.Sequential(nn.Linear(3 + 3 + 3 + 3 + 3 + 15 + emb, 64), nn.ReLU(), nn.Linear(64, 64), nn.ReLU(), nn.Linear(64, 3))
    def forward(s, x, n, v, nw, vw, f, e): return torch.sigmoid(s.mlp(torch.cat([x, n, v, nw, vw, f, e], -1)))

class Recon:
    def __init__(s, data):
        s.d = data; npg, nag = len(data["pose_kind"]), len(data["app_names"]); ctr = torch.tensor(data["ctr"], dtype=torch.float32)
        lo = (torch.tensor(data["lo"], dtype=torch.float32) - ctr) / SC; hi = (torch.tensor(data["hi"], dtype=torch.float32) - ctr) / SC; lo[2] = 0.0
        s.lo, s.hi = lo.to(dev), hi.to(dev); s.ctr = ctr.to(dev)
        s.net = SDFNet(s.lo, s.hi).to(dev); s.col = ColorNet(nag).to(dev); s.var = nn.Parameter(torch.tensor(0.3, device=dev))
        s.pw = nn.Parameter(torch.zeros(npg, 3, device=dev)); s.pt = nn.Parameter(torch.zeros(npg, 3, device=dev))  # pose corrections
        s.lg0 = torch.tensor(np.asarray(data["app_gain0"]), dtype=torch.float32, device=dev); s.lg = nn.Parameter(s.lg0.clone())  # log exposure gains
        s.pg0 = next(i for i, kd in enumerate(data["pose_kind"]) if kd[0] == "station")  # s0: fixed
        s.smooth = torch.tensor(np.asarray(data["smooth"]), device=dev).long().reshape(-1, 2)
        M = torch.tensor(data["M"], dtype=torch.float32, device=dev)
        s.Mr = M[:, :, :3]; s.Mt = (M[:, :, 3] - s.ctr) / SC; s.C = torch.tensor(data["C"], dtype=torch.float32, device=dev)
        s.fpg = torch.tensor(data["pg"], device=dev).long(); s.fag = torch.tensor(data["ag"], device=dev).long(); s.D = data["D"].to(dev)
        # 2026-11-23: without triton (or U1_NO_COMPILE=1) eager PyTorch: same result, ~6x slower
        import importlib.util; comp = importlib.util.find_spec("triton") is not None and not os.environ.get("U1_NO_COMPILE")
        s.fnet = torch.compile(s.net) if comp else s.net; s.fcol = torch.compile(s.col) if comp else s.col; s.eps = 1.0 / SC
    def cell(s, n):  # finest active cell size (normalised units)
        return float((s.hi - s.lo).max()) / s.net.enc.res[n - 1]
    def rays(s, f, u, v):
        dw = s.D[v.long() * cam.W + u.long()]; si = s.fpg[f]; Rf = skew_exp(s.pw)[si] @ s.Mr[f]  # chassis -> object (approx. rotation)
        o = (skew_exp(s.pw)[si] @ ((s.Mr[f] @ s.C) / SC + s.Mt[f])[..., None])[..., 0] + s.pt[si]; d = (Rf @ dw[..., None])[..., 0]
        return o, F.normalize(d, dim=-1), s.fag[f], Rf, dw  # pose group used above; appearance group returned
    @torch.no_grad()
    def upsample(s, o, d, z, n_imp):
        B, N = z.shape; sdf = s.fnet((o[:, None] + d[:, None] * z[..., None]).reshape(-1, 3))[0].reshape(B, N)
        for i, s_ in enumerate((64, 128, 256, 512)):
            ps, ns = sdf[:, :-1], sdf[:, 1:]; dist = z[:, 1:] - z[:, :-1]; mid = (ps + ns) / 2
            cosv = (ns - ps) / (dist + 1e-5); cosv = torch.minimum(cosv, torch.cat([torch.zeros_like(cosv[:, :1]), cosv[:, :-1]], -1)).clamp(-1e3, 0)
            pc, nc = torch.sigmoid((mid - cosv * dist * 0.5) * s_), torch.sigmoid((mid + cosv * dist * 0.5) * s_)
            w = weights_from_alpha(((pc - nc + 1e-5) / (pc + 1e-5)).clamp(0, 1)) + 1e-5
            cdf = torch.cat([torch.zeros_like(w[:, :1]), torch.cumsum(w / w.sum(-1, keepdim=True), -1)], -1)
            u = ((torch.arange(n_imp // 4, device=dev) + 0.5) / (n_imp // 4)).expand(B, -1).contiguous()
            ix = torch.searchsorted(cdf, u, right=True).clamp(1, cdf.shape[1] - 1)
            c0, c1, z0, z1 = cdf.gather(1, ix - 1), cdf.gather(1, ix), z.gather(1, ix - 1), z.gather(1, ix)
            zn = z0 + (u - c0) / (c1 - c0 + 1e-8) * (z1 - z0)
            sn = s.fnet((o[:, None] + d[:, None] * zn[..., None]).reshape(-1, 3))[0].reshape(B, -1)
            z, order = torch.sort(torch.cat([z, zn], -1), -1); sdf = torch.cat([sdf, sn], -1).gather(1, order)
        return z
    def render(s, o, d, ai, Rf, dw, cos_anneal=1.0, n_c=64, n_i=64, train=True):
        """colour (exposure gain applied), opacity, gradients, Laplacian, inside-box mask."""
        near, far = ray_box(o, d, s.lo, s.hi); far = torch.where(far > near + 1e-4, far, near + 1e-3)
        t = (torch.arange(n_c, device=dev) + (torch.rand(len(o), n_c, device=dev) if train else 0.5)) / n_c
        z = s.upsample(o, d, near[:, None] + (far - near)[:, None] * t, n_i)
        dist = torch.cat([z[:, 1:] - z[:, :-1], (far - z[:, -1]).clamp_min(1e-4)[:, None]], -1)
        zm = z + dist * 0.5; B, N = zm.shape; p = (o[:, None] + d[:, None] * zm[..., None]).reshape(-1, 3)
        sdf, feat, g, lap = sdf_fd(s.fnet, p, s.eps); inv_s = torch.exp(s.var * 10).clamp(1e-6, 1e6)
        dd = d[:, None].expand(B, N, 3).reshape(-1, 3)
        al = neus_alpha(sdf, g, dd, dist.reshape(-1, 1), inv_s, cos_anneal).reshape(B, N)
        inside = ((p >= s.lo) & (p <= s.hi)).all(-1).reshape(B, N); al = al * inside; w = weights_from_alpha(al)
        n = F.normalize(g, dim=-1).reshape(B, N, 3); nw = torch.einsum("bij,bni->bnj", Rf, n)  # object -> chassis: R^T n
        vw = dw[:, None].expand(B, N, 3)
        rgb = s.fcol(p, n.reshape(-1, 3), dd, nw.reshape(-1, 3), vw.reshape(-1, 3), feat, s.col.emb(ai)[:, None].expand(B, N, -1).reshape(B * N, -1)).reshape(B, N, 3)
        return (w[..., None] * rgb).sum(1) * torch.exp(s.lg[ai])[:, None], w.sum(1), g.reshape(B, N, 3), lap.reshape(B, N), inside

def hull_sdf_at(R, p):
    X = p * SC + R.ctr; g = R.hs; shape = torch.tensor(g.shape, device=dev, dtype=torch.float32)
    q = ((X - R.org) / R.vs - 0.5) / (shape - 1) * 2 - 1
    return F.grid_sample(g[None, None], q[None, None, None, :, [2, 1, 0]], align_corners=True, padding_mode="border").reshape(-1, 1) / SC

def ckpt(R): return dict(net=R.net.state_dict(), col=R.col.state_dict(), var=R.var.detach(), pw=R.pw.detach(), pt=R.pt.detach(), lg=R.lg.detach())
def load(R, ck):
    R.net.load_state_dict(ck["net"]); R.col.load_state_dict(ck["col"]); R.var.data.copy_(ck["var"]); R.pw.data.copy_(ck["pw"]); R.pt.data.copy_(ck["pt"])
    if "lg" in ck: R.lg.data.copy_(ck["lg"])

# ---------------------------------------------------------------- train
def train(R, data, od, iters, nray, wcurv, log):
    return _train(R, data, od, iters, nray, wcurv, log, pixels(R, data))

GPU_PIXELS = 60e6  # larger pixel tables stay in (pinned) CPU RAM; batches are gathered there and copied
# 2026-11-24 (user's Fedora laptop, RTX 3050 4 GB): Standard's 40e6 pixels went to the GPU (<= 60e6) and training ran
# out of memory. The tables now go to the GPU only when they fit next to what training itself needs (TRAIN_GPU_GB,
# measured peak without the tables); else pinned CPU RAM (slower, same result). U1_GPU_PIXELS=<n> forces the cut.
TRAIN_GPU_GB = float(os.environ.get("U1_TRAIN_GPU_GB", "3.0"))
def pixels_home(n, bpp):
    if os.environ.get("U1_GPU_PIXELS"): return dev if n <= float(os.environ["U1_GPU_PIXELS"]) else "cpu"
    if n > GPU_PIXELS: return "cpu"
    free, total = torch.cuda.mem_get_info()
    need = n * bpp / 2**30; fits = need <= free / 2**30 - TRAIN_GPU_GB
    print(f"pixel tables {need:.2f} GB; GPU free {free / 2**30:.2f} of {total / 2**30:.2f} GB, training needs ~{TRAIN_GPU_GB:g} GB "
          f"-> {'GPU' if fits else 'CPU RAM (this card is too small to hold them)'}", flush=True)
    return dev if fits else "cpu"
class Pixels:
    def __init__(s, R, data):
        R.org = torch.tensor(data["org"], dtype=torch.float32, device=dev); R.vs = float(data["vs"]); R.hs = data["hull_sdf"].to(dev)
        n = len(data["f"])
        bpp = 8 + 8 + sum(data[k].element_size() * (data[k][0].numel() if data[k].dim() > 1 else 1) for k in ("u", "v", "rgb", "bg", "lab", "flag"))   # f as long + the train/held-out index
        s.home = pixels_home(n, bpp)
        put = (lambda x: x.to(dev)) if s.home == dev else (lambda x: x.contiguous().pin_memory())
        s.f, s.u, s.v = put(data["f"].long()), put(data["u"]), put(data["v"])
        s.rgb, s.bg, s.lab, s.flag = put(data["rgb"]), put(data["bg"]), put(data["lab"].clone()), put(data["flag"])
        with torch.no_grad():  # object label only where the carved hull is also hit (silhouettes spill onto the plate)
            for i in range(0, n, 1 << 20):
                sl = slice(i, i + (1 << 20)); f, u, v = (x[sl].to(dev) for x in (s.f, s.u, s.v))
                o, d, *_ = R.rays(f, u, v); near, far = ray_box(o, d, R.lo, R.hi); t = near.clone(); hit = torch.zeros_like(t, dtype=torch.bool)
                for _ in range(150):
                    sd = hull_sdf_at(R, o + d * t[:, None])[:, 0]; hit |= (sd < 0.002) & (t < far); t = t + sd.clamp_min(0.004) * 0.9
                lb = s.lab[sl].to(dev); lb[(lb == 1) & ~hit] = 255; s.lab[sl] = lb.to(s.home)
        fz = torch.tensor(np.asarray(data["fz"]), dtype=torch.float32)
        hold_f = (torch.floor(fz + 1e-3) % 10 == 5).to(s.home)  # held out: bed-Z bands 5..6, 15..16, ... (video neighbours are near-duplicates)
        if hold_f.all() or not hold_f.any():   # step sweeps on a 10 mm grid ending in 5 (2026-11-17 plush): every 5th height
            zs = np.unique(np.round(np.asarray(data["fz"]), 2)); rank = {z: i for i, z in enumerate(zs)}
            hold_f = torch.tensor([rank[round(float(z), 2)] % 5 == 2 for z in np.asarray(data["fz"])]).to(s.home)
        hold = hold_f[s.f]; s.tr = torch.nonzero(~hold)[:, 0]; s.ho = torch.nonzero(hold)[:, 0]
        print(f"pixels: {n} on {s.home}, train {len(s.tr)}, held out {len(s.ho)}", flush=True)
    def batch(s, j):
        j = j.to(s.home); g = lambda x: x[j].to(dev, non_blocking=True)
        return g(s.f), g(s.u), g(s.v), g(s.rgb).float() / 255, g(s.bg).float() / 255, g(s.lab), g(s.flag)
    def sample(s, n): return s.tr[torch.randint(0, len(s.tr), (n,), device=s.tr.device)]

_PIX = {}
def pixels(R, data):
    if "v" not in _PIX: _PIX["v"] = Pixels(R, data)
    return _PIX["v"]

def composite(R, c, acc, gt, bg, flag):
    """object colour over the empty-plate photo; without a background photo the transparent part takes the observed
    colour, so only the opaque part is constrained."""
    nobg = (flag & 2) > 0; return c + (1 - acc[:, None]) * torch.where(nobg[:, None], gt, bg)

SPLIT = [int(os.environ.get("U1_RAY_SPLIT", "1"))]
def _train(R, data, od, iters, nray, wcurv, log, PX):
    guard = data["guard"].to(dev); gshape = torch.tensor(guard.shape, device=dev)
    # 1) init the SDF to the carved hull (all levels on); a warm start (--init-from, pass 2 after the station poses were
    # corrected: the s0 frame is unchanged, so the trained surface is still valid) skips it and the coarse-to-fine ramp
    warm = getattr(R, "warm", False)
    opt0 = torch.optim.Adam(R.net.parameters(), lr=5e-3)
    for it in range(0 if warm else 1500 if iters >= 10000 else 600):
        p = R.lo + (R.hi - R.lo) * torch.rand(16384, 3, device=dev); tgt = hull_sdf_at(R, p).clamp(-0.1, 0.1)
        sd, _, g, _ = sdf_fd(R.fnet, p, 1.0 / SC)
        loss = (sd.clamp(-0.1, 0.1) - tgt).abs().mean() + 0.02 * ((g.norm(dim=-1) - 1) ** 2).mean()
        opt0.zero_grad(); loss.backward(); opt0.step()
    if not warm: print(f"init fit L1 {SC * loss.item():.2f} mm-ish", flush=True)
    else: print("warm start from the previous pass", flush=True)
    # 2) NeuS, coarse to fine
    base = (1e-2, 2e-3, 2e-3, 2e-3, 3e-4, 1e-3)
    opt = torch.optim.Adam([{"params": R.net.enc.parameters()}, {"params": R.net.mlp.parameters()}, {"params": R.col.parameters()},
                            {"params": [R.var]}, {"params": [R.pw, R.pt]}, {"params": [R.lg]}], lr=1e-3, eps=1e-15)
    L0, Lstep = (R.net.enc.L if warm else 6), max(1, int(0.4 * iters / 10)); t0 = time.time()
    for it in range(iters + 1):
        nlev = min(R.net.enc.L, L0 + it // Lstep); R.net.enc.set_active(nlev); R.eps = max(R.cell(nlev), 0.2 / SC)
        fr = min(1.0, it / 500) * (0.5 * (1 + math.cos(math.pi * it / iters)) * 0.95 + 0.05)
        for gi, b in zip(opt.param_groups, base): gi["lr"] = b * fr
        if it < POSE_FROM.get(iters, min(2000, iters // 4)): R.pw.data.zero_(); R.pt.data.zero_()
        R.pw.data[R.pg0] = 0; R.pt.data[R.pg0] = 0
        # 2026-11-24 (RTX 3050 4 GB: out of memory even with the pixel tables in CPU RAM): the step's rays are split into
        # SPLIT parts whose gradients add up (the same step as one batch, only slower); the split doubles whenever a
        # step runs out of GPU memory. 12 GB cards keep 1 part.
        wc = wcurv * min(1.0, it / min(2000, iters / 5))
        while True:
            try:
                opt.zero_grad(); k = SPLIT[0]
                for ch in PX.sample(nray).chunk(k):
                    f, u, v, gt, bg, lab, flag = PX.batch(ch)
                    o, d, ai, Rf, dw = R.rays(f, u, v)
                    c, acc, g, lap, inside = R.render(o, d, ai, Rf, dw, cos_anneal=1.0 if warm else min(1.0, it / min(5000, iters / 2)))
                    rgb = composite(R, c, acc, gt, bg, flag)
                    # clipped channels (>= 250) only say "at least this bright": penalise a render that is too dark, not too bright
                    res = torch.where(gt >= 250 / 255, torch.clamp(rgb - gt, max=0.0), rgb - gt)
                    l_rgb = F.smooth_l1_loss(res, torch.zeros_like(res), beta=0.05)
                    m = lab != 255
                    l_mask = F.binary_cross_entropy(acc[m].clamp(1e-3, 1 - 1e-3), lab[m].float()) if m.any() else torch.zeros((), device=dev)
                    ins = inside.float(); l_eik = (((g.norm(dim=-1) - 1) ** 2) * ins).sum() / ins.sum().clamp_min(1)
                    l_curv = (lap.abs() * ins).sum() / ins.sum().clamp_min(1)
                    l_ray = l_rgb + 0.05 * l_mask + 0.1 * l_eik + wc * l_curv
                    if ACC_ENT > 0 and it > iters // 4:   # half-transparent rays (fog -> ragged sheets at the level set): solid or empty
                        a_ = acc.clamp(1e-4, 1 - 1e-4); l_ray = l_ray + ACC_ENT * (-(a_ * torch.log(a_) + (1 - a_) * torch.log(1 - a_))).mean()
                    (l_ray / k).backward()
                    if k > 1: del c, g, lap, inside, o, d, ai, Rf, dw, res, l_ray
                p = R.lo + (R.hi - R.lo) * torch.rand(8192, 3, device=dev); X = p * SC + R.ctr
                gi_ = ((X - R.org) / R.vs).long(); okg = ((gi_ >= 0) & (gi_ < gshape)).all(-1); gi_ = torch.minimum(gi_.clamp_min(0), gshape - 1)
                outside = (~guard[gi_[:, 0], gi_[:, 1], gi_[:, 2]] | ~okg).float()
                l_free = (F.relu(0.02 - R.fnet(p)[0][:, 0]) * outside).sum() / outside.sum().clamp_min(1)
                # pose prior: the object lies on the plate -> yaw and XY slide are free-ish, tilt is mild (it can rock), lift is not
                l_pose = 1e-3 * ((R.pw[:, 2] ** 2).sum() + (R.pt[:, :2] ** 2).sum()) + 0.1 * (R.pw[:, :2] ** 2).sum() + 10.0 * (R.pt[:, 2] ** 2).sum()
                if len(R.smooth):  # push frames: the pose changes smoothly from frame to frame
                    a_, b_ = R.smooth[:, 0], R.smooth[:, 1]; l_pose = l_pose + 100.0 * (((R.pw[a_] - R.pw[b_]) ** 2).sum() + ((R.pt[a_] - R.pt[b_]) ** 2).sum())
                l_pose = l_pose + 1e-2 * ((R.lg - R.lg0) ** 2).sum()
                (1.0 * l_free + l_pose).backward()
                opt.step(); break
            except torch.OutOfMemoryError:
                if SPLIT[0] >= 32: raise
                opt.zero_grad(set_to_none=True); SPLIT[0] *= 2
                c = acc = g = lap = inside = o = d = ai = Rf = dw = res = l_ray = rgb = None   # free the failed part's tensors
                torch.cuda.empty_cache()
                msg = f"GPU memory full at iteration {it}: each step now in {SPLIT[0]} parts ({nray // SPLIT[0]} rays each; same result, slower)"
                print(msg, flush=True); log.write(msg + "\n"); log.flush()
        if it % LOG_EVERY == 0:
            psnr = -10 * torch.log10(((rgb - gt) ** 2).mean()).item()
            msg = (f"it {it} {time.time() - t0:.0f}s psnr {psnr:.2f} mask {l_mask.item():.3f} eik {l_eik.item():.4f} curv {l_curv.item():.2f} "
                   f"lev {nlev} eps {SC * R.eps:.2f}mm s {torch.exp(R.var * 10).item():.0f} pose {np.degrees(R.pw.norm(dim=-1).max().item()):.2f}deg {SC * R.pt.norm(dim=-1).max().item():.2f}mm"
                   f" gpu {torch.cuda.max_memory_allocated() / 2**30:.2f}GB" + (f" split {SPLIT[0]}" if SPLIT[0] > 1 else ""))
            print(msg, flush=True); log.write(msg + "\n"); log.flush()
        if it % 5000 == 0 and it > 0: torch.save(ckpt(R), os.path.join(od, "model.pt"))
    torch.save(ckpt(R), os.path.join(od, "model.pt"))

@torch.no_grad()
def evaluate(R, data, nray=1024, n=32768):
    """PSNR on the held-out frames (bed-Z bands), object pixels only (not blown out), so the plate does not inflate it."""
    PX = pixels(R, data); R.net.enc.set_active(R.net.enc.L); R.eps = 0.2 / SC
    ok = (PX.lab[PX.ho] == 1) & ((PX.flag[PX.ho] & 1) == 0); hob = PX.ho[ok]
    if len(hob) == 0: return float("nan")
    g = torch.Generator(device=hob.device).manual_seed(0); sel = hob[torch.randperm(len(hob), device=hob.device, generator=g)[:n]]; err = []
    for i in range(0, len(sel), nray):
        f, u, v, gt, bg, lab, flag = PX.batch(sel[i:i + nray]); o, d, ai, Rf, dw = R.rays(f, u, v)
        c, acc, *_ = R.render(o, d, ai, Rf, dw, train=False); err.append(((composite(R, c, acc, gt, bg, flag) - gt) ** 2).mean(1))
    return float(-10 * torch.log10(torch.cat(err).mean()))

# ---------------------------------------------------------------- mesh
@torch.no_grad()
def extract(R, data, od, res):
    from skimage.measure import marching_cubes
    import trimesh
    R.net.enc.set_active(R.net.enc.L)
    lo, hi = R.lo.cpu().numpy() * SC + data["ctr"], R.hi.cpu().numpy() * SC + data["ctr"]
    axes = [np.arange(lo[i], hi[i], res) for i in range(3)]; shape = [len(x) for x in axes]
    # 2026-11-18: the grid is built per x slab on the GPU (the full float64 grid at 0.25 mm was 278M points = 6.7 GB
    # and ran the PC out of memory on a 180 mm object)
    S = np.empty(shape, np.float32); ctr_t = torch.tensor(np.asarray(data["ctr"], np.float32), device=dev)
    ay, az = (torch.tensor(x, dtype=torch.float32, device=dev) for x in axes[1:])
    YY, ZZ = torch.meshgrid(ay, az, indexing="ij"); YZ = torch.stack([YY.ravel(), ZZ.ravel()], -1); ch = 1 << 18
    for ix, xv in enumerate(axes[0]):
        q = (torch.cat([torch.full((len(YZ), 1), float(xv), device=dev), YZ], -1) - ctr_t) / SC
        S[ix] = torch.cat([R.net(q[i:i + ch])[0][:, 0] for i in range(0, len(q), ch)]).reshape(shape[1], shape[2]).cpu().numpy()
    S[:, :, 0] = np.maximum(S[:, :, 0], 1e-3)
    V, Fc, _, _ = marching_cubes(S, 0.0); V = V * res + lo
    mesh = trimesh.Trimesh(V, Fc, process=True); comps = mesh.split(only_watertight=False)
    mesh = max(comps, key=lambda m: len(m.faces))
    Vn = torch.from_numpy(((mesh.vertices - data["ctr"]) / SC).astype(np.float32)).to(dev); cols = []
    for i in range(0, len(Vn), 65536):
        x = Vn[i:i + 65536]; sd, f, g, _ = sdf_fd(R.net, x, 0.2 / SC); n = F.normalize(g, dim=-1)
        e = R.col.emb.weight.mean(0, keepdim=True).expand(len(n), -1); up = torch.tensor([0, 0, 1.0], device=dev).expand(len(n), 3)
        cols.append(R.col(x, n, -n, n, -up, f, e).cpu().numpy())  # head-on, lit as seen from above
    c = (np.concatenate(cols) * 255).clip(0, 255).astype(np.uint8); mesh.visual.vertex_colors = np.c_[c, np.full(len(c), 255, np.uint8)]
    mesh.export(os.path.join(od, "mesh_net.ply")); return mesh

@torch.no_grad()
def photo_texture(R, data, mesh, od, per_station=6):
    """vertex colour = visibility-tested, cos^3-weighted mean of the photos (refined poses)."""
    V = mesh.vertices.astype(np.float64); N = mesh.vertex_normals; Xn = (V - data["ctr"]) / SC
    acc = np.zeros((len(V), 3)); wsum = np.zeros(len(V))
    Rd = skew_exp(R.pw).cpu().numpy(); pt = R.pt.cpu().numpy(); Mr = R.Mr.cpu().numpy(); Mt = R.Mt.cpu().numpy(); C = np.array(data["C"])
    pg = np.asarray(data["pg"]); ag = np.asarray(data["ag"]); names = data["app_names"]
    normal = np.array([("_pass" not in nm or nm.endswith("_pass0")) and not nm.startswith("push") for nm in names])
    for si, kind in enumerate(data["pose_kind"]):
        if kind[0] != "station": continue
        fis = np.nonzero((pg == si) & normal[ag])[0]
        if len(fis) == 0: continue
        fis = fis[np.linspace(0, len(fis) - 1, min(per_station, len(fis))).round().astype(int)]
        for fi in fis:
            Rinv = np.linalg.inv(Mr[fi]); P = SC * ((Rd[si].T @ (Xn - pt[si]).T).T - Mt[fi]) @ Rinv.T  # object -> chassis
            u, dep = cam.project(par, P); ui = np.round(u).astype(int)
            ok = (dep > 0) & (ui[:, 0] >= 0) & (ui[:, 0] < cam.W) & (ui[:, 1] >= 0) & (ui[:, 1] < cam.H)
            zb = np.full((cam.H // 2 + 1, cam.W // 2 + 1), np.inf); q = ui[ok] // 2; np.minimum.at(zb, (q[:, 1], q[:, 0]), dep[ok])
            vis = np.zeros(len(V), bool); vis[ok] = dep[ok] <= zb[q[:, 1], q[:, 0]] + 1.0
            vd = C - P; vd /= np.linalg.norm(vd, axis=1, keepdims=True); nw = N @ (Rd[si] @ Mr[fi])  # normals to chassis
            cosv = np.einsum("ij,ij->i", nw / np.linalg.norm(nw, axis=1, keepdims=True), vd)
            w = np.where(vis & (cosv > 0.2), cosv ** 3, 0.0)
            fp = data["names"][fi]; fp = fp if os.path.isabs(fp) else os.path.join(TOOLS, fp)  # prep stores paths relative to tools/
            img = cv2.imread(fp); cidx = np.nonzero(w)[0]
            acc[cidx] += w[cidx, None] * img[ui[cidx, 1], ui[cidx, 0]][:, ::-1]; wsum[cidx] += w[cidx]
    has = wsum > 0; col = np.asarray(mesh.visual.vertex_colors)[:, :3].astype(float).copy()
    col[has] = acc[has] / wsum[has, None]
    m2 = mesh.copy(); m2.visual.vertex_colors = np.c_[col.clip(0, 255).astype(np.uint8), np.full(len(col), 255, np.uint8)]
    m2.export(os.path.join(od, "mesh.ply")); return float(has.mean())

def render_views(mesh_path, out, nf=150000):
    import pymeshlab, trimesh
    from meshrender import render
    ms = pymeshlab.MeshSet(); ms.load_new_mesh(mesh_path)
    if ms.current_mesh().face_number() > nf: ms.meshing_decimation_quadric_edge_collapse(targetfacenum=nf, preservenormal=True)
    m = ms.current_mesh(); col = (m.vertex_color_matrix()[:, :3] * 255).astype(float)
    mesh = trimesh.Trimesh(m.vertex_matrix(), m.face_matrix(), process=False); ctr = mesh.bounds.mean(0); rows = []
    for az, el in [(30, 35), (150, 35), (270, 35), (90, 80), (210, 10), (330, 10)]:
        a, _, s = render(mesh, az, el, 640, 400, center=ctr); b, _, _ = render(mesh, az, el, 640, 400, cols=col, center=ctr, scale=s)
        rows.append(cv2.hconcat([a, b]))
    cv2.imwrite(out, cv2.vconcat([cv2.hconcat(rows[i:i + 2]) for i in range(0, 6, 2)]))

def main():
    a = sys.argv; root = os.path.abspath(a[1]); od = os.path.join(root, arg(a, "--out", "neus2")); os.makedirs(od, exist_ok=True)
    steps = arg(a, "--steps", "prep,train,eval,extract,texture,render").split(",")
    rep_p = os.path.join(od, "report.json"); rep = json.load(open(rep_p)) if os.path.exists(rep_p) else {}
    dp = os.path.join(od, "data.pt"); data = torch.load(dp, weights_only=False) if os.path.exists(dp) and "--reprep" not in a else None
    # --fast (target: whole scan < 30 min): every 3rd video frame (prep 9 -> ~3 min) and 6000 iterations (39 -> ~8 min),
    # the coarse-to-fine schedule scaled to the iteration count
    fast = "--fast" in a; fstep = arg(a, "--frame-step", 3 if fast else 1)
    budget = arg(a, "--budget", 150e6)
    if data is not None and (data.get("frame_step", 1) != fstep or data.get("budget", 150e6) != budget): data = None
    if data is None or data.get("version") != 3:
        t_ = time.time(); data = recon_data.prepare(root, dp, budget, frame_step=fstep); rep["prep_s"] = round(time.time() - t_)
    R = Recon(data); t0 = time.time()
    if "--init-from" in a:   # warm start: surface + colour from an earlier pass; pose corrections start at zero (baked)
        ck = torch.load(os.path.join(root, arg(a, "--init-from", ""), "model.pt"), weights_only=False)
        R.net.load_state_dict(ck["net"]); R.col.load_state_dict(ck["col"]); R.var.data.copy_(ck["var"])
        if "lg" in ck and ck["lg"].shape == R.lg.shape: R.lg.data.copy_(ck["lg"])
        R.warm = True; rep["init_from"] = arg(a, "--init-from", "")
    if "train" in steps:
        log = open(os.path.join(od, "log.txt"), "a")
        cfg = dict(iters=arg(a, "--iters", 6000 if fast else 30000), rays=arg(a, "--rays", 1024), curv=arg(a, "--curv", 5e-4))
        train(R, data, od, cfg["iters"], cfg["rays"], cfg["curv"], log); rep.update(config=cfg, train_s=round(time.time() - t0))
        sg = [i for i, kd in enumerate(data["pose_kind"]) if kd[0] == "station"]
        json.dump(dict(stations=[data["pose_kind"][i][1] for i in sg], rot_deg=np.degrees(R.pw.detach()[sg].norm(dim=-1).cpu().numpy()).round(2).tolist(),
                       shift_mm=(SC * R.pt.detach()[sg].cpu().numpy()).round(2).tolist(),
                       exposure_gain={n: round(float(np.exp(g)), 3) for n, g in zip(data["app_names"], R.lg.detach().cpu().numpy())}),
                  open(os.path.join(od, "poses.json"), "w"), indent=1)
        json.dump(rep, open(rep_p, "w"), indent=1)
    else:
        load(R, torch.load(os.path.join(od, "model.pt"), weights_only=False))
    if "eval" in steps:
        rep["heldout_psnr"] = round(evaluate(R, data), 2); json.dump(rep, open(rep_p, "w"), indent=1)
    if "extract" in steps:
        mesh = extract(R, data, od, arg(a, "--res", 0.25)); rep.update(verts=len(mesh.vertices), faces=len(mesh.faces), extent_mm=np.ptp(mesh.vertices, 0).round(1).tolist())
    if "texture" in steps:
        import trimesh
        mesh = trimesh.load(os.path.join(od, "mesh_net.ply")); rep["photo_coloured_frac"] = photo_texture(R, data, mesh, od)
    if "render" in steps:
        render_views(os.path.join(od, "mesh.ply"), os.path.join(od, "views.png"))
    json.dump(rep, open(rep_p, "w"), indent=1); print(json.dumps(rep, indent=1))

if __name__ == "__main__":
    main()


"""Detailed surface from all registered turn stations: neural SDF (NeuS volume rendering) with a multi-resolution hash
grid in pure PyTorch. Cameras: the fixed U1 camera; per frame the object pose = bed Z (mv), plate tilt (coef) and the
station's registration to s0 (to_s0_chain.json), plus a learned per-station pose correction (s0 fixed).
Pixels: frames with an empty-plate photo at the same bed Z, inside the projected (dilated) visual hull. Rendered colour
= object + (1 - opacity) * empty-plate pixel, so the plate itself explains the background. Weak silhouette loss,
free-space loss outside the dilated hull (the hull over-covers the object), eikonal loss. Init: SDF of the carved hull.
usage: python neus_recon.py <root> [--iters 20000] [--rays 1536] [--res 0.3] [--prep-only]
out: <root>/neus/{data.pt, model.pt, mesh.ply, poses.json, log.txt, check_*.jpg}"""
import os, sys, json, glob, time, math
import numpy as np, cv2, torch, torch.nn as nn, torch.nn.functional as F
sys.path.insert(0, os.path.dirname(__file__)); import cam
from carve_multi import Station, par, HERE
from scipy.ndimage import binary_dilation, distance_transform_edt, label
# ROCm: TF32 off (hipBLASLt rejects it on RDNA4 and retries every matmul without it)
torch.backends.cuda.matmul.allow_tf32 = torch.version.hip is None; dev = "cuda"
SC = 50.0  # mm per normalised unit

def arg(a, k, d): return type(d)(a[a.index(k) + 1]) if k in a else d

# ---------------------------------------------------------------- data
def prepare(root, out):
    empty = os.path.join(HERE, "..", "data", "scans", "empty_plate")
    ks = sorted(int(os.path.basename(d)[1:]) for d in glob.glob(os.path.join(root, "s[0-9]*")) if os.path.exists(os.path.join(d, "to_s0_chain.json")))
    st = [Station(os.path.join(root, f"s{k}"), empty) for k in ks]
    h = np.load(os.path.join(root, "carve", "hull_voxels.npz")); occ, org, vs = h["occ"], np.array(h["origin"], float), float(h["voxel"])
    idx = np.argwhere(occ); P = (idx + 0.5) * vs + org; lo, hi = P.min(0), P.max(0); ctr = (lo + hi) / 2; ctr[2] = 0.0
    dil = binary_dilation(occ, iterations=int(round(3.0 / vs)))  # free-space guard: 3 mm around the hull
    roi_occ = binary_dilation(occ, iterations=int(round(5.0 / vs)))
    Pr = (np.argwhere(roi_occ[::2, ::2, ::2]) * 2 + 1.0) * vs + org  # coarse ROI points
    # direction table (world) for every pixel
    uu, vv = np.meshgrid(np.arange(cam.W), np.arange(cam.H)); pix = np.c_[uu.ravel(), vv.ravel()].astype(np.float64)
    r = cv2.undistortPoints(pix.reshape(-1, 1, 2), cam.K(par), np.array(par["dist"])).reshape(-1, 2)
    D = np.c_[r, np.ones(len(r))] @ cam.rot(par["ypr"]); D /= np.linalg.norm(D, axis=1, keepdims=True)
    fr_M, fr_st, fr_name = [], [], []; cols = {k: [] for k in ("f", "u", "v", "rgb", "bg", "lab")}
    for si, (k, s) in enumerate(zip(ks, st)):
        A = np.array([[1, 0, 0], [0, 1, 0], [-s.coef[0], -s.coef[1], 1.0]]); a0 = np.array([0, 0, -s.coef[2]])
        for (z, fimg, femp) in s.fr:
            # world P -> s0:  R (A (P + z mv) + a0) + t
            M = np.c_[s.R @ A, s.R @ (A @ (z * s.mv) + a0) + s.t]
            img, emp = cv2.imread(fimg), cv2.imread(femp)
            u, dep = cam.project(par, s.to_b(s.from_s0(Pr)) - z * s.mv); ui = np.round(u).astype(int)
            ok = (dep > 0) & (ui[:, 0] >= 0) & (ui[:, 0] < cam.W) & (ui[:, 1] >= 0) & (ui[:, 1] < cam.H)
            roi = np.zeros((cam.H, cam.W), np.uint8); roi[ui[ok, 1], ui[ok, 0]] = 1
            roi = cv2.dilate(roi, np.ones((17, 17), np.uint8)) & s.plate_mask(z)
            sil = s.silhouette(img, emp, 28.0, 1)
            lab = np.full(sil.shape, 255, np.uint8); lab[cv2.erode(sil, np.ones((5, 5), np.uint8)) > 0] = 1
            lab[cv2.dilate(sil, np.ones((9, 9), np.uint8)) == 0] = 0
            g = np.median(img) / max(np.median(emp), 1); bg = np.clip(emp.astype(np.float32) * g, 0, 255).astype(np.uint8)
            yy, xx = np.nonzero(roi); fi = len(fr_M)
            cols["f"].append(np.full(len(xx), fi, np.int16)); cols["u"].append(xx.astype(np.int16)); cols["v"].append(yy.astype(np.int16))
            cols["rgb"].append(img[yy, xx][:, ::-1]); cols["bg"].append(bg[yy, xx][:, ::-1]); cols["lab"].append(lab[yy, xx])
            fr_M.append(M); fr_st.append(si); fr_name.append(fimg)
        print(f"s{k}: {len(s.fr)} frames, pixels so far {sum(len(x) for x in cols['f'])}", flush=True)
    sdf = (distance_transform_edt(~occ) - distance_transform_edt(occ)) * vs  # mm, + outside
    data = dict(ks=ks, ctr=ctr, lo=lo - 6, hi=hi + 6, D=torch.from_numpy(D.astype(np.float32)), C=np.array(par["pos"]),
                M=np.array(fr_M), st=np.array(fr_st), names=fr_name, org=org, vs=vs,
                hull_sdf=torch.from_numpy(sdf.astype(np.float32)), guard=torch.from_numpy(dil),
                **{k: torch.from_numpy(np.concatenate(v)) for k, v in cols.items()})
    torch.save(data, out); print("pixels", len(data["f"]), "frames", len(fr_M)); return data

# ---------------------------------------------------------------- model
class HashGrid(nn.Module):
    def __init__(s, L=16, Fd=2, T=2 ** 19, base=16, finest=512):
        super().__init__(); b = math.exp(math.log(finest / base) / (L - 1)); s.res = [int(base * b ** l) for l in range(L)]; s.T = T
        s.emb = nn.Parameter(torch.empty(L, T, Fd).uniform_(-1e-4, 1e-4))
        s.register_buffer("off", torch.tensor([[i >> 2 & 1, i >> 1 & 1, i & 1] for i in range(8)]))
        s.out_dim = L * Fd
    def forward(s, x):  # x in [0, 1]^3, (N, 3)
        out = []
        for l, r in enumerate(s.res):
            p = x * r; p0 = torch.floor(p); w = p - p0; c = p0.long()[:, None, :] + s.off  # (N, 8, 3)
            if (r + 2) ** 3 <= s.T: idx = (c[..., 0] * (r + 2) + c[..., 1]) * (r + 2) + c[..., 2]
            else: idx = (c[..., 0] ^ (c[..., 1] * 2654435761) ^ (c[..., 2] * 805459861)) % s.T
            wf = torch.where(s.off.bool(), w[:, None, :], 1 - w[:, None, :]); wc = wf[..., 0] * wf[..., 1] * wf[..., 2]  # (N, 8); .prod backward is a slow scan
            out.append((F.embedding(idx.clamp(0, s.T - 1), s.emb[l]) * wc[..., None]).sum(1))
        return torch.cat(out, -1)

class SDFNet(nn.Module):
    def __init__(s, lo, hi):
        super().__init__(); s.register_buffer("lo", lo); s.register_buffer("hi", hi); s.enc = HashGrid()
        s.mlp = nn.Sequential(nn.Linear(3 + s.enc.out_dim, 64), nn.Softplus(beta=100), nn.Linear(64, 64), nn.Softplus(beta=100), nn.Linear(64, 1 + 15))
    def forward(s, x):
        h = s.mlp(torch.cat([x, s.enc(((x - s.lo) / (s.hi - s.lo)).clamp(0, 1))], -1)); return h[:, :1], h[:, 1:]
    eps = 0.01  # finite-difference step (normalised units), annealed during training
    def sdf_grad(s, x):  # tetrahedral finite differences (a double backward through the hash grid is ~15x slower)
        k = torch.tensor([[1, -1, -1], [-1, -1, 1], [-1, 1, -1], [1, 1, 1.0]], device=x.device)
        d, f = s((x[:, None] + s.eps * k).reshape(-1, 3)); d = d.reshape(-1, 4); f = f.reshape(len(x), 4, -1)
        g = (d[..., None] * k).sum(1) / (4 * s.eps); return d.mean(1, keepdim=True), f.mean(1), g

class ColorNet(nn.Module):
    def __init__(s, nst, emb=8):
        super().__init__(); s.emb = nn.Embedding(nst, emb); nn.init.zeros_(s.emb.weight)
        s.mlp = nn.Sequential(nn.Linear(3 + 3 + 3 + 15 + emb, 64), nn.ReLU(), nn.Linear(64, 64), nn.ReLU(), nn.Linear(64, 3))
    def forward(s, x, n, v, f, si): return torch.sigmoid(s.mlp(torch.cat([x, n, v, f, s.emb(si)], -1)))

def skew_exp(w):  # (S, 3) -> (S, 3, 3)
    th = w.norm(dim=-1, keepdim=True).clamp_min(1e-8)[..., None]; K = torch.zeros(len(w), 3, 3, device=w.device)
    k = w / th[..., 0]; K[:, 0, 1], K[:, 0, 2], K[:, 1, 0], K[:, 1, 2], K[:, 2, 0], K[:, 2, 1] = -k[:, 2], k[:, 1], k[:, 2], -k[:, 0], -k[:, 1], k[:, 0]
    return torch.eye(3, device=w.device) + torch.sin(th) * K + (1 - torch.cos(th)) * K @ K

# ---------------------------------------------------------------- rendering
def ray_box(o, d, lo, hi):
    inv = 1.0 / torch.where(d.abs() < 1e-9, torch.full_like(d, 1e-9), d)
    t0, t1 = (lo - o) * inv, (hi - o) * inv
    return torch.minimum(t0, t1).max(-1).values.clamp_min(0), torch.maximum(t0, t1).min(-1).values

def neus_alpha(sdf, g, d, dist, inv_s, cos_anneal):
    tc = (d * g).sum(-1, keepdim=True)
    ic = -(F.relu(-tc * 0.5 + 0.5) * (1 - cos_anneal) + F.relu(-tc) * cos_anneal)
    nx, pv = sdf + ic * dist * 0.5, sdf - ic * dist * 0.5
    pc, nc = torch.sigmoid(pv * inv_s), torch.sigmoid(nx * inv_s)
    return ((pc - nc + 1e-5) / (pc + 1e-5)).clamp(0, 1)

def weights_from_alpha(al):  # (B, N)
    lt = torch.log((1 - al).clamp_min(1e-7)); T = torch.exp(torch.cumsum(lt, -1) - lt)  # exclusive; cumprod backward is ~30x slower
    return al * T

@torch.no_grad()
def upsample(net, o, d, z, n_imp, inv_s):
    B, N = z.shape; p = o[:, None] + d[:, None] * z[..., None]; sdf = net(p.reshape(-1, 3))[0].reshape(B, N)
    for i, s_ in enumerate((64, 128, 256, 512)):
        ps, ns = sdf[:, :-1], sdf[:, 1:]; pz, nz = z[:, :-1], z[:, 1:]; mid = (ps + ns) / 2
        cosv = ((ns - ps) / (nz - pz + 1e-5)); pcos = torch.cat([torch.zeros_like(cosv[:, :1]), cosv[:, :-1]], -1)
        cosv = torch.minimum(cosv, pcos).clamp(-1e3, 0); dist = nz - pz
        pe, ne = mid - cosv * dist * 0.5, mid + cosv * dist * 0.5
        pc, nc = torch.sigmoid(pe * s_ * inv_s), torch.sigmoid(ne * s_ * inv_s)
        w = weights_from_alpha(((pc - nc + 1e-5) / (pc + 1e-5)).clamp(0, 1)) + 1e-5
        cdf = torch.cat([torch.zeros_like(w[:, :1]), torch.cumsum(w / w.sum(-1, keepdim=True), -1)], -1)
        u = (torch.arange(n_imp // 4, device=dev) + 0.5) / (n_imp // 4); u = u.expand(B, -1).contiguous()
        ix = torch.searchsorted(cdf, u, right=True).clamp(1, N - 1 + i * 0)
        ix = ix.clamp(1, cdf.shape[1] - 1); c0, c1 = cdf.gather(1, ix - 1), cdf.gather(1, ix); z0, z1 = z.gather(1, ix - 1), z.gather(1, ix)
        zn = z0 + (u - c0) / (c1 - c0 + 1e-8) * (z1 - z0)
        pn = o[:, None] + d[:, None] * zn[..., None]; sn = net(pn.reshape(-1, 3))[0].reshape(B, -1)
        z, order = torch.sort(torch.cat([z, zn], -1), -1); sdf = torch.cat([sdf, sn], -1).gather(1, order); N = z.shape[1]
    return z

class Recon:
    def __init__(s, data, nst):
        s.d = data; lo = (torch.tensor(data["lo"], dtype=torch.float32) - torch.tensor(data["ctr"], dtype=torch.float32)) / SC
        hi = (torch.tensor(data["hi"], dtype=torch.float32) - torch.tensor(data["ctr"], dtype=torch.float32)) / SC; lo[2] = 0.0
        s.lo, s.hi = lo.to(dev), hi.to(dev)
        s.net = SDFNet(s.lo, s.hi).to(dev); s.col = ColorNet(nst).to(dev); s.var = nn.Parameter(torch.tensor(0.3, device=dev))
        s.pw = nn.Parameter(torch.zeros(nst, 3, device=dev)); s.pt = nn.Parameter(torch.zeros(nst, 3, device=dev))
        ctr = torch.tensor(data["ctr"], dtype=torch.float32, device=dev)
        M = torch.tensor(data["M"], dtype=torch.float32, device=dev)
        s.Mr = M[:, :, :3]; s.Mt = (M[:, :, 3] - ctr) / SC; s.C = torch.tensor(data["C"], dtype=torch.float32, device=dev)
        s.fst = torch.tensor(data["st"], device=dev).long(); s.D = data["D"].to(dev)
    def rays(s, f, u, v):
        dw = s.D[v.long() * cam.W + u.long()]; Mr = s.Mr[f]; si = s.fst[f]
        o = (Mr @ s.C) / SC + s.Mt[f]; d = (Mr @ dw[..., None])[..., 0]
        Rd = skew_exp(s.pw)[si]; o = (Rd @ o[..., None])[..., 0] + s.pt[si]; d = (Rd @ d[..., None])[..., 0]
        return o, F.normalize(d, dim=-1), si
    def render(s, o, d, si, cos_anneal=1.0, n_c=64, n_i=64, train=True):
        near, far = ray_box(o, d, s.lo, s.hi); hitb = far > near + 1e-4; far = torch.where(hitb, far, near + 1e-3)
        t = (torch.arange(n_c, device=dev) + (torch.rand(len(o), n_c, device=dev) if train else 0.5)) / n_c
        z = near[:, None] + (far - near)[:, None] * t
        inv_s = torch.exp(s.var * 10).clamp(1e-6, 1e6)
        z = upsample(s.net, o, d, z, n_i, 1.0)
        dist = torch.cat([z[:, 1:] - z[:, :-1], (far - z[:, -1]).clamp_min(1e-4)[:, None]], -1)
        zm = z + dist * 0.5; B, N = zm.shape; p = (o[:, None] + d[:, None] * zm[..., None]).reshape(-1, 3)
        sdf, feat, g = s.net.sdf_grad(p)
        dd = d[:, None].expand(B, N, 3).reshape(-1, 3)
        al = neus_alpha(sdf, g, dd, dist.reshape(-1, 1), inv_s, cos_anneal).reshape(B, N)
        inside = ((p >= s.lo) & (p <= s.hi)).all(-1).reshape(B, N); al = al * inside
        w = weights_from_alpha(al)
        rgb = s.col(p, F.normalize(g, dim=-1), dd, feat, si[:, None].expand(B, N).reshape(-1)).reshape(B, N, 3)
        return (w[..., None] * rgb).sum(1), w.sum(1), g.reshape(B, N, 3), inside, (w * zm).sum(1) / w.sum(1).clamp_min(1e-6)

def hull_sdf_at(R, p):  # normalised points -> hull SDF (normalised), trilinear via grid_sample
    X = p * SC + R.ctr_t; g = R.hs; shape = torch.tensor(g.shape, device=dev, dtype=torch.float32)
    q = (X - R.org_t) / R.vs - 0.5; q = q / (shape - 1) * 2 - 1
    v = F.grid_sample(g[None, None], q[None, None, None, :, [2, 1, 0]], align_corners=True, padding_mode="border")
    return v.reshape(-1, 1) / SC

def main():
    a = sys.argv; root = a[1]; od = os.path.join(root, "neus"); os.makedirs(od, exist_ok=True); dp = os.path.join(od, "data.pt")
    data = torch.load(dp, weights_only=False) if os.path.exists(dp) and "--reprep" not in a else prepare(root, dp)
    if "--prep-only" in a: return
    iters = arg(a, "--iters", 20000); nray = arg(a, "--rays", 1536); nst = len(data["ks"])
    R = Recon(data, nst); R.ctr_t = torch.tensor(data["ctr"], dtype=torch.float32, device=dev); R.org_t = torch.tensor(data["org"], dtype=torch.float32, device=dev)
    R.vs = float(data["vs"]); R.hs = data["hull_sdf"].to(dev); guard = data["guard"].to(dev)
    pf, pu, pv = data["f"].to(dev).long(), data["u"].to(dev), data["v"].to(dev)
    prgb, pbg, plab = data["rgb"].to(dev), data["bg"].to(dev), data["lab"].to(dev)
    Np = len(pf); log = open(os.path.join(od, "log.txt"), "a")
    with torch.no_grad():  # object label only where the carved hull is also hit (silhouettes spill onto the plate at the base)
        for i in range(0, Np, 1 << 20):
            sl = slice(i, i + (1 << 20)); o, d, _ = R.rays(pf[sl], pu[sl], pv[sl]); near, far = ray_box(o, d, R.lo, R.hi); t = near.clone()
            hit = torch.zeros_like(t, dtype=torch.bool)
            for _ in range(150):
                sd = hull_sdf_at(R, o + d * t[:, None])[:, 0]; hit |= (sd < 0.002) & (t < far); t = t + sd.clamp_min(0.004) * 0.9
            lb = plab[sl]; lb[(lb == 1) & ~hit] = 255
        print("object labels", (plab == 1).float().mean().item(), "background", (plab == 0).float().mean().item(), flush=True)
    # 1) init the SDF to the carved hull
    opt0 = torch.optim.Adam(R.net.parameters(), lr=1e-2)
    R.net.eps = 1.0 / SC
    for it in range(1500):
        p = R.lo + (R.hi - R.lo) * torch.rand(16384, 3, device=dev); tgt = hull_sdf_at(R, p).clamp(-0.1, 0.1)
        sd, _, g = R.net.sdf_grad(p); loss = (sd.clamp(-0.1, 0.1) - tgt).abs().mean() + 0.01 * ((g.norm(dim=-1) - 1) ** 2).mean()
        opt0.zero_grad(); loss.backward(); opt0.step()
        if it % 500 == 0: print(f"init {it} {loss.item():.5f}", flush=True)
    # 2) NeuS
    opt = torch.optim.Adam([{"params": R.net.enc.parameters(), "lr": 1e-2}, {"params": R.net.mlp.parameters(), "lr": 2e-3},
                            {"params": R.col.parameters(), "lr": 2e-3}, {"params": [R.var], "lr": 2e-3},
                            {"params": [R.pw, R.pt], "lr": 3e-4}], eps=1e-15)
    gshape = torch.tensor(guard.shape, device=dev)
    t0 = time.time()
    for it in range(iters + 1):
        fr = min(1.0, it / 500) * (0.5 * (1 + math.cos(math.pi * it / iters)) * 0.95 + 0.05)
        for gi, base in zip(opt.param_groups, (1e-2, 2e-3, 2e-3, 2e-3, 3e-4)): gi["lr"] = base * fr
        if it < 1000: R.pw.data.zero_(); R.pt.data.zero_()
        R.net.eps = (1.0 - 0.8 * min(1.0, it / (0.5 * iters))) * 1.0 / SC  # 1 mm -> 0.2 mm  # poses free only once the surface has formed
        R.pt.data[0] = 0; R.pw.data[0] = 0; j = torch.randint(0, Np, (nray,), device=dev)
        o, d, si = R.rays(pf[j], pu[j], pv[j])
        c, acc, g, inside, _ = R.render(o, d, si, cos_anneal=min(1.0, it / 5000))
        rgb = c + (1 - acc[:, None]) * pbg[j].float() / 255
        l_rgb = F.smooth_l1_loss(rgb, prgb[j].float() / 255, beta=0.05)
        lab = plab[j]; m = lab != 255
        l_mask = F.binary_cross_entropy(acc[m].clamp(1e-3, 1 - 1e-3), lab[m].float()) if m.any() else torch.zeros((), device=dev)
        gn = g.norm(dim=-1); l_eik = (((gn - 1) ** 2) * inside).sum() / inside.sum().clamp_min(1)
        # free space: outside the 3 mm-dilated hull the SDF must be positive
        p = R.lo + (R.hi - R.lo) * torch.rand(8192, 3, device=dev); X = p * SC + R.ctr_t
        gi_ = ((X - R.org_t) / R.vs).long(); okg = ((gi_ >= 0) & (gi_ < gshape)).all(-1); gi_ = torch.minimum(gi_.clamp_min(0), gshape - 1)
        outside = ~guard[gi_[:, 0], gi_[:, 1], gi_[:, 2]] | ~okg
        l_free = F.relu(0.02 - R.net(p[outside])[0]).mean() if outside.any() else torch.zeros((), device=dev)
        l_pose = (R.pw ** 2).sum() + (R.pt ** 2).sum()
        loss = l_rgb + 0.05 * l_mask + 0.1 * l_eik + 1.0 * l_free + 1e-3 * l_pose
        opt.zero_grad(); loss.backward(); opt.step()
        if it % 200 == 0:
            psnr = -10 * torch.log10(((rgb - prgb[j].float() / 255) ** 2).mean()).item()
            msg = (f"it {it} {time.time() - t0:.0f}s psnr {psnr:.2f} mask {l_mask.item():.3f} eik {l_eik.item():.4f} free {l_free.item():.4f} "
                   f"s {torch.exp(R.var * 10).item():.0f} pose deg {np.degrees(R.pw.norm(dim=-1).max().item()):.2f} mm {SC * R.pt.norm(dim=-1).max().item():.2f}")
            print(msg, flush=True); log.write(msg + "\n"); log.flush()
        if it % 5000 == 0 and it > 0: torch.save(dict(net=R.net.state_dict(), col=R.col.state_dict(), var=R.var, pw=R.pw, pt=R.pt), os.path.join(od, "model.pt"))
    torch.save(dict(net=R.net.state_dict(), col=R.col.state_dict(), var=R.var, pw=R.pw, pt=R.pt), os.path.join(od, "model.pt"))
    json.dump(dict(stations=data["ks"], rot_deg=np.degrees(R.pw.norm(dim=-1).detach().cpu().numpy()).round(2).tolist(),
                   shift_mm=(SC * R.pt.detach().cpu().numpy()).round(2).tolist()), open(os.path.join(od, "poses.json"), "w"), indent=1)
    extract(R, data, od, arg(a, "--res", 0.3))

@torch.no_grad()
def extract(R, data, od, res):
    from skimage.measure import marching_cubes
    import trimesh
    lo, hi = R.lo.cpu().numpy() * SC + data["ctr"], R.hi.cpu().numpy() * SC + data["ctr"]
    axes = [np.arange(lo[i], hi[i], res) for i in range(3)]; shape = [len(x) for x in axes]
    G = np.stack(np.meshgrid(*axes, indexing="ij"), -1).reshape(-1, 3)
    S = np.concatenate([R.net(torch.from_numpy(((G[i:i + 262144] - data["ctr"]) / SC).astype(np.float32)).to(dev))[0].cpu().numpy()[:, 0]
                        for i in range(0, len(G), 262144)]).reshape(shape)
    S[:, :, 0] = np.maximum(S[:, :, 0], 1e-3)  # close the bottom at the plate
    V, Fc, _, _ = marching_cubes(S, 0.0); V = V * res + lo
    mesh = trimesh.Trimesh(V, Fc, process=True); comps = mesh.split(only_watertight=False); mesh = max(comps, key=lambda m: len(m.faces))
    # colour: colour net looking along -normal, mean station appearance
    Vn = torch.from_numpy(((mesh.vertices - data["ctr"]) / SC).astype(np.float32)).to(dev); cols = []
    for i in range(0, len(Vn), 65536):
        with torch.enable_grad(): sd, f, g = R.net.sdf_grad(Vn[i:i + 65536].clone())
        n = F.normalize(g, dim=-1).detach(); e = R.col.emb.weight.mean(0, keepdim=True).expand(len(n), -1)
        x = torch.cat([Vn[i:i + 65536], n, -n, f.detach(), e], -1); cols.append(torch.sigmoid(R.col.mlp(x)).cpu().numpy())
    c = (np.concatenate(cols) * 255).clip(0, 255).astype(np.uint8)
    mesh.visual.vertex_colors = np.c_[c, np.full(len(c), 255, np.uint8)]
    mesh.export(os.path.join(od, "mesh.ply")); print("mesh", len(mesh.vertices), "verts", len(mesh.faces), "faces, extent", np.ptp(mesh.vertices, 0).round(1))

if __name__ == "__main__":
    if len(sys.argv) > 2 and sys.argv[2] == "--extract":
        root = sys.argv[1]; od = os.path.join(root, "neus"); data = torch.load(os.path.join(od, "data.pt"), weights_only=False)
        R = Recon(data, len(data["ks"])); ck = torch.load(os.path.join(od, "model.pt"), weights_only=False)
        R.net.load_state_dict(ck["net"]); R.col.load_state_dict(ck["col"]); extract(R, data, od, arg(sys.argv, "--res", 0.3))
    else: main()

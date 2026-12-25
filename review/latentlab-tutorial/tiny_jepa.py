"""tiny_jepa.py —— 用一个玩具世界看懂 JEPA（配合 LatentLab 教程，CPU 就能跑）

世界：32x32 的图，有一个亮点。动作 (dx, dy) 会推动亮点。
可选背景：每一局随机一张花纹，整局不变，和动作无关（"干扰物"）。

五组对照：
  A  只有预测损失
  B  预测损失 + 防坍缩正则
  C  B 的损失，画面加上干扰背景
  D  C + 逆动力学损失 (从前后两帧猜动作)
  E  B + 逆动力学损失 (没有干扰背景，用来判断 D 的提升来自哪里)

运行：python tiny_jepa.py            （3 个种子，全部五组）
      python tiny_jepa.py --steps 300 --seeds 1   （快速看一眼）
"""
import argparse, json, time
import torch, torch.nn as nn, torch.nn.functional as F

SIZE, DIM, STEP = 32, 32, 0.12   # 图像边长、潜向量维度、一个动作最多走多远


# ---------- 1. 世界 ----------
def make_background(n):
    """每局一张 4x4 的随机色块，放大到整张图。"""
    return F.interpolate(torch.rand(n, 1, 4, 4), size=SIZE, mode="nearest")

def render(pos, bg=None):
    """把位置 (x, y)∈[0,1] 画成图片。模型只能看到图片，看不到 pos。"""
    g = torch.linspace(0, 1, SIZE)
    yy, xx = torch.meshgrid(g, g, indexing="ij")
    d2 = (xx - pos[:, 0, None, None]) ** 2 + (yy - pos[:, 1, None, None]) ** 2
    dot = torch.exp(-d2 / (2 * 0.06 ** 2)).unsqueeze(1)
    return dot if bg is None else torch.maximum(dot, 0.6 * bg)

def move(pos, act):
    """真实的物理规则。模型不知道它，要自己学。"""
    return (pos + STEP * act).clamp(0.1, 0.9)

def sample_batch(n, distract):
    pos = 0.1 + 0.8 * torch.rand(n, 2)
    act = 2 * torch.rand(n, 2) - 1
    bg = make_background(n) if distract else None
    nxt = move(pos, act)
    return render(pos, bg), act, render(nxt, bg), pos


# ---------- 2. 模型：编码器 + 预测器 ----------
class TinyJEPA(nn.Module):
    def __init__(self):
        super().__init__()
        self.encoder = nn.Sequential(                       # 图片 -> 潜向量
            nn.Conv2d(1, 16, 3, 2, 1), nn.GELU(),
            nn.Conv2d(16, 32, 3, 2, 1), nn.GELU(),
            nn.Conv2d(32, 32, 3, 2, 1), nn.GELU(),
            nn.Flatten(), nn.Linear(32 * 4 * 4, 128), nn.GELU(), nn.Linear(128, DIM))
        self.predictor = nn.Sequential(                     # (潜向量, 动作) -> 变化量
            nn.Linear(DIM + 2, 128), nn.GELU(), nn.Linear(128, 128), nn.GELU(), nn.Linear(128, DIM))
        self.idm = nn.Sequential(                           # (前, 后) -> 猜动作
            nn.Linear(DIM * 2, 128), nn.GELU(), nn.Linear(128, 2))

    def encode(self, img):
        return self.encoder(img)

    def predict(self, z, act):
        return z + self.predictor(torch.cat([z, act], -1))


# ---------- 3. 损失 ----------
def anti_collapse(z):
    """VICReg 式：每一维都要有起伏(std≈1)，各维之间不要重复(协方差≈0)。"""
    zc = z - z.mean(0)
    std = (zc.var(0) + 1e-4).sqrt()
    cov = zc.T @ zc / (len(z) - 1)
    off = cov - torch.diag(torch.diag(cov))
    return F.relu(1 - std).mean() + 0.04 * off.pow(2).sum() / z.shape[1]

def train(reg, distract, idm, steps, seed):
    torch.manual_seed(seed)
    m = TinyJEPA()
    opt = torch.optim.AdamW(m.parameters(), lr=1e-3, weight_decay=1e-4)
    for _ in range(steps):
        x0, a, x1, _ = sample_batch(256, distract)
        z0, z1 = m.encode(x0), m.encode(x1)
        loss = F.mse_loss(m.predict(z0, a), z1)                       # 核心：在潜空间里预测未来
        if reg: loss = loss + anti_collapse(z0) + anti_collapse(z1)
        if idm: loss = loss + 5.0 * F.mse_loss(m.idm(torch.cat([z0, z1], -1)), a)
        opt.zero_grad(); loss.backward(); opt.step()
    return m.eval()


# ---------- 4. 体检 ----------
@torch.no_grad()
def checkup(m, distract):
    x0, a, x1, pos = sample_batch(4000, distract)
    z0, z1 = m.encode(x0), m.encode(x1)
    pred_loss = F.mse_loss(m.predict(z0, a), z1).item()
    std = z0.std(0).mean().item()
    # 线性探针：只用一层线性回归，能不能从潜向量读出亮点位置？(R²=1 完美，0 等于瞎猜)
    zn = (z0 - z0[:2000].mean(0)) / (z0[:2000].std(0) + 1e-8)
    X = torch.cat([zn, torch.ones(len(zn), 1)], 1).double(); Y = pos.double()
    I = torch.eye(X.shape[1]).double()
    W = torch.linalg.solve(X[:2000].T @ X[:2000] + 1e-1 * I, X[:2000].T @ Y[:2000])
    res = ((X[2000:] @ W - Y[2000:]) ** 2).sum(); tot = ((Y[2000:] - Y[2000:].mean(0)) ** 2).sum()
    # 方差归谁：只动亮点 vs 只换背景，潜向量各抖动多少
    ctrl = None
    if distract:
        p, b = 0.1 + 0.8 * torch.rand(2000, 2), make_background(1)
        v_dot = m.encode(render(p, b.expand(2000, -1, -1, -1))).var(0).sum()
        v_bg = m.encode(render(p[:1].expand(2000, -1), make_background(2000))).var(0).sum()
        ctrl = (100 * v_dot / (v_dot + v_bg)).item()
    # 潜空间里的"远近"和真实远近一致吗？(同一背景下随机取两个位置，算相关系数，1 最好)
    p, q = 0.1 + 0.8 * torch.rand(4000, 2), 0.1 + 0.8 * torch.rand(4000, 2)
    bg = make_background(4000) if distract else None
    dz = (m.encode(render(p, bg)) - m.encode(render(q, bg))).norm(dim=-1)
    dcorr = torch.corrcoef(torch.stack([dz.double(), (p - q).norm(dim=-1).double()]))[0, 1].item()
    return dict(pred_loss=pred_loss, std=std, r2=(1 - res / tot).item(), ctrl_var=ctrl, dist_corr=dcorr)


# ---------- 5. 用想象来规划 (CEM) ----------
@torch.no_grad()
def plan(m, img, goal_img, horizon=5, samples=200, elites=20, iters=4):
    """在脑子里试 200 条动作序列，留下最好的 20 条，围绕它们再试，重复 4 轮。"""
    z0, zg = m.encode(img), m.encode(goal_img)
    mean, std = torch.zeros(horizon, 2), torch.ones(horizon, 2) * 0.7
    for _ in range(iters):
        acts = (mean + std * torch.randn(samples, horizon, 2)).clamp(-1, 1)
        z, cost = z0.expand(samples, -1), 0
        for t in range(horizon):
            z = m.predict(z, acts[:, t])                    # 全程没有画任何一张图
            cost = cost + (z - zg).pow(2).sum(-1)
        best = acts[cost.topk(elites, largest=False).indices]
        mean, std = best.mean(0), best.std(0) + 0.05
    return mean[:1]                                         # 只执行第一步，下一步重新想

@torch.no_grad()
def play(m, distract, episodes, max_steps=12, seed=999, new_goal_bg=False):
    torch.manual_seed(seed); wins, rand_wins = 0, 0
    for _ in range(episodes):
        bg = make_background(1) if distract else None
        goal_bg = make_background(1) if new_goal_bg else bg   # 目标图换一张背景：更难
        while True:
            pos, goal = 0.1 + 0.8 * torch.rand(1, 2), 0.1 + 0.8 * torch.rand(1, 2)
            if (pos - goal).norm() > 0.3: break
        rp, rw, w = pos.clone(), False, False
        for _ in range(max_steps):
            pos = move(pos, plan(m, render(pos, bg), render(goal, goal_bg)))
            rp = move(rp, 2 * torch.rand(1, 2) - 1)
            w |= bool((pos - goal).norm() < 0.06); rw |= bool((rp - goal).norm() < 0.06)
        wins += w; rand_wins += rw
    return 100 * wins / episodes, 100 * rand_wins / episodes


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--steps", type=int, default=2000)
    ap.add_argument("--seeds", type=int, default=3)
    ap.add_argument("--episodes", type=int, default=50)
    ap.add_argument("--only", default="", help="只跑某几组，例如 AB")
    ap.add_argument("--out", default="")
    args = ap.parse_args()
    groups = {"A 只有预测损失": (0, 0, 0), "B +防坍缩": (1, 0, 0),
              "C +防坍缩, 有干扰背景": (1, 1, 0), "D C+逆动力学": (1, 1, 1),
              "E B+逆动力学": (1, 0, 1)}
    rows = []
    for name, (reg, dis, idm) in groups.items():
        if args.only and name[0] not in args.only: continue
        for s in range(args.seeds):
            t = time.time(); m = train(reg, dis, idm, args.steps, s)
            r = checkup(m, dis); r["success"], r["random"] = play(m, dis, args.episodes)
            r["success_newbg"] = play(m, dis, args.episodes, new_goal_bg=True)[0] if dis else None
            rows.append(dict(group=name, seed=s, **r))
            cv = "  -  " if r["ctrl_var"] is None else f"{r['ctrl_var']:4.0f}%"
            print(f"{name:<14} seed={s} 预测损失={r['pred_loss']:.1e} std={r['std']:.1e} 位置R²={r['r2']:.3f} "
                  f"距离相关={r['dist_corr']:.2f} 可控方差={cv} 到达率={r['success']:.0f}% "
                  f"(换背景 {'-' if r['success_newbg'] is None else round(r['success_newbg'])}, 乱走 {r['random']:.0f}%) {time.time()-t:.0f}s", flush=True)
    if args.out: json.dump(rows, open(args.out, "w"), ensure_ascii=False, indent=1)

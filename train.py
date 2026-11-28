#!/usr/bin/env python3
"""Layout optimisation with a simple policy-gradient (REINFORCE) agent.

The agent chooses where every rack, fan and cooling unit sits and which way each fan blows.
Everything else (sizes, heat rates, strengths, cooling modes/targets, room settings) stays
exactly as in config.cfg.

Policy - each episode is one step: the agent proposes a whole layout, the simulator scores it.
  * position of each component: a Gaussian in logit space, squashed by a sigmoid so the
    component always fits inside the room: x = sigmoid(z) * (room_width - w)
  * direction of each fan: a softmax over up/down/left/right. Turning a fan between the
    vertical and horizontal axes rotates its rectangle (width and height swap).

Reward (higher is better):
    -(average_rack_temp + hot_weight * max_rack_temp) - overlap_weight * overlap
where `overlap` adds up how much components cover each other (1.0 = one fully inside another),
so the agent cannot, for example, place a cooling unit on top of a rack.

Training uses REINFORCE with batch-normalised advantages and Adam. No third-party packages.

Usage:
    py train.py                      # train, write the best layout to config_best.cfg
    py train.py --apply              # also copy it into config.cfg (old file kept as config.cfg.bak)
    py train.py --iterations 150 --hot-weight 2   # longer run, care more about the hottest rack
"""
import argparse
import json
import math
import os
import random
import shutil
import subprocess
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from sim_build import EXE, ensure_binary
from ui import DIRECTIONS, KINDS, parse_config, serialize_config

HERE = Path(__file__).resolve().parent
CFG = HERE / "config.cfg"
BEST_CFG = HERE / "config_best.cfg"
VERTICAL = ("up", "down")


# --------------------------------------------------------------------------- small maths helpers
def sigmoid(z):
    return 1.0 / (1.0 + math.exp(-z)) if z >= 0 else math.exp(z) / (1.0 + math.exp(z))


def logit(u):
    u = min(0.99, max(0.01, u))
    return math.log(u / (1.0 - u))


def softmax(xs):
    m = max(xs)
    e = [math.exp(x - m) for x in xs]
    s = sum(e)
    return [v / s for v in e]


class Adam:
    """Adam optimiser for gradient *ascent* on a flat list of parameters."""

    def __init__(self, n, lr, b1=0.9, b2=0.999, eps=1e-8):
        self.lr, self.b1, self.b2, self.eps = lr, b1, b2, eps
        self.m, self.v, self.t = [0.0] * n, [0.0] * n, 0

    def step(self, theta, grad):
        self.t += 1
        for j, g in enumerate(grad):
            self.m[j] = self.b1 * self.m[j] + (1 - self.b1) * g
            self.v[j] = self.b2 * self.v[j] + (1 - self.b2) * g * g
            m_hat = self.m[j] / (1 - self.b1 ** self.t)
            v_hat = self.v[j] / (1 - self.b2 ** self.t)
            theta[j] += self.lr * m_hat / (math.sqrt(v_hat) + self.eps)


# --------------------------------------------------------------------------- policy
class LayoutPolicy:
    """Stochastic policy over layouts. Parameters live in one flat list `theta`:

        theta[0 : P]          means of the position Gaussians (logit space), 2 per component
        theta[P : 2P]         log standard deviations of those Gaussians
        theta[2P : 2P + 4F]   direction logits, 4 per fan
    """

    MIN_LOG_STD, MAX_LOG_STD = math.log(0.03), math.log(2.0)

    def __init__(self, room, items, init_std):
        self.W, self.H = room["width"], room["height"]
        self.base = items
        self.slots = [(k, i) for k in KINDS for i in range(len(items[k]))]
        # A fan's size across its airflow and along it, so it can be rotated.
        self.fan_dims = [(f["w"], f["h"]) if f["direction"] in VERTICAL else (f["h"], f["w"])
                         for f in items["fan"]]
        self.P = 2 * len(self.slots)
        means = []
        for k, i in self.slots:
            c = items[k][i]
            means.append(logit(c["x"] / (self.W - c["w"])) if self.W > c["w"] else 0.0)
            means.append(logit(c["y"] / (self.H - c["h"])) if self.H > c["h"] else 0.0)
        logits = []
        for f in items["fan"]:  # start out preferring each fan's current direction
            logits += [1.0 if d == f["direction"] else 0.0 for d in DIRECTIONS]
        self.theta = means + [math.log(init_std)] * self.P + logits

    def act(self, rng=None):
        """Sample a layout, or return the most likely one when rng is None.

        Returns (items, grad) where grad is d log pi(layout) / d theta.
        """
        P, theta = self.P, self.theta
        grad = [0.0] * len(theta)
        items = {k: [dict(c) for c in self.base[k]] for k in KINDS}

        # Fan directions first: they decide each fan's width/height, which bounds its position.
        for f, (across, depth) in enumerate(self.fan_dims):
            off = 2 * P + 4 * f
            p = softmax(theta[off:off + 4])
            a = rng.choices(range(4), weights=p)[0] if rng else max(range(4), key=p.__getitem__)
            for j in range(4):
                grad[off + j] = (1.0 if j == a else 0.0) - p[j]
            fan = items["fan"][f]
            fan["direction"] = DIRECTIONS[a]
            fan["w"], fan["h"] = (across, depth) if DIRECTIONS[a] in VERTICAL else (depth, across)

        for s, (k, i) in enumerate(self.slots):
            c = items[k][i]
            for axis, (key, size, room) in enumerate((("x", c["w"], self.W), ("y", c["h"], self.H))):
                j = 2 * s + axis
                std = math.exp(theta[P + j])
                eps = rng.gauss(0.0, 1.0) if rng else 0.0
                c[key] = round(sigmoid(theta[j] + std * eps) * max(room - size, 0.0), 3)
                grad[j] = eps / std               # d log N(z; mu, std) / d mu
                grad[P + j] = eps * eps - 1.0     # d log N(z; mu, std) / d log std
        return items, grad

    def clamp(self):
        for j in range(self.P, 2 * self.P):
            self.theta[j] = min(self.MAX_LOG_STD, max(self.MIN_LOG_STD, self.theta[j]))

    def mean_std(self):
        return sum(math.exp(v) for v in self.theta[self.P:2 * self.P]) / max(1, self.P)


# --------------------------------------------------------------------------- environment
def overlap(items):
    """Sum over component pairs of (shared area / area of the smaller one)."""
    rects = [c for k in KINDS for c in items[k]]
    total = 0.0
    for a in range(len(rects)):
        ra = rects[a]
        for b in range(a + 1, len(rects)):
            rb = rects[b]
            ix = min(ra["x"] + ra["w"], rb["x"] + rb["w"]) - max(ra["x"], rb["x"])
            iy = min(ra["y"] + ra["h"], rb["y"] + rb["h"]) - max(ra["y"], rb["y"])
            if ix > 0 and iy > 0:
                total += ix * iy / min(ra["w"] * ra["h"], rb["w"] * rb["h"])
    return total


def simulate(room, items, workdir, tag):
    """Run the C++ simulator on a layout and return its JSON metrics."""
    cfg, csv = workdir / f"{tag}.cfg", workdir / f"{tag}.csv"
    cfg.write_text(serialize_config(room, items), encoding="utf-8")
    p = subprocess.run([str(EXE), str(cfg), str(csv)], capture_output=True, text=True, cwd=HERE, timeout=600)
    if p.returncode != 0:
        raise RuntimeError("simulator failed: " + (p.stderr or p.stdout).strip())
    return json.loads(p.stdout.strip().splitlines()[-1])


def reward(metrics, items, args):
    ov = overlap(items)
    r = -(metrics["average_rack_temp"] + args.hot_weight * metrics["max_rack_temp"]) - args.overlap_weight * ov
    return r, ov


def describe(metrics, ov):
    return (f"avg rack {metrics['average_rack_temp']:.2f} °C, max rack {metrics['max_rack_temp']:.2f} °C, "
            f"overlap {ov:.2f}")


# --------------------------------------------------------------------------- training loop
def train(args):
    error = ensure_binary()
    if error:
        raise SystemExit(error)
    room, racks, fans, coolings = parse_config(CFG.read_text(encoding="utf-8"))
    items = {"rack": racks, "fan": fans, "cooling": coolings}
    if not racks:
        raise SystemExit("config.cfg has no racks, so there is nothing to cool.")

    rng = random.Random(args.seed)
    policy = LayoutPolicy(room, items, args.init_std)
    opt = Adam(len(policy.theta), args.lr)
    print(f"{len(policy.slots)} components ({len(racks)} racks, {len(fans)} fans, {len(coolings)} cooling), "
          f"{len(policy.theta)} policy parameters, {args.iterations} iterations x {args.batch} layouts\n")

    with tempfile.TemporaryDirectory(prefix="thermal_rl_") as tmp, ThreadPoolExecutor(args.workers) as pool:
        tmp = Path(tmp)
        start_m = simulate(room, items, tmp, "start")
        start_r, start_ov = reward(start_m, items, args)
        print(f"start layout   reward {start_r:8.3f}  ({describe(start_m, start_ov)})")
        best = (start_r, items, start_m, start_ov)

        for it in range(1, args.iterations + 1):
            samples = [policy.act(rng) for _ in range(args.batch)]
            greedy, _ = policy.act(None)
            layouts = [lay for lay, _ in samples] + [greedy]
            metrics = list(pool.map(lambda n: simulate(room, layouts[n], tmp, f"run{n}"), range(len(layouts))))

            scored = [reward(m, lay, args) for m, lay in zip(metrics, layouts)]
            for (r, ov), lay, m in zip(scored, layouts, metrics):
                if r > best[0]:
                    best = (r, lay, m, ov)

            # REINFORCE: grad J = mean_k A_k * grad log pi(layout_k), advantages normalised per batch.
            rs = [r for r, _ in scored[:-1]]
            mean = sum(rs) / len(rs)
            std = math.sqrt(sum((r - mean) ** 2 for r in rs) / len(rs))
            adv = [(r - mean) / (std + 1e-8) for r in rs]
            g = [sum(a * gl[j] for a, (_, gl) in zip(adv, samples)) / len(samples)
                 for j in range(len(policy.theta))]
            opt.step(policy.theta, g)
            policy.clamp()

            gr, gov = scored[-1]
            print(f"iter {it:4d}  batch mean {mean:8.3f}  greedy {gr:8.3f} ({describe(metrics[-1], gov)})  "
                  f"best {best[0]:8.3f}  std {policy.mean_std():.3f}")

    best_r, best_items, best_m, best_ov = best
    BEST_CFG.write_text(serialize_config(room, best_items), encoding="utf-8")
    print(f"\nstart: reward {start_r:.3f}  ({describe(start_m, start_ov)})")
    print(f"best:  reward {best_r:.3f}  ({describe(best_m, best_ov)})")
    print("fan directions: " + ", ".join(f"F{i + 1} {f['direction']}" for i, f in enumerate(best_items["fan"])))
    print(f"Best layout written to {BEST_CFG.name}")
    if args.apply:
        shutil.copyfile(CFG, CFG.with_name(CFG.name + ".bak"))
        shutil.copyfile(BEST_CFG, CFG)
        print(f"Copied into {CFG.name} (previous version saved as {CFG.name}.bak). Open the UI to view it.")
    else:
        print(f"To use it, run with --apply or copy {BEST_CFG.name} over {CFG.name}.")


def main():
    ap = argparse.ArgumentParser(description="Optimise rack/fan/cooling positions and fan directions with REINFORCE.")
    ap.add_argument("--iterations", type=int, default=80, help="policy updates (default 80)")
    ap.add_argument("--batch", type=int, default=32, help="layouts sampled per update (default 32)")
    ap.add_argument("--lr", type=float, default=0.05, help="Adam learning rate (default 0.05)")
    ap.add_argument("--init-std", type=float, default=0.3, help="initial position noise in logit space (default 0.3)")
    ap.add_argument("--hot-weight", type=float, default=1.0, help="weight of max_rack_temp vs average (default 1.0)")
    ap.add_argument("--overlap-weight", type=float, default=20.0, help="penalty per unit of overlap (default 20)")
    ap.add_argument("--workers", type=int, default=min(8, os.cpu_count() or 1), help="parallel simulator runs")
    ap.add_argument("--seed", type=int, default=0)
    ap.add_argument("--apply", action="store_true", help="copy the best layout into config.cfg (keeps a .bak)")
    args = ap.parse_args()
    if args.iterations < 1 or args.batch < 2 or args.workers < 1 or args.init_std <= 0:
        ap.error("need --iterations >= 1, --batch >= 2, --workers >= 1 and --init-std > 0")
    train(args)


if __name__ == "__main__":
    main()

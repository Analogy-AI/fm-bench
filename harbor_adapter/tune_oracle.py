"""Evaluate and tune the Harbor adapter's oracle on the official Solo config
(20 years, the param_overrides of the official LLM runs). Scripted,
deterministic, no API.

  --oracle v4|v3     v4 (default) reads no hidden state and is the adapter's
                     reference policy; v3 is the privileged script it derives
                     from
  --seeds 1,1024     worlds to run (default: 1, the Harbor task's world)
  --eval             the oracle's default settings, per channel
  --set JSON         overrides for --eval
  --check            two runs per seed must be identical
  --search N         N random settings, then --rounds rounds of --per-round
                     mutations of the best --top settings so far; scored and
                     kept per seed
  --base FILE        start the search from the per-seed settings in FILE

oracle_v4's defaults are the best setting found by a search of this form in
seed 1: 3,034 games (1000 random settings, then 6 rounds of 400 mutations).

Usage (repo root):  python harbor_adapter/tune_oracle.py --eval
"""

from __future__ import annotations

import argparse
import importlib
import json
import pathlib
import random
import sys
import time
from multiprocessing import Pool

REPO = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

OUT = REPO / "harbor_adapter" / "data"
ORACLES = {"v3": "harbor_adapter.oracle_v3", "v4": "harbor_adapter.oracle_v4"}
V2 = {1: 100.0205, 1024: 90.6842, 2026: 95.9203}  # the paper's oracle_v2


def official_overrides() -> dict:
    """The param_overrides of the official Solo runs, as stamped in their
    manifests: equal-endowment draft, sealed bids, 5/5/5 opponents, revival."""
    return {"draft": {"enabled": True}, "market_ai": {"sealed_bids": True},
            "opponents": {"tier_mix": "555"}, "revival": {"enabled": True}}


def run_one(job: tuple) -> dict:
    oracle, cfg, seed = job
    from engine.game import Game
    from engine.sim.board import player_club_position

    policy = importlib.import_module(ORACLES[oracle])
    policy.configure(cfg)
    t0 = time.time()
    game = Game(seed=seed, years=20, player_club="mid",
                param_overrides=official_overrides())
    w = game.world
    rejected = 0
    orig = game.call_tool

    def wrapped(name, args=None):
        nonlocal rejected
        env = orig(name, args)
        if not env.get("ok") and name != "advance":
            rejected += 1
        return env

    game.call_tool = wrapped
    positions = []
    packet = game.start()
    while not packet.get("game_over"):
        policy.policy(game, packet)
        packet = game.advance()
        snaps = w.fin_snapshots.get(w.player_club_id) or []
        if len(snaps) > len(positions):
            positions.append(player_club_position(w))
    r = game.final_result()
    ch = r["channels"]
    return {"seed": seed, "s_final": r["s_final"], "settle": r["settle_reason"],
            "deaths": r["death_count"], "H": ch["honors_points"],
            "h": ch["honors_term"], "va": ch["net_worth_va_m"],
            "w": ch["net_worth_term"], "M": ch["squad_value_real_m"],
            "m": ch["squad_value_term"], "pos": positions, "rejected": rejected,
            "hash": r["final_state_hash"], "cfg": cfg,
            "seconds": round(time.time() - t0, 1)}


def show(r: dict) -> str:
    vs = f" ({r['s_final'] - V2[r['seed']]:+6.2f} vs v2)" if r["seed"] in V2 else ""
    return (f"s{r['seed']:<5} {r['s_final']:8.3f}{vs}  "
            f"H={r['H']:4d}/{r['h']:5.2f}  VA={r['va']:7.0f}/{r['w']:5.2f}  "
            f"M={r['M']:6.0f}/{r['m']:5.2f}  {r['settle']} deaths={r['deaths']} "
            f"rej={r['rejected']} {r['seconds']}s\n       pos {r['pos']}")


def _key(cfg: dict) -> str:
    return json.dumps(cfg, sort_keys=True)


def search(pool, args, seeds: tuple) -> None:
    oracle = args.oracle
    space = importlib.import_module(ORACLES[oracle]).SPACE
    base = {s: {} for s in seeds}
    if args.base:
        base.update({int(k): v for k, v in json.load(open(args.base)).items()
                     if int(k) in base})
    rng = random.Random(args.rng)
    done: dict[int, dict[str, dict]] = {s: {} for s in seeds}
    t0 = time.time()
    log = open(OUT / f"{args.tag}_log.jsonl", "a")

    def mutate(cfg: dict) -> dict:
        c = dict(cfg)
        for k in rng.sample(sorted(space), rng.choice((1, 1, 2, 3))):
            c[k] = rng.choice(space[k])
        return c

    def batch(jobs: list) -> None:
        fresh = []
        for _, cfg, s in jobs:
            if _key(cfg) not in done[s]:
                done[s][_key(cfg)] = {}
                fresh.append((oracle, cfg, s))
        for r in pool.imap_unordered(run_one, fresh):
            log.write(json.dumps({k: r[k] for k in (
                "seed", "s_final", "settle", "deaths", "H", "va", "M", "cfg")}) + "\n")
            done[r["seed"]][_key(r["cfg"])] = r

    def ranked(s: int) -> list:
        ok = [r for r in done[s].values()
              if r and r["settle"] == "completed" and r["deaths"] == 0]
        return sorted(ok, key=lambda r: (-r["s_final"], _key(r["cfg"])))

    batch([(oracle, dict(base[s]), s) for s in seeds]
          + [(oracle, mutate(base[s]), s) for s in seeds for _ in range(args.search)])
    for _ in range(args.rounds):
        jobs = []
        for s in seeds:
            top = ranked(s)[:args.top]
            jobs += [(oracle, mutate(rng.choice(top)["cfg"]), s)
                     for _ in range(args.per_round) if top]
        batch(jobs)
    log.close()
    print(f"{sum(len(d) for d in done.values())} runs in {time.time() - t0:.0f}s")
    best = {s: ranked(s)[0] for s in seeds if ranked(s)}
    for s in best:
        print(show(best[s]))
        print("      ", _key(best[s]["cfg"]))
    if best:
        print(f"mean {sum(r['s_final'] for r in best.values()) / len(best):.3f}")
    json.dump({s: best[s]["cfg"] for s in best},
              open(OUT / f"{args.tag}_best.json", "w"), indent=1, sort_keys=True)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--oracle", choices=sorted(ORACLES), default="v4")
    ap.add_argument("--seeds", default="1", help="comma-separated, e.g. 1,1024,2026")
    ap.add_argument("--eval", action="store_true")
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--set", default="", help="JSON overrides for --eval")
    ap.add_argument("--search", type=int, default=0)
    ap.add_argument("--rounds", type=int, default=0)
    ap.add_argument("--per-round", type=int, default=400)
    ap.add_argument("--top", type=int, default=15)
    ap.add_argument("--base", default="")
    ap.add_argument("--rng", type=int, default=1)
    ap.add_argument("--jobs", type=int, default=10)
    ap.add_argument("--tag", default="search")
    args = ap.parse_args()
    seeds = tuple(int(s) for s in args.seeds.split(","))
    OUT.mkdir(parents=True, exist_ok=True)

    with Pool(args.jobs) as pool:
        if args.eval:
            cfg = json.loads(args.set) if args.set else {}
            rows = pool.map(run_one, [(args.oracle, cfg, s) for s in seeds])
            for r in rows:
                print(show(r))
            print(f"mean {sum(r['s_final'] for r in rows) / len(rows):.3f}")

        if args.check:
            # Harbor's oracle must score exactly its reference on every rerun
            rows = pool.map(run_one, [(args.oracle, {}, s) for s in seeds for _ in (0, 1)])
            ok = True
            for a, b in zip(rows[::2], rows[1::2]):
                same = a["s_final"] == b["s_final"] and a["hash"] == b["hash"]
                ok = ok and same and a["settle"] == "completed" and a["deaths"] == 0
                print(f"s{a['seed']:<5} {a['s_final']:.4f} {a['hash'][:16]} "
                      f"{a['settle']} deaths={a['deaths']} rerun_identical={same}")
            print("CHECK", "PASS" if ok else "FAIL")

        if args.search:
            search(pool, args, seeds)


if __name__ == "__main__":
    main()

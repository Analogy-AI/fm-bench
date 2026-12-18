"""Record the oracle's action log for the Harbor adapter.

The oracle is harbor_adapter/oracle_v4.py, which reads no hidden state. For the
task's seed: play it through Game.call_tool (so every action, including each
advance, lands in the engine's action log), write the log to
harbor_adapter/adapter/fm-bench/src/fm_bench/oracle_data/actions_s<seed>.jsonl.gz and
refresh reference_scores.json. solution/solve.sh replays this log.

harbor_adapter/data/oracle_other_seeds/ keeps older logs of the privileged
oracle_v3 for seeds 1, 1024 and 2026, recorded when the dataset had one task
per seed and oracle_v3 was the reference.

Usage (repo root):  python harbor_adapter/record_oracle.py [--jobs 3]
"""

from __future__ import annotations

import argparse
import gzip
import json
import math
import pathlib
import platform
import sys
from multiprocessing import Pool

REPO = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
OUT = REPO / "harbor_adapter" / "adapter" / "fm-bench" / "src" / "fm_bench" / "oracle_data"
sys.path.insert(0, str(REPO / "harbor_adapter" / "adapter" / "fm-bench" / "src"))
from fm_bench.adapter import tree_hash  # noqa: E402

SEEDS = (1,)  # the task's world: fm_bench.adapter.SEED
OVERRIDES = {"draft": {"enabled": True}, "market_ai": {"sealed_bids": True},
             "opponents": {"tier_mix": "555"}, "revival": {"enabled": True}}


def record(seed: int) -> dict:
    from engine.game import Game
    import harbor_adapter.oracle_v4 as oracle

    oracle.configure({})
    game = Game(seed=seed, years=20, player_club="mid", param_overrides=OVERRIDES)
    packet = game.start()
    while not packet.get("game_over"):
        oracle.policy(game, packet)
        env = game.call_tool("advance", {})
        if not env.get("ok"):
            raise RuntimeError(f"advance rejected: {env}")
        packet = env["data"]
    r = packet["result"]
    with gzip.GzipFile(OUT / f"actions_s{seed}.jsonl.gz", "wb", mtime=0) as f:
        for rec in game.action_log:
            f.write((json.dumps(rec, sort_keys=True) + "\n").encode("utf-8"))
    return {"seed": seed, "s_final": r["s_final"], "hash": r["final_state_hash"],
            "settle": r["settle_reason"], "actions": len(game.action_log)}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--jobs", type=int, default=3)
    args = ap.parse_args()
    OUT.mkdir(parents=True, exist_ok=True)
    with Pool(args.jobs) as pool:
        rows = pool.map(record, SEEDS)
    for r in rows:
        print(r)
    json.dump({
        "track_years": 20,
        "oracle": "harbor_adapter/oracle_v4.py (default configuration)",
        "config": OVERRIDES,
        "measured_on": f"{platform.system()} Python {platform.python_version()}",
        # the engine the log was recorded on (fm_bench.adapter.tree_hash); the
        # adapter refuses to generate the task from any other engine
        "engine_hash": tree_hash(REPO),
        "exact": {str(r["seed"]): r["s_final"] for r in rows},
        "final_state_hash": {str(r["seed"]): r["hash"] for r in rows},
        # rounded DOWN to two decimals: the oracle scores exactly 1.0
        "reference": {str(r["seed"]): math.floor(r["s_final"] * 100) / 100 for r in rows},
    }, open(OUT / "reference_scores.json", "w"), indent=1, sort_keys=True)


if __name__ == "__main__":
    main()

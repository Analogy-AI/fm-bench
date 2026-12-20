"""Original-side parity scores: the Harbor metrics of runs made with the
original harness (run_benchmark.py), read from their manifests.

The Harbor dataset is one task: seed 1, 20 years, the official Solo
configuration. One parity run is one such game, the same unit as one Harbor
trial. This prints each run's S_final and reward, then mean ± sample SEM and the
raw per-run arrays for parity_experiment.json. Runs that do not match the task
or the parity agent's harness settings are listed and left out.

It also prints the hashes of this checkout's engine and harness, the same
hashes a Harbor trial reports (engine_hash in the verifier's result.json,
harness_hash in the parity agent's metadata). With --replay each run's action
log is replayed on this checkout's engine and the replayed score is compared
with the recorded one: a run that reproduces was played on an engine that
behaves the same as this one along its whole trajectory, whichever commit it
was started on.

Runs made with different provider clients are not one sample: a run through a
gateway (run_benchmark.py --base-url, provider_adapter "...@gateway") does not
use the provider's own endpoint, and for most models not its client either.
The script refuses to average such a mix; --adapter NAME keeps one kind, with
NAME as printed in the last column of a run's line.

Usage (repo root):
  python harbor_adapter/score_original_runs.py RUN_ID [RUN_ID ...]
  python harbor_adapter/score_original_runs.py --model MODEL   # every matching run of MODEL
  python harbor_adapter/score_original_runs.py --model MODEL --replay
  python harbor_adapter/score_original_runs.py --model MODEL --adapter openai-chat@gateway
"""

from __future__ import annotations

import argparse
import json
import math
import pathlib
import sys

REPO = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "harbor_adapter" / "adapter" / "fm-bench" / "src"))
RUNS = REPO / "results" / "runs"
SEED = 1  # the task's world: fm_bench.adapter.SEED
OFFICIAL = {"draft": {"enabled": True}, "market_ai": {"sealed_bids": True},
            "opponents": {"tier_mix": "555"}, "revival": {"enabled": True}}
# the parity agent's harness settings (fm_bench/parity_agent.py)
HARNESS = {"club": "mid", "max_tokens": 8000, "soft_turn_limit": 40,
           "hard_turn_limit": 60, "memory_mode": "flat"}


def problems(m: dict) -> list[str]:
    """Why a run is not a parity run of the task; empty if it is one."""
    c = m["config"]
    out = []
    if c.get("seed") != SEED:
        out.append(f"seed={c.get('seed')}")
    if c.get("years") != 20:
        out.append(f"years={c.get('years')}")
    if c.get("param_overrides") != OFFICIAL:
        out.append("non-official param_overrides")
    if c.get("ablations"):
        out.append(f"ablations={c['ablations']}")
    for key, want in HARNESS.items():
        if c.get(key) != want:
            out.append(f"{key}={c.get(key)}")
    if m.get("status") != "finished" or m.get("s_final") is None:
        out.append(f"status={m.get('status')}")
    return out


def mean_sem(xs: list[float]) -> tuple[float, float | None]:
    n = len(xs)
    mean = sum(xs) / n
    if n < 2:
        return mean, None
    return mean, math.sqrt(sum((x - mean) ** 2 for x in xs) / (n * (n - 1)))


def replayed(rid: str) -> tuple[float, str]:
    """Replay a run's action log on this checkout's engine: (S_final, state hash)."""
    from runner.manifest import load_run, rebuild_game

    manifest, records = load_run(rid)
    game, _ = rebuild_game(manifest, records)
    r = game.final_result()
    return float(r["s_final"]), r["final_state_hash"]


def main() -> None:
    from fm_bench.adapter import tree_hash
    from harbor_adapter.reward import reward

    ap = argparse.ArgumentParser()
    ap.add_argument("run_ids", nargs="*")
    ap.add_argument("--replay", action="store_true",
                    help="replay each run on this checkout's engine and compare scores")
    ap.add_argument("--model", help="add every matching run of this model in results/runs")
    ap.add_argument("--adapter", metavar="NAME",
                    help="keep only runs whose provider_adapter is exactly NAME "
                         "(the last column of each run's line), e.g. "
                         "openai-chat@gateway for runs made with "
                         "run_benchmark.py --base-url")
    args = ap.parse_args()
    ids = list(args.run_ids)
    if args.model:
        for path in sorted(RUNS.glob("*/manifest.json")):
            m = json.loads(path.read_text(encoding="utf-8"))
            if m["config"].get("model") == args.model and not problems(m):
                ids.append(path.parent.name)
    if not ids:
        ap.error("give run ids, or --model MODEL with at least one matching run")

    s_finals, rewards, adapters = [], [], set()
    for rid in ids:
        m = json.loads((RUNS / rid / "manifest.json").read_text(encoding="utf-8"))
        bad = problems(m)
        adapter = m["config"].get("provider_adapter")
        if not bad and args.adapter and adapter != args.adapter:
            bad = [f"adapter={adapter}"]
        if bad:
            print(f"{rid:52s} left out: {', '.join(bad)}")
            continue
        s = float(m["s_final"])
        r = reward(s, SEED)
        s_finals.append(s)
        rewards.append(r)
        adapters.add(str(adapter))
        line = (f"{rid:52s} S_final {s:8.4f} reward {r:.4f} {m.get('settle_reason')} "
                f"engine_commit {m.get('engine_commit')} "
                f"adapter {adapter}")
        if args.replay:
            rs, rh = replayed(rid)
            line += (f" | replay {rs:.4f} {'same' if abs(rs - s) < 5e-5 else 'DIFFERENT'} "
                     f"state {rh[:12]}")
        print(line)
    if not s_finals:
        sys.exit("no parity runs among the given ids")
    if len(adapters) > 1:
        sys.exit("these runs were made with different provider clients "
                 f"({', '.join(sorted(adapters))}), so they are not one sample "
                 "and no mean is printed. Keep one kind with --adapter NAME, or "
                 "give the run ids of one kind.")

    for name, xs in (("s_final", s_finals), ("reward", rewards)):
        mean, sem = mean_sem(xs)
        summary = f"{mean:.4f} ± {sem:.4f}" if sem is not None else f"{mean:.4f} (1 run, no SEM)"
        print(f"{name}: {summary} over {len(xs)} run(s); runs {[round(x, 4) for x in xs]}")
    print(f"this checkout: engine_hash {tree_hash(REPO)}")
    print(f"               harness_hash {tree_hash(REPO, ('runner',))}")


if __name__ == "__main__":
    main()

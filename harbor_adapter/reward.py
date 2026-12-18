"""Harbor reward for the FM-Bench Solo adapter.

reward = clip(S_final / reference[seed], 0, 1)

reference[seed] is the oracle's own S_final on that seed (the oracle is
harbor_adapter/oracle_v4.py, which reads no hidden state), rounded DOWN to two
decimals, so the oracle (solution/solve.sh) scores exactly 1.0 and a last-digit
float difference between machines cannot push it below 1. A negative S_final
(a run that destroyed value) maps to 0. The raw S_final is reported next to
the reward as a second metric.
"""

from __future__ import annotations

import json
import pathlib

_REF = json.load(open(pathlib.Path(__file__).parent / "adapter" / "fm-bench" / "src"
                      / "fm_bench" / "oracle_data" / "reference_scores.json"))


def reward(s_final: float, seed: int) -> float:
    ref = _REF["reference"][str(seed)]
    return max(0.0, min(1.0, s_final / ref))


def metrics(s_final: float, seed: int) -> dict:
    return {"reward": round(reward(s_final, seed), 4), "s_final": s_final}

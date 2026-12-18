"""Check that the Harbor transport is transparent to the original runner.

Plays the same game twice with the ORIGINAL runner.llm_agent.LLMAgent driven
by one scripted, deterministic stand-in for the model:

  A) original side: LLMAgent on an in-process engine.game.Game
  B) Harbor side:   LLMAgent on RemoteGame -> `fm.py rpc` subprocess (what
                    environment.exec runs in the agent container) -> the
                    generated game_server.py in its own process (the sidecar)

and compares the score, the final state hash, and a hash over every packet and
tool result the "model" was shown. Equal means the sidecar path changes nothing
the model sees or does, so any parity gap in real runs is model sampling noise.

No API key, no Docker, no Harbor needed. It does not exercise the Harbor agent
class itself (fm_bench/parity_agent.py), which needs Harbor installed.

It plays the task's world (fm_bench.adapter.SEED), cut to --years seasons.

Usage (repo root):  python harbor_adapter/parity_transport_check.py [--years 5]
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile

REPO = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "harbor_adapter" / "adapter" / "fm-bench" / "src"))

OVERRIDES = {"draft": {"enabled": True}, "market_ai": {"sealed_bids": True},
             "opponents": {"tier_mix": "555"}, "revival": {"enabled": True}}
FORMATIONS = ("4-3-3", "4-4-2", "3-5-2")


class ScriptedModel:
    """Deterministic stand-in for a provider adapter. Exercises queries,
    actions, notes, an engine-rejected call, the draft, and advance."""

    adapter_name = "scripted"

    def __init__(self):
        self.stop = 0

    def complete(self, system, messages, tools, max_tokens, temperature):
        from runner.providers import LLMResponse, ToolCall, Usage
        turn = sum(1 for m in messages if m.get("role") == "assistant")
        draft = '"DRAFT"' in messages[0]["text"] or "DRAFT" in messages[0]["text"][:400]

        def tc(i, name, args=None):
            return ToolCall(id=f"s{self.stop}t{turn}c{i}", name=name, args=args or {})

        if draft:
            calls = ([tc(0, "get_draft_pool")] if turn == 0 else
                     [tc(0, "submit_draft", {"picks": [], "auto_fill": True})] if turn == 1
                     else [tc(0, "advance")])
        elif turn == 0:
            calls = [tc(0, "get_squad"), tc(1, "get_finances"),
                     tc(2, "set_tactics", {"formation": FORMATIONS[self.stop % 3],
                                           "style": "possession"}),
                     tc(3, "respond_to_offer", {"action": "reject", "offer_id": "O0"}),
                     tc(4, "append_note", {"text": f"stop {self.stop}"})]
        else:
            calls = [tc(0, "advance")]
        if calls[0].name == "advance":
            self.stop += 1
        return LLMResponse(text=f"turn {turn}", tool_calls=calls, usage=Usage(),
                           served_model="scripted")


class Tap:
    """Wraps a game; hashes everything the runner receives from it."""

    def __init__(self, game):
        self._g = game
        self.h = hashlib.sha256()
        self.calls = 0
        self.world = getattr(game, "world", None)

    def _see(self, obj):
        self.calls += 1
        self.h.update(json.dumps(obj, sort_keys=True).encode("utf-8"))
        return obj

    def start(self):
        return self._see(self._g.start())

    def advance(self):
        return self._see(self._g.advance())

    def call_tool(self, name, args=None):
        return self._see(self._g.call_tool(name, args))

    def final_result(self):
        return self._g.final_result()


def play(game) -> tuple[dict, Tap]:
    from runner.llm_agent import LLMAgent
    tap = Tap(game)
    llm = LLMAgent(model="scripted", api_key="unused", adapter=ScriptedModel(),
                   verbose=False, max_tokens=8000, soft_turn_limit=40,
                   hard_turn_limit=60, memory_mode="flat")
    return llm.play(tap), tap


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--years", type=int, default=5)
    args = ap.parse_args()

    from engine.actions.validate import ValidationError
    from engine.game import Game
    from fm_bench import adapter
    from fm_bench.remote_game import RemoteGame
    from harbor_adapter.e2e_local import collect, start_server

    # A) original side
    res_a, tap_a = play(Game(seed=adapter.SEED, years=args.years, player_club="mid",
                             param_overrides=OVERRIDES))

    # B) Harbor side
    out = pathlib.Path(tempfile.mkdtemp(prefix="fm_harbor_parity_"))
    port = 18090
    try:
        task = adapter.generate(out, REPO, overwrite=True)
        fm = task / "environment" / "fm.py"
        env = dict(os.environ, FM_SERVER=f"http://127.0.0.1:{port}")

        def rpc(name: str, a: dict) -> dict:
            payload = base64.b64encode(
                json.dumps({"name": name, "args": a}).encode()).decode()
            r = subprocess.run([sys.executable, str(fm), "rpc", payload], env=env,
                               capture_output=True, text=True)
            if r.returncode != 0:
                raise RuntimeError(r.stderr[-400:])
            return json.loads(r.stdout.strip().splitlines()[-1])

        proc = start_server(task, port, {"FM_YEARS": str(args.years)})
        try:
            res_b, tap_b = play(RemoteGame(rpc, ValidationError))
            settled, _ = collect(task, port, out / "collect")
        finally:
            proc.kill()
            proc.wait()
    finally:
        shutil.rmtree(out, ignore_errors=True)

    rows = [
        ("S_final", res_a["s_final"], settled["s_final"]),
        ("final state hash", res_a["final_state_hash"], settled["final_state_hash"]),
        ("settle reason", res_a["settle_reason"], settled["settle_reason"]),
        ("score seen by agent", res_a["s_final"], res_b["s_final"]),
        ("observations hash", tap_a.h.hexdigest()[:16], tap_b.h.hexdigest()[:16]),
        ("engine calls", tap_a.calls, tap_b.calls),
        ("tool errors", res_a["diagnostics"]["tool_errors"],
         res_b["diagnostics"]["tool_errors"]),
        ("stops", res_a["diagnostics"]["stops"], res_b["diagnostics"]["stops"]),
    ]
    ok = True
    for name, a, b in rows:
        same = a == b
        ok = ok and same
        print(f"{name:22s} original={a}  harbor={b}  {'same' if same else 'DIFFERENT'}")
    print("TRANSPORT", "TRANSPARENT" if ok else "MISMATCH")
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()

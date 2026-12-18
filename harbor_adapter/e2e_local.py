"""Local end-to-end check of the Harbor task, without Docker or Harbor.

Generates the tasks with the adapter, then for each one: starts the generated
game_server.py as a subprocess (the sidecar), runs the generated
solution/solve.sh against it (the oracle), settles the run with the generated
collect.py, as Harbor does in the sidecar after the agent phase, and checks
reward == 1.0 and the recorded final state hash. It also checks that a fresh
server with no actions settles as abandoned with a low reward, that the
agent-facing port has no /result or /actions route, that the exported action
log is the log that was replayed, and that the result carries the engine hash.

This exercises the same files Harbor will run; it does NOT exercise the
Docker images, the compose network, or Harbor's oracle agent.

Usage (repo root):  python harbor_adapter/e2e_local.py
"""

from __future__ import annotations

import argparse
import gzip
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

REPO = pathlib.Path(__file__).resolve().parents[1]
ADAPTER = REPO / "harbor_adapter" / "adapter" / "fm-bench"
sys.path.insert(0, str(ADAPTER / "src"))


def get(url: str):
    with urllib.request.urlopen(url, timeout=600) as r:
        return json.loads(r.read())


def admin_port(port: int) -> int:
    """The evaluator-only port that goes with an agent-facing port here."""
    return port + 100


def collect(task: pathlib.Path, port: int, out: pathlib.Path) -> tuple[dict, list]:
    """Run the generated collect.py against a local server: (result, actions)."""
    out.mkdir(parents=True, exist_ok=True)
    env = dict(os.environ, FM_ADMIN_PORT=str(admin_port(port)), FM_COLLECT_DIR=str(out))
    subprocess.run([sys.executable, str(task / "environment" / "game" / "collect.py")],
                   env=env, check=True, capture_output=True, text=True)
    result = json.loads((out / "result.json").read_text(encoding="utf-8"))
    with open(out / "actions.jsonl", encoding="utf-8") as f:
        return result, [json.loads(line) for line in f]


def start_server(task: pathlib.Path, port: int,
                 extra_env: dict | None = None) -> subprocess.Popen:
    compose = (task / "environment" / "docker-compose.yaml").read_text(encoding="utf-8")
    env = dict(os.environ)
    for k, v in re.findall(r"- (\w+)=(\S+)", compose):
        env[k] = v
    game = task / "environment" / "game"
    # this server runs on the host, not in the sidecar: keep it on loopback
    env.update(FM_HOST="127.0.0.1", FM_PORT=str(port),
               FM_ADMIN_PORT=str(admin_port(port)),
               # in the image the engine sits next to game_server.py; here it
               # is one directory down
               FM_ENGINE_ROOT=str(game / "fmbench"),
               PYTHONPATH=str(game / "fmbench"), PYTHONHASHSEED="0")
    env.update(extra_env or {})
    proc = subprocess.Popen([sys.executable, str(game / "game_server.py")], env=env)
    for _ in range(120):
        try:
            get(f"http://127.0.0.1:{port}/health")
            return proc
        except (urllib.error.URLError, ConnectionError):
            if proc.poll() is not None:
                raise RuntimeError("game server exited during startup")
            time.sleep(0.5)
    proc.kill()
    raise RuntimeError("game server did not become healthy")


def main() -> None:
    from fm_bench import adapter

    argparse.ArgumentParser(description=__doc__).parse_args()
    refs = adapter.references()
    out = pathlib.Path(tempfile.mkdtemp(prefix="fm_harbor_e2e_"))
    ok = True
    try:
        for i, seed in enumerate([adapter.SEED]):
            task = adapter.generate(out, REPO, overwrite=True)
            leaked = [p.name for p in (task / "environment").iterdir()
                      if p.name in ("engine", "score", "params.yaml")]
            port = 18080 + i
            server = f"http://127.0.0.1:{port}"

            # 1) an untouched game settles as abandoned; the agent-facing port
            #    has no route that settles the run or returns the log
            proc = start_server(task, port)
            try:
                hidden = True
                for route in ("/result", "/actions"):
                    try:
                        get(f"{server}{route}")
                        hidden = False
                    except urllib.error.HTTPError as e:
                        hidden = hidden and e.code == 404
                packet = get(f"{server}/packet")
                idle, _ = collect(task, port, out / "collect_idle")
            finally:
                proc.kill()
                proc.wait()

            # 2) the oracle: solve.sh against a fresh server, then the verifier's read
            proc = start_server(task, port)
            try:
                t0 = time.time()
                env = dict(os.environ, FM_SERVER=server,
                           FM_ORACLE_LOG=str(task / "solution" / "actions.jsonl.gz"))
                solve = subprocess.run(["bash", str(task / "solution" / "solve.sh")],
                                       env=env, capture_output=True, text=True)
                res, exported = collect(task, port, out / "collect_oracle")
                secs = time.time() - t0
                # the audit trail the verifier saves must be the log that was replayed
                with gzip.open(task / "solution" / "actions.jsonl.gz", "rt",
                               encoding="utf-8") as f:
                    recorded = [json.loads(line) for line in f]
                log_ok = exported == recorded
            finally:
                proc.kill()
                proc.wait()

            good = (solve.returncode == 0 and res["reward"] == 1.0
                    and res["settle_reason"] == "completed"
                    and res["final_state_hash"] == refs["final_state_hash"][str(seed)]
                    and hidden and not leaked and log_ok
                    and res["engine_hash"] == refs["engine_hash"]
                    and packet["stop_types"] == ["DRAFT"]
                    and idle["settle_reason"] == "abandoned" and idle["reward"] < 0.2)
            ok = ok and good
            print(f"seed {seed}: oracle reward={res['reward']} S_final={res['s_final']} "
                  f"(reference {res['reference']}) settle={res['settle_reason']} "
                  f"hash_match={res['final_state_hash'] == refs['final_state_hash'][str(seed)]} "
                  f"{secs:.0f}s | idle reward={idle['reward']:.3f} ({idle['settle_reason']}) "
                  f"| settle_routes_hidden={hidden} | engine_in_agent_image={bool(leaked)} "
                  f"| engine_hash_match={res['engine_hash'] == refs['engine_hash']} "
                  f"| action_log_matches={log_ok} "
                  f"| {'OK' if good else 'FAIL'}")
            if solve.returncode != 0:
                print(solve.stdout[-500:], solve.stderr[-1500:])
    finally:
        shutil.rmtree(out, ignore_errors=True)
    print("E2E", "PASS" if ok else "FAIL")
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()

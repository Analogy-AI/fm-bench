# Harbor adapter and parity scripts

This directory holds the [Harbor](https://github.com/harbor-framework/harbor) adapter of the FM-Bench Solo track and the scripts that go with it: the reference policy behind the adapter's oracle, and the original-side half of the parity experiments.

The adapter turns the Solo track into one Harbor task, `fm-bench/fm-bench-solo-20y`: 20 in-game seasons in the public reference world (seed 1) with the official configuration (equal-endowment draft, sealed bids, 5/5/5 opponents, revival). The engine runs in a sidecar container; the agent container gets the rulebook, the tool schemas and an HTTP client.

## Layout

| Path | What it is |
|---|---|
| `adapter/fm-bench/` | The adapter package, the same files as `src/fm-bench/` in the [Harbor adapters repository](https://github.com/harbor-framework/adapters). Its `README.md` describes the task. |
| `oracle_v4.py` | The reference policy. It plays on what the public tools show the managed club and reads no hidden state. Its score is the reward reference. |
| `record_oracle.py` | Plays `oracle_v4` and writes its action log, score and engine hash to `adapter/fm-bench/src/fm_bench/oracle_data/`. The task's oracle replays that log. |
| `tune_oracle.py` | Evaluates `oracle_v4` and searches its settings. `--check` verifies that two runs are identical. |
| `score_original_runs.py` | The original-side parity scores: reads runs made with `run_benchmark.py` and prints per-run scores, mean ± sample SEM, and the engine and harness hashes. |
| `parity_transport_check.py` | Drives the original harness with a scripted stand-in for the model, once on an in-process engine and once through the sidecar, and compares everything the "model" sees. No API key needed. |
| `e2e_local.py` | Generates the task and runs its sidecar, oracle and result collection as local processes. No Docker needed. |
| `reward.py` | The adapter's reward: `clip(S_final / reference, 0, 1)`. |
| `oracle_v3.py`, `data/oracle_other_seeds/` | An earlier, privileged reference policy and its logs, kept for comparison. |

## Reproduce the original side of parity

One parity run is one game: seed 1, 20 years, the official configuration, and the harness settings below. Run it once per parity run, from the repository root:

```bash
pip install -r requirements.txt
export OPENAI_API_KEY=...        # or ANTHROPIC_API_KEY / GEMINI_API_KEY
python run_benchmark.py --agent claude --model <model> --seeds 1 --years 20 \
    --draft --sealed --revival --tier-mix 555 \
    --max-tokens 8000 --soft-turn-limit 40 --hard-turn-limit 60 \
    --spend-cap-usd 400 --cap-mode settle
python harbor_adapter/score_original_runs.py --model <model>
```

The second command takes every finished run of the model in `results/runs` that matches the task and these settings, and prints the scores, their mean ± sample SEM, and this checkout's `engine_hash` and `harness_hash`. Add `--replay` to replay each run's action log on this checkout's engine and compare the replayed score with the recorded one.

## Reproduce the Harbor side

The Harbor side runs the same harness class, `runner.llm_agent.LLMAgent`, from this checkout. Only the game object is replaced: it forwards each tool call into the task's sidecar. From a checkout of the adapters repository:

```bash
export FMBENCH_ROOT=/path/to/this/checkout
cd src/fm-bench && uv run fm-bench --output-dir ../../datasets/fm-bench && cd ../..
PYTHONPATH=src/fm-bench/src uvx --from harbor \
    --with-requirements $FMBENCH_ROOT/requirements.txt \
    harbor run -p datasets/fm-bench \
    --agent-import-path fm_bench.parity_agent:FMBenchParityAgent -m <model>
```

A trial reports `engine_hash` in the verifier's `result.json` and `harness_hash` in the agent metadata of the trial's `result.json`. Two runs are comparable when both hashes equal the ones `score_original_runs.py` prints.

## Checks that need no API key

```bash
python harbor_adapter/e2e_local.py                 # task, sidecar, oracle and collection
python harbor_adapter/parity_transport_check.py    # the sidecar path changes nothing the model sees
python harbor_adapter/tune_oracle.py --check       # the oracle is deterministic
```

## Changing the engine or the oracle

The oracle log replays exactly only on the engine it was recorded on, and the adapter refuses any other engine. After a change to `engine/`, `score/`, `params.yaml` or `oracle_v4.py`, run `python harbor_adapter/record_oracle.py` and regenerate the task.

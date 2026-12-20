"""harbor_adapter/score_original_runs.py: runs made with different provider
clients (a direct run and a --base-url run of the same model id) are never
averaged into one parity sample."""

import json
import sys

import pytest

from harbor_adapter import score_original_runs as sor


def _run(runs, run_id, s_final, adapter, model="gemini-3-flash-preview"):
    d = runs / run_id
    d.mkdir(parents=True)
    config = {"seed": sor.SEED, "years": 20, "param_overrides": sor.OFFICIAL,
              "model": model, "provider_adapter": adapter, **sor.HARNESS}
    (d / "manifest.json").write_text(json.dumps(
        {"config": config, "status": "finished", "s_final": s_final,
         "settle_reason": "completed", "engine_commit": "abc1234"}))


@pytest.fixture
def runs(tmp_path, monkeypatch):
    monkeypatch.setattr(sor, "RUNS", tmp_path)
    _run(tmp_path, "direct_1", 80.0, "google-genai:thinking-high")
    _run(tmp_path, "direct_2", 82.0, "google-genai:thinking-high")
    _run(tmp_path, "gateway_1", 60.0, "openai-chat@gateway")
    _run(tmp_path, "gateway_2", 64.0, "openai-chat@gateway")
    return tmp_path


def _main(monkeypatch, *argv):
    monkeypatch.setattr(sys, "argv", ["score_original_runs.py", *argv])
    sor.main()


def test_a_mix_of_clients_is_not_averaged(runs, monkeypatch, capsys):
    with pytest.raises(SystemExit) as e:
        _main(monkeypatch, "--model", "gemini-3-flash-preview")
    msg = str(e.value)
    assert "google-genai:thinking-high" in msg and "openai-chat@gateway" in msg
    assert "--adapter" in msg
    out = capsys.readouterr().out
    # every run is still listed with its client, but there is no mean
    assert out.count("adapter ") == 4
    assert "s_final:" not in out


def test_explicit_ids_of_both_kinds_are_refused_too(runs, monkeypatch):
    with pytest.raises(SystemExit, match="different provider clients"):
        _main(monkeypatch, "direct_1", "gateway_1")


def test_adapter_keeps_one_kind(runs, monkeypatch, capsys):
    _main(monkeypatch, "--model", "gemini-3-flash-preview", "--adapter", "openai-chat@gateway")
    out = capsys.readouterr().out
    assert "s_final: 62.0000" in out and "over 2 run(s)" in out
    assert out.count("left out: adapter=google-genai:thinking-high") == 2

    _main(monkeypatch, "--model", "gemini-3-flash-preview",
          "--adapter", "google-genai:thinking-high")
    assert "s_final: 81.0000" in capsys.readouterr().out


def test_the_same_client_through_a_gateway_is_another_kind(tmp_path, monkeypatch):
    # the direct client of this model is the OpenAI-compatible one too
    monkeypatch.setattr(sor, "RUNS", tmp_path)
    model = "deepseek-ai/DeepSeek-V4"
    _run(tmp_path, "direct", 70.0, "openai-chat:reasoning-on", model=model)
    _run(tmp_path, "gateway", 72.0, "openai-chat:reasoning-on@gateway", model=model)
    with pytest.raises(SystemExit, match="different provider clients"):
        _main(monkeypatch, "--model", model)


def test_one_kind_needs_no_option(runs, monkeypatch, capsys):
    _main(monkeypatch, "direct_1", "direct_2")
    out = capsys.readouterr().out
    assert "s_final: 81.0000" in out and "over 2 run(s)" in out


def test_adapter_with_no_match(runs, monkeypatch):
    with pytest.raises(SystemExit, match="no parity runs"):
        _main(monkeypatch, "--model", "gemini-3-flash-preview", "--adapter", "nope")

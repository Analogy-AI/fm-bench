"""run_benchmark.py --base-url / --api-key-env: every model call goes to one
OpenAI-compatible endpoint, with the key taken from the named variable."""

import sys

import pytest

import run_benchmark
from runner.llm_agent import LLMAgent
from runner.providers import OpenAICompatAdapter, adapter_name_for_model

URL = "http://127.0.0.1:9/v1"


def test_factory_builds_the_client_llmagent_builds_for_a_base_url(monkeypatch):
    monkeypatch.setenv("GATEWAY_KEY", "gateway-key")
    monkeypatch.setenv("GEMINI_API_KEY", "provider-key")
    factory = run_benchmark.gateway_adapter_factory(URL, "GATEWAY_KEY")
    # a Gemini id would get the Google client on the direct path
    adapter = factory("gemini-3-flash-preview")
    direct = LLMAgent(model="gemini-3-flash-preview", api_key="gateway-key",
                      base_url=URL, verbose=False).adapter
    for a in (adapter, direct):
        assert type(a) is OpenAICompatAdapter
        assert a.model == "gemini-3-flash-preview"   # sent unchanged
        assert a.api_key == "gateway-key"            # not the provider key
        assert str(a._client.base_url).rstrip("/") == URL
    assert adapter.timeout_s == direct.timeout_s
    assert adapter.retry == direct.retry
    # the same client, with the route marked in the name a run records
    assert direct.adapter_name == "openai-chat"
    assert adapter.adapter_name == "openai-chat@gateway"


def test_the_mark_separates_a_gateway_from_the_same_direct_client(monkeypatch):
    # Together ids use the OpenAI-compatible client on the direct path too
    monkeypatch.setenv("GATEWAY_KEY", "gateway-key")
    model = "deepseek-ai/DeepSeek-V4"
    via_gateway = run_benchmark.gateway_adapter_factory(URL, "GATEWAY_KEY")(model)
    assert via_gateway.adapter_name == "openai-chat:reasoning-on@gateway"
    assert adapter_name_for_model(model) == "openai-chat:reasoning-on"


def test_factory_needs_the_named_variable(monkeypatch):
    monkeypatch.delenv("GATEWAY_KEY", raising=False)
    monkeypatch.setenv("OPENAI_API_KEY", "provider-key")
    with pytest.raises(SystemExit, match="GATEWAY_KEY"):
        run_benchmark.gateway_adapter_factory(URL, "GATEWAY_KEY")


@pytest.mark.parametrize("argv", [["--base-url", URL],
                                  ["--api-key-env", "GATEWAY_KEY"]])
def test_the_two_options_go_together(argv, monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["run_benchmark.py", *argv])
    with pytest.raises(SystemExit) as e:
        run_benchmark.main()
    assert e.value.code == 2
    assert "go together" in capsys.readouterr().err


def test_main_hands_the_factory_to_the_run(monkeypatch):
    monkeypatch.setenv("GATEWAY_KEY", "gateway-key")
    seen = {}
    monkeypatch.setattr(run_benchmark, "run_benchmark",
                        lambda **kw: seen.update(kw))
    monkeypatch.setattr(sys, "argv", ["run_benchmark.py", "--model", "m",
                                      "--base-url", URL, "--api-key-env", "GATEWAY_KEY"])
    run_benchmark.main()
    assert type(seen["adapter_factory"]("m")) is OpenAICompatAdapter

    seen.clear()
    monkeypatch.setattr(sys, "argv", ["run_benchmark.py", "--model", "m"])
    run_benchmark.main()
    assert seen["adapter_factory"] is None   # the direct path is unchanged

"""Tests for run_forecast.py.

Strategy: monkeypatch blackwall_sdk.forecast in-process, populate the BW_* env
vars the way the composite action does, capture $GITHUB_OUTPUT writes, and
assert on exit codes + output values.

Run: pytest tests/
"""

from __future__ import annotations

import importlib
import json
import pathlib
import sys
import types

import pytest


# Make `import run_forecast` work when pytest runs from the repo root.
REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def output_file(tmp_path, monkeypatch):
    """Point GITHUB_OUTPUT at a tmp file so we can assert what was written."""
    f = tmp_path / "gh_output"
    f.touch()
    monkeypatch.setenv("GITHUB_OUTPUT", str(f))
    return f


@pytest.fixture
def summary_file(tmp_path, monkeypatch):
    f = tmp_path / "gh_step_summary"
    f.touch()
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(f))
    return f


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    """Strip every BW_* var so each test sets its own."""
    for key in list(__import__("os").environ.keys()):
        if key.startswith("BW_"):
            monkeypatch.delenv(key, raising=False)


@pytest.fixture
def fake_sdk(monkeypatch):
    """Install a fake `blackwall_sdk` module so run_forecast can `from blackwall_sdk import forecast`."""

    class BlackwallError(Exception):
        pass

    state: dict = {"calls": [], "result": None, "raises": None}

    def fake_forecast(*, action, inputs, context, api_key, base_url):
        state["calls"].append({
            "action": action,
            "inputs": inputs,
            "context": context,
            "api_key": api_key,
            "base_url": base_url,
        })
        if state["raises"] is not None:
            raise state["raises"]
        return state["result"]

    mod = types.ModuleType("blackwall_sdk")
    mod.forecast = fake_forecast
    mod.BlackwallError = BlackwallError
    monkeypatch.setitem(sys.modules, "blackwall_sdk", mod)

    # If run_forecast was already imported in a previous test, drop it so the
    # fresh import picks up the new fake module.
    sys.modules.pop("run_forecast", None)

    return state


def _read_outputs(path: pathlib.Path) -> dict[str, str]:
    out: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if "=" in line:
            k, _, v = line.partition("=")
            out[k] = v
    return out


def _set_required_env(monkeypatch, *, action="terraform_apply", inputs_json='{"resource_changes":[]}', mode="enforce"):
    monkeypatch.setenv("BW_API_KEY", "bw_live_test")
    monkeypatch.setenv("BW_ACTION", action)
    monkeypatch.setenv("BW_INPUTS_JSON", inputs_json)
    monkeypatch.setenv("BW_MODE", mode)


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


def test_go_verdict_exits_0_and_writes_outputs(monkeypatch, output_file, summary_file, fake_sdk):
    fake_sdk["result"] = {
        "id": "fc_abc",
        "recommendation": "GO",
        "risk_score": 5,
        "reversibility": {"class": "REVERSIBLE"},
        "gate": "AUTO",
        "red_flags": [],
        "receipt": {"id": "rc_xyz"},
    }
    _set_required_env(monkeypatch)

    rf = importlib.import_module("run_forecast")
    importlib.reload(rf)
    assert rf.main() == 0

    out = _read_outputs(output_file)
    assert out["recommendation"] == "GO"
    assert out["risk-score"] == "5"
    assert out["reversibility"] == "REVERSIBLE"
    assert out["gate"] == "AUTO"
    assert out["forecast-id"] == "fc_abc"
    assert out["receipt-id"] == "rc_xyz"
    assert out["blocked"] == "false"
    assert out["red-flags-json"] == "[]"


def test_stop_verdict_blocks_and_exits_1(monkeypatch, output_file, summary_file, fake_sdk):
    fake_sdk["result"] = {
        "id": "fc_stop",
        "recommendation": "STOP",
        "risk_score": 99,
        "reversibility": {"class": "IRREVERSIBLE"},
        "gate": "HUMAN_REQUIRED",
        "red_flags": [
            {"severity": "critical", "code": "SQL_NO_WHERE", "message": "deletes everything"},
            {"severity": "critical", "code": "IRREVERSIBLE_NO_BACKUP"},
        ],
        "receipt": {"id": "rc_stop"},
    }
    _set_required_env(monkeypatch, action="db_migrate", inputs_json='{"sql":"DROP TABLE users"}')

    rf = importlib.import_module("run_forecast")
    importlib.reload(rf)
    assert rf.main() == 1

    out = _read_outputs(output_file)
    assert out["recommendation"] == "STOP"
    assert out["blocked"] == "true"
    assert "SQL_NO_WHERE" in out["red-flags-json"]
    summary = summary_file.read_text(encoding="utf-8")
    assert "🛑" in summary
    assert "SQL_NO_WHERE" in summary
    assert "Step blocked" in summary


def test_caution_with_caution_action_block_exits_1(monkeypatch, output_file, summary_file, fake_sdk):
    fake_sdk["result"] = {
        "id": "fc_caut",
        "recommendation": "CAUTION",
        "risk_score": 55,
        "reversibility": {"class": "RECOVERABLE"},
        "gate": "CONFIRM",
        "red_flags": [{"severity": "high", "code": "AMOUNT_OUT_OF_BAND"}],
        "receipt": {"id": "rc_caut"},
    }
    _set_required_env(monkeypatch)
    monkeypatch.setenv("BW_CAUTION_ACTION", "block")

    rf = importlib.import_module("run_forecast")
    importlib.reload(rf)
    assert rf.main() == 1
    out = _read_outputs(output_file)
    assert out["blocked"] == "true"


def test_caution_with_caution_action_allow_exits_0_but_warns(monkeypatch, output_file, summary_file, fake_sdk, capsys):
    fake_sdk["result"] = {
        "id": "fc_caut_allow",
        "recommendation": "CAUTION",
        "risk_score": 40,
        "reversibility": {"class": "REVERSIBLE"},
        "gate": "CONFIRM",
        "red_flags": [{"code": "RECIPIENT_UNVERIFIED"}],
        "receipt": {"id": "rc_caut_allow"},
    }
    _set_required_env(monkeypatch)
    monkeypatch.setenv("BW_CAUTION_ACTION", "allow")

    rf = importlib.import_module("run_forecast")
    importlib.reload(rf)
    assert rf.main() == 0
    out = _read_outputs(output_file)
    assert out["blocked"] == "false"
    stderr = capsys.readouterr().err
    assert "::warning" in stderr
    assert "RECIPIENT_UNVERIFIED" in stderr


def test_observe_mode_never_blocks_even_on_stop(monkeypatch, output_file, summary_file, fake_sdk):
    fake_sdk["result"] = {
        "id": "fc_stop_observe",
        "recommendation": "STOP",
        "risk_score": 99,
        "red_flags": [{"code": "SQL_NO_WHERE"}],
        "receipt": {"id": "rc_x"},
    }
    _set_required_env(monkeypatch, mode="observe")

    rf = importlib.import_module("run_forecast")
    importlib.reload(rf)
    assert rf.main() == 0
    out = _read_outputs(output_file)
    assert out["recommendation"] == "STOP"
    assert out["blocked"] == "false"


def test_missing_api_key_exits_1(monkeypatch, output_file, summary_file, fake_sdk):
    monkeypatch.setenv("BW_ACTION", "terraform_apply")
    rf = importlib.import_module("run_forecast")
    importlib.reload(rf)
    assert rf.main() == 1


def test_missing_action_exits_1(monkeypatch, output_file, summary_file, fake_sdk):
    monkeypatch.setenv("BW_API_KEY", "bw_live_test")
    rf = importlib.import_module("run_forecast")
    importlib.reload(rf)
    assert rf.main() == 1


def test_inputs_file_loaded_and_truncated(monkeypatch, output_file, summary_file, fake_sdk, tmp_path):
    plan = tmp_path / "plan.json"
    big = "X" * 50_000  # 50KB
    plan.write_text(big, encoding="utf-8")

    fake_sdk["result"] = {
        "id": "fc_file",
        "recommendation": "GO",
        "risk_score": 5,
        "red_flags": [],
        "receipt": {"id": "rc"},
    }
    monkeypatch.setenv("BW_API_KEY", "bw_live_test")
    monkeypatch.setenv("BW_ACTION", "terraform_apply")
    monkeypatch.setenv("BW_INPUTS_FILE", str(plan))
    monkeypatch.setenv("BW_MAX_INPUT_BYTES", "4096")  # force truncation

    rf = importlib.import_module("run_forecast")
    importlib.reload(rf)
    assert rf.main() == 0
    call = fake_sdk["calls"][0]
    assert call["action"] == "terraform_apply"
    assert call["inputs"]["file"] == "plan.json"
    assert len(call["inputs"]["content"]) <= 4096
    assert call["inputs"]["_truncated"] is True
    assert call["inputs"]["_original_bytes"] == 50_000


def test_inputs_file_missing_exits_1(monkeypatch, output_file, summary_file, fake_sdk):
    monkeypatch.setenv("BW_API_KEY", "bw_live_test")
    monkeypatch.setenv("BW_ACTION", "terraform_apply")
    monkeypatch.setenv("BW_INPUTS_FILE", "/nope/does/not/exist.json")
    rf = importlib.import_module("run_forecast")
    importlib.reload(rf)
    assert rf.main() == 1


def test_bad_inputs_json_exits_1(monkeypatch, output_file, summary_file, fake_sdk):
    monkeypatch.setenv("BW_API_KEY", "bw_live_test")
    monkeypatch.setenv("BW_ACTION", "terraform_apply")
    monkeypatch.setenv("BW_INPUTS_JSON", "{not valid json")
    rf = importlib.import_module("run_forecast")
    importlib.reload(rf)
    assert rf.main() == 1


def test_github_context_threaded_into_forecast(monkeypatch, output_file, summary_file, fake_sdk):
    fake_sdk["result"] = {"id": "fc", "recommendation": "GO", "risk_score": 1, "red_flags": [], "receipt": {"id": "r"}}
    _set_required_env(monkeypatch)
    monkeypatch.setenv("BW_GH_REPO", "acme/widgets")
    monkeypatch.setenv("BW_GH_REF", "refs/heads/main")
    monkeypatch.setenv("BW_GH_SHA", "abc1234")
    monkeypatch.setenv("BW_GH_WORKFLOW", "deploy")
    monkeypatch.setenv("BW_GH_ACTOR", "octocat")
    monkeypatch.setenv("BW_GH_EVENT", "push")

    rf = importlib.import_module("run_forecast")
    importlib.reload(rf)
    assert rf.main() == 0
    sent_ctx = fake_sdk["calls"][0]["context"]
    assert sent_ctx["source"] == "github_actions"
    assert sent_ctx["environment"] == "ci"
    assert sent_ctx["github"]["repository"] == "acme/widgets"
    assert sent_ctx["github"]["actor"] == "octocat"


def test_forecast_error_default_fail_on_error_true_returns_1(monkeypatch, output_file, summary_file, fake_sdk):
    fake_sdk["raises"] = fake_sdk_helper_error("network down")  # type: ignore[name-defined]
    _set_required_env(monkeypatch)

    rf = importlib.import_module("run_forecast")
    importlib.reload(rf)
    assert rf.main() == 1
    summary = summary_file.read_text(encoding="utf-8")
    assert "forecast call failed" in summary
    assert "Step FAILED" in summary


def test_forecast_error_fail_on_error_false_returns_0(monkeypatch, output_file, summary_file, fake_sdk):
    fake_sdk["raises"] = fake_sdk_helper_error("network down")  # type: ignore[name-defined]
    _set_required_env(monkeypatch)
    monkeypatch.setenv("BW_FAIL_ON_ERROR", "false")

    rf = importlib.import_module("run_forecast")
    importlib.reload(rf)
    assert rf.main() == 0
    summary = summary_file.read_text(encoding="utf-8")
    assert "Step continued" in summary


# Helper for the two error tests above — referenced before defined to keep
# the test body next to the assertions; bound by name lookup at call time.
def fake_sdk_helper_error(msg: str) -> Exception:
    # We can't import BlackwallError from the fake module at decoration time;
    # raising the base Exception works because run_forecast catches BlackwallError
    # via a try/except where BlackwallError is bound to the fake module's class.
    from blackwall_sdk import BlackwallError  # type: ignore[import-not-found]
    return BlackwallError(msg)

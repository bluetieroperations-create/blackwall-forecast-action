#!/usr/bin/env python3
"""blackwall-forecast-action runtime entrypoint.

Reads inputs from BW_* env vars (set by the composite action's `env:` block),
calls BLACK_WALL forecast, writes a step summary, sets step outputs, and
exits with the right status code per the gating mode.

This file is invoked from action.yml and is not meant to be imported.
"""

from __future__ import annotations

import json
import os
import pathlib
import sys
from typing import Any


# ---------------------------------------------------------------------------
# Tiny helpers — kept stdlib-only so the action starts fast on cold runners.
# ---------------------------------------------------------------------------


def _env(name: str, default: str = "") -> str:
    """Read an env var, trimming whitespace. Falls back to default."""
    return (os.environ.get(name) or default).strip()


def _bool(s: str, default: bool = False) -> bool:
    return s.lower() in {"1", "true", "yes", "on"} if s else default


def _gh_output(key: str, value: str) -> None:
    """Append `key=value` to $GITHUB_OUTPUT so subsequent steps can read it.

    Falls back to stdout when the runner didn't set the env var (local test).
    """
    path = os.environ.get("GITHUB_OUTPUT")
    line = f"{key}={value}"
    if not path:
        print(f"::output:: {line}")
        return
    # Multi-line values use the heredoc form; we keep it simple because all
    # values are single-line JSON or scalars.
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(line + "\n")


def _gh_summary(markdown: str) -> None:
    """Append markdown to $GITHUB_STEP_SUMMARY for the Actions UI."""
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not path:
        print("=== step summary (no GITHUB_STEP_SUMMARY) ===")
        print(markdown)
        return
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(markdown + "\n")


def _truncate(payload: str, max_bytes: int) -> tuple[str, bool]:
    """Truncate to byte-budget, preserving as much from the front as fits.

    Returns (clipped, was_truncated). We trim from the END because most CI/CD
    payloads (terraform plans, migrations) declare their structural intent
    upfront and the tail is verbose detail.
    """
    encoded = payload.encode("utf-8", errors="replace")
    if len(encoded) <= max_bytes:
        return payload, False
    return encoded[:max_bytes].decode("utf-8", errors="ignore"), True


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------


def main() -> int:
    api_key = _env("BW_API_KEY")
    base_url = _env("BW_BASE_URL") or None
    action = _env("BW_ACTION")
    inputs_file = _env("BW_INPUTS_FILE")
    inputs_json = _env("BW_INPUTS_JSON")
    context_str = _env("BW_CONTEXT", "{}")
    mode = _env("BW_MODE", "enforce").lower()
    caution_action = _env("BW_CAUTION_ACTION", "block").lower()
    fail_on_error = _bool(_env("BW_FAIL_ON_ERROR", "true"), default=True)
    try:
        max_input_bytes = int(_env("BW_MAX_INPUT_BYTES", "32768"))
    except ValueError:
        max_input_bytes = 32768

    if not action:
        print("::error:: blackwall-forecast-action: `action` input is required.", file=sys.stderr)
        return 1
    if not api_key:
        print("::error:: blackwall-forecast-action: `api-key` input is required.", file=sys.stderr)
        return 1
    if mode not in {"observe", "enforce"}:
        mode = "enforce"
    if caution_action not in {"block", "allow"}:
        caution_action = "block"

    # --------------- Build the forecast inputs payload ---------------
    inputs: dict[str, Any]
    if inputs_json:
        try:
            parsed = json.loads(inputs_json)
            inputs = parsed if isinstance(parsed, dict) else {"value": parsed}
        except json.JSONDecodeError as e:
            print(f"::error:: blackwall-forecast-action: `inputs-json` is not valid JSON: {e}", file=sys.stderr)
            return 1
    elif inputs_file:
        path = pathlib.Path(inputs_file)
        if not path.is_file():
            print(f"::error:: blackwall-forecast-action: `inputs-file` not found: {inputs_file}", file=sys.stderr)
            return 1
        raw = path.read_text(encoding="utf-8", errors="replace")
        clipped, truncated = _truncate(raw, max_input_bytes)
        inputs = {
            "file": str(path.name),
            "content": clipped,
        }
        if truncated:
            inputs["_truncated"] = True
            inputs["_original_bytes"] = len(raw.encode("utf-8", errors="replace"))
    else:
        # No payload provided — still useful as a "we ran X step" trace,
        # but the model can't really judge risk. Warn and proceed.
        inputs = {}
        print("::warning:: blackwall-forecast-action: neither `inputs-file` nor `inputs-json` provided. The forecast will be evaluated on action+context only.", file=sys.stderr)

    try:
        ctx_extra = json.loads(context_str) if context_str else {}
        if not isinstance(ctx_extra, dict):
            ctx_extra = {"value": ctx_extra}
    except json.JSONDecodeError:
        print("::warning:: blackwall-forecast-action: `context` was not valid JSON; ignoring.", file=sys.stderr)
        ctx_extra = {}

    context: dict[str, Any] = {
        "source": "github_actions",
        "environment": "ci",
        "github": {
            "repository": _env("BW_GH_REPO"),
            "ref": _env("BW_GH_REF"),
            "sha": _env("BW_GH_SHA"),
            "workflow": _env("BW_GH_WORKFLOW"),
            "actor": _env("BW_GH_ACTOR"),
            "event": _env("BW_GH_EVENT"),
        },
        **ctx_extra,
    }

    # --------------- Call forecast ---------------
    try:
        from blackwall_sdk import forecast, BlackwallError
    except ImportError as e:
        print(f"::error:: blackwall-forecast-action: blackwall-sdk import failed: {e}", file=sys.stderr)
        return 1

    try:
        verdict = forecast(
            action=action,
            inputs=inputs,
            context=context,
            api_key=api_key,
            base_url=base_url,
        )
    except BlackwallError as e:
        print(f"::error:: blackwall-forecast-action: forecast call failed: {e}", file=sys.stderr)
        _gh_summary(_summary_for_error(action, str(e), fail_on_error))
        # CI/CD has a different threat model than agents — failing closed is
        # the safer default for production gates. fail_on_error=false flips to
        # fail-open (warn + proceed).
        return 1 if fail_on_error else 0

    recommendation = str(verdict.get("recommendation") or "")
    risk_score = verdict.get("risk_score")
    reversibility = (verdict.get("reversibility") or {}).get("class", "")
    gate = str(verdict.get("gate") or "")
    forecast_id = str(verdict.get("id") or "")
    receipt = verdict.get("receipt") or {}
    receipt_id = str(receipt.get("id") or "")
    red_flags = verdict.get("red_flags") or []

    blocked = False
    if mode == "enforce":
        if recommendation == "STOP":
            blocked = True
        elif recommendation == "CAUTION" and caution_action == "block":
            blocked = True

    # --------------- Outputs + summary ---------------
    _gh_output("recommendation", recommendation)
    _gh_output("risk-score", str(risk_score) if risk_score is not None else "")
    _gh_output("reversibility", reversibility)
    _gh_output("gate", gate)
    _gh_output("forecast-id", forecast_id)
    _gh_output("receipt-id", receipt_id)
    _gh_output("red-flags-json", json.dumps(red_flags, separators=(",", ":")))
    _gh_output("blocked", "true" if blocked else "false")

    _gh_summary(_summary_for_verdict(
        action=action,
        verdict=verdict,
        mode=mode,
        blocked=blocked,
        red_flags=red_flags,
    ))

    if blocked:
        flag_codes = ", ".join(
            str(f.get("code")) for f in red_flags[:3] if isinstance(f, dict) and f.get("code")
        )
        risk_part = f" (risk {risk_score}/100)" if risk_score is not None else ""
        print(
            f"::error title=BLACK_WALL blocked {action}::"
            f"verdict={recommendation}{risk_part}"
            + (f", flags=[{flag_codes}]" if flag_codes else ""),
            file=sys.stderr,
        )
        return 1

    # Surface CAUTION as a warning even when we let it through.
    if recommendation == "CAUTION":
        codes = ", ".join(
            str(f.get("code")) for f in red_flags[:3] if isinstance(f, dict) and f.get("code")
        )
        print(
            f"::warning title=BLACK_WALL caution {action}::risk {risk_score}/100"
            + (f", flags=[{codes}]" if codes else ""),
            file=sys.stderr,
        )

    return 0


# ---------------------------------------------------------------------------
# Step-summary rendering
# ---------------------------------------------------------------------------


def _summary_for_verdict(*, action: str, verdict: dict, mode: str, blocked: bool, red_flags: list) -> str:
    rec = verdict.get("recommendation") or "—"
    icon = {"GO": "✅", "CAUTION": "⚠️", "STOP": "🛑"}.get(rec, "•")
    risk = verdict.get("risk_score")
    risk_part = f" · risk **{risk}/100**" if risk is not None else ""
    rev = (verdict.get("reversibility") or {}).get("class") or "—"
    gate = verdict.get("gate") or "—"
    fid = verdict.get("id") or "—"
    rid = (verdict.get("receipt") or {}).get("id") or "—"
    block_line = (
        "\n> 🛑 **Step blocked** because mode=`enforce`. Override by setting `mode: observe` "
        "(log only) or addressing the red flags.\n"
        if blocked else ""
    )

    flags_md = ""
    if red_flags:
        flags_md = "\n\n**Red flags**\n\n| severity | code | message |\n|---|---|---|\n"
        for f in red_flags[:10]:
            if not isinstance(f, dict):
                continue
            sev = (f.get("severity") or "").upper() or "—"
            code = f.get("code") or "—"
            msg = (f.get("message") or "").replace("|", "\\|").strip() or "—"
            flags_md += f"| {sev} | `{code}` | {msg} |\n"
        if len(red_flags) > 10:
            flags_md += f"\n_… and {len(red_flags) - 10} more not shown_\n"

    return (
        f"## {icon} BLACK_WALL forecast — `{action}`\n"
        f"\n"
        f"**Verdict:** `{rec}`{risk_part} · reversibility `{rev}` · gate `{gate}` · mode `{mode}`\n"
        f"\n"
        f"- forecast_id: `{fid}`\n"
        f"- receipt_id: `{rid}`\n"
        f"- verify: <https://blackwalltier.com/api/v1/receipts/verify>\n"
        f"{flags_md}"
        f"{block_line}"
    )


def _summary_for_error(action: str, error: str, fail_on_error: bool) -> str:
    behavior = "Step FAILED (fail-on-error=true)." if fail_on_error else "Step continued (fail-on-error=false)."
    return (
        f"## ⚠️ BLACK_WALL forecast call failed — `{action}`\n"
        f"\n"
        f"```\n{error}\n```\n"
        f"\n"
        f"{behavior}\n"
    )


if __name__ == "__main__":
    raise SystemExit(main())

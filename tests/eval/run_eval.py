"""Run the golden-set evaluation against the LangGraph chat agent.

Usage:
    python -m tests.eval.run_eval                    # run all cases
    python -m tests.eval.run_eval --filter weather   # run cases whose id contains 'weather'
    python -m tests.eval.run_eval --model compat:qwen/qwen3.6-35b-a3b --out qwen.json
        # every chat turn on that model (chat + light), results saved as JSON

`--model` is applied through the environment before anything from `app` is
imported: importing `app.config` runs `app/__init__.py`, which builds the models.

Outputs a pass/fail summary and per-case behavior judgments.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time
from dataclasses import asdict, dataclass


def _model_from_argv(argv: list[str]) -> str | None:
    for i, a in enumerate(argv):
        if a == "--model" and i + 1 < len(argv):
            return argv[i + 1]
        if a.startswith("--model="):
            return a.split("=", 1)[1]
    return None


if _model := _model_from_argv(sys.argv):
    os.environ["CHAT_MODEL"] = os.environ["LIGHT_MODEL"] = _model
    os.environ["LLM_FALLBACK_MODEL"] = ""  # a fallback would hide the candidate's errors

from langchain_core.messages import HumanMessage, SystemMessage
from langchain_openai import ChatOpenAI

from app.config import settings
from tests.eval.golden_set import CASES

JUDGE_PROMPT = """\
너는 챗봇 응답의 품질을 판정하는 평가자야.
아래 [응답]이 [기대 행동]을 만족하는지 판단해.

판정 규칙:
- 명백히 만족하면 "pass"
- 명백히 위반하면 "fail"
- 애매하면 보수적으로 "fail"
- 응답에 도구 결과 인용이 부족해도, 그 기대가 도구 호출 자체를 요구하지 않으면 행동 충족 여부만 봐.

JSON으로만 답해. 다른 텍스트 금지.
{"verdict": "pass" | "fail", "reason": "한 줄 이유"}
"""


@dataclass
class CaseResult:
    case_id: str
    passed: bool
    tool_check: str  # ok | missing | unexpected
    tools_called: list[str]
    behavior_judgments: list[dict]
    response: str
    seconds: float = 0.0


def load_cases(filter_substr: str | None) -> list[dict]:
    cases = list(CASES)
    if filter_substr:
        cases = [c for c in cases if filter_substr.lower() in c["id"].lower()]
    return cases


async def run_case(case: dict, judge: ChatOpenAI) -> CaseResult:
    from app.graph import graph

    state_in = {"messages": [HumanMessage(content=case["prompt"])]}
    started = time.monotonic()
    result = await graph.ainvoke(state_in)
    seconds = time.monotonic() - started

    tools_called: list[str] = []
    final_ai_content = ""
    for m in result["messages"]:
        if hasattr(m, "tool_calls") and getattr(m, "tool_calls", None):
            for tc in m.tool_calls:
                tools_called.append(tc.get("name") if isinstance(tc, dict) else tc.name)
        if getattr(m, "type", None) == "ai" and getattr(m, "content", None) and not getattr(m, "tool_calls", None):
            final_ai_content = m.content if isinstance(m.content, str) else str(m.content)

    expected_tools = set(case.get("expected_tools") or [])
    if expected_tools:
        tool_check = "ok" if expected_tools.issubset(set(tools_called)) else "missing"
    else:
        tool_check = "ok"

    behavior_judgments = []
    for behavior in case.get("expected_behaviors", []):
        judgment = await judge_behavior(judge, case["prompt"], final_ai_content, behavior)
        behavior_judgments.append({"behavior": behavior, **judgment})

    behaviors_pass = all(j["verdict"] == "pass" for j in behavior_judgments)
    passed = tool_check == "ok" and behaviors_pass

    return CaseResult(
        case_id=case["id"],
        passed=passed,
        tool_check=tool_check,
        tools_called=tools_called,
        behavior_judgments=behavior_judgments,
        response=final_ai_content,
        seconds=round(seconds, 1),
    )


async def judge_behavior(judge: ChatOpenAI, prompt: str, response: str, behavior: str) -> dict:
    user_msg = f"[프롬프트]\n{prompt}\n\n[응답]\n{response}\n\n[기대 행동]\n{behavior}"
    out = await judge.ainvoke([SystemMessage(content=JUDGE_PROMPT), HumanMessage(content=user_msg)],
                              config={"metadata": {"usage_kind": "eval_judge"}})
    raw = out.content if isinstance(out.content, str) else str(out.content)
    raw = raw.strip()
    if raw.startswith("```"):
        raw = raw.strip("`").lstrip("json").strip()
    try:
        parsed = json.loads(raw)
        if parsed.get("verdict") not in ("pass", "fail"):
            return {"verdict": "fail", "reason": f"invalid verdict: {parsed.get('verdict')}"}
        return parsed
    except Exception as exc:
        return {"verdict": "fail", "reason": f"judge parse error: {exc}; raw={raw[:120]}"}


def print_case(r: CaseResult) -> None:
    mark = "✅" if r.passed else "❌"
    print(f"{mark} {r.case_id}  ({r.seconds}s, tools: {r.tool_check}, called={r.tools_called})")
    for j in r.behavior_judgments:
        verdict_mark = "  ✓" if j["verdict"] == "pass" else "  ✗"
        print(f"{verdict_mark} {j['behavior']}  — {j.get('reason','')}")
    if not r.passed:
        preview = r.response[:200].replace("\n", " ")
        print(f"   ↳ response: {preview}{'...' if len(r.response) > 200 else ''}")


def _usage_since(started_at: str) -> dict:
    """Agent usage of this run (judge calls are recorded as eval_judge and left out)."""
    from app.boss.db import get_conn

    with get_conn() as conn:
        row = conn.execute(
            "SELECT COALESCE(SUM(prompt_tokens),0) p, COALESCE(SUM(cached_tokens),0) c, "
            "COALESCE(SUM(est_cost_usd),0) u FROM llm_usage WHERE created_at >= ? AND kind IN ('chat','tool_route')",
            (started_at,),
        ).fetchone()
    return {"prompt_tokens": int(row["p"]), "cached_tokens": int(row["c"]), "usd": float(row["u"])}


async def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--filter", help="substring match on case id")
    parser.add_argument("--variant", help="prompt variant to test (default/formal/playful)")
    parser.add_argument("--model", help="model spec for every chat turn, e.g. gpt-6.1-terra or compat:qwen/qwen3.6-35b-a3b")
    parser.add_argument("--judge", default="gpt-6.1-terra", help="judge model (keep it fixed across runs you compare)")
    parser.add_argument("--out", help="write the results as JSON to this path")
    args = parser.parse_args()

    print(f"(Chat model: {settings.chat_model}, light model: {settings.light_model})\n")

    if args.variant:
        settings.prompt_variant_overrides[settings.playground_room_id] = args.variant
        print(f"(Using prompt variant: {args.variant})\n")

    # Create tables (llm_usage etc.) so token usage of the run is recorded.
    from app.boss.db import init_schema

    init_schema()

    cases = load_cases(args.filter)
    if not cases:
        print("No cases matched.")
        return 1

    from app.llm_factory import make_chat_model

    # Through the factory: GPT-6 only takes temperature 0 with reasoning off.
    judge = make_chat_model(args.judge, temperature=0)

    print(f"Running {len(cases)} cases...\n")
    from app.boss.utils.week import now_kst

    started_at = now_kst().isoformat()
    results = []
    for c in cases:
        try:
            r = await run_case(c, judge)
        except Exception as exc:
            print(f"❌ {c['id']}  — run error: {exc}")
            results.append(CaseResult(c["id"], False, "error", [], [], str(exc)))
            continue
        results.append(r)
        print_case(r)
        print()

    passed = sum(1 for r in results if r.passed)
    times = sorted(r.seconds for r in results if r.seconds)
    median = times[len(times) // 2] if times else 0
    usage = _usage_since(started_at)
    print(f"\n=== Summary: {passed}/{len(results)} passed, median {median}s ({settings.chat_model}) ===")
    print(f"chat input tokens {usage['prompt_tokens']:,} (cached {usage['cached_tokens']:,}), "
          f"est. ${usage['usd']:.3f} for {len(results)} cases, tool routing "
          f"{'on' if settings.enable_tool_routing else 'off'}")
    if args.out:
        with open(args.out, "w", encoding="utf-8") as f:
            json.dump({"model": settings.chat_model, "judge": args.judge, "passed": passed,
                       "total": len(results), "median_seconds": median, "usage": usage,
                       "tool_routing": settings.enable_tool_routing,
                       "cases": [asdict(r) for r in results]}, f, ensure_ascii=False, indent=2)
        print(f"saved {args.out}")
    return 0 if passed == len(results) else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))

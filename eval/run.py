"""Mirrorbase eval: real questions answered with Mirrorbase as the only source, graded
against reference answers, and compared with the saved baseline.

    uv run python eval/run.py                      # run all questions, grade, gate
    uv run python eval/run.py --set cross-repo     # one set (no gate against the full baseline)
    uv run python eval/run.py --grade FILE         # re-grade saved answers, then gate
    uv run python eval/run.py --write-baseline     # run, then save the result as the new baseline
    uv run python eval/run.py --local DIR          # benchmark: answer from a checkout instead

Each answer comes from headless Claude Code with no built-in tools, only the Mirrorbase
MCP server (--strict-mcp-config) and an empty working directory. A second Claude call,
with no tools, grades it against the reference three times: correct, partly or wrong; the
middle grade counts. Exits 1 when
the run is worse than the baseline (see `gate`). Needs the `claude` CLI, logged in.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import re
import statistics
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

HERE = Path(__file__).parent
QUESTIONS = HERE / "questions.json"
BASELINE = HERE / "baseline.json"
RESULTS = HERE / "results"
POINTS = {"correct": 1.0, "partly": 0.5, "wrong": 0.0}

ANSWER_PROMPT = (
    "You answer product questions about Darb for the support team. Your ONLY source of information is the "
    "mirrorbase MCP tools, which search Darb's code. Do not use any other knowledge about Darb, and do not guess "
    "beyond what the code shows. Follow the mirrorbase server's instructions on how to search and how long to "
    "answer. End with exactly one line: 'Confidence: NN%' (your probability that the answer is correct)."
)

# For --local: the same rules Mirrorbase's server instructions give, with Claude Code's own
# file tools on a checkout in place of the Mirrorbase tools, so only the source differs.
LOCAL_PROMPT = (
    "You answer product questions about Darb for the support team. Your ONLY source of information is the code "
    "in the current directory (darb-portal, darb-mobile, darb-ledger), read with Grep, Glob and Read. Do not use "
    "any other knowledge about Darb, and do not guess beyond what the code shows.\n\n"
    "BEFORE YOU ANSWER (accuracy comes first)\n"
    "1. If the question is about why something happens or what causes it, check every place that writes the "
    "state involved and every caller; more than one path is common: jobs, webhooks, retries, admin actions, "
    "mobile and web.\n"
    "2. If the answer depends on another app or service, follow the route into the other repository.\n"
    "3. Only state what the code you read shows. Cite only lines you read.\n\n"
    "ANSWER LENGTH (default): at most 80 words. The direct answer in 2-4 short plain-language sentences, then at "
    "most 3 key files as repo:path:lines. No headings, no long bullet lists, no background the person did not ask "
    "for. If the code does not settle the question, say so in one sentence.\n\n"
    "End with exactly one line: 'Confidence: NN%' (your probability that the answer is correct)."
)
LOCAL_TOOLS = ["Read", "Grep", "Glob"]

JUDGE_PROMPT = """\
You grade an answer to a question about Darb's product and code against a reference answer
written by an engineer who checked the code. The reference is the ground truth.

- correct: states the reference's key point(s) and contradicts none of them. Extra accurate
  detail is fine; wording does not matter.
- partly: right direction, but misses or blurs a key point of the reference, or hedges
  between the right explanation and a wrong one.
- wrong: contradicts the reference's key point, or does not answer the question.

Question:
{question}

Reference answer:
{reference}

Answer to grade:
{answer}

Reply with one line of JSON only: {{"grade": "correct" | "partly" | "wrong", "reason": "<one sentence>"}}"""


def mirrorbase_tools(url: str) -> list[str]:
    """The server's tool names, so a new tool is allowed without editing this file."""
    from mcp.client.client import Client

    async def names() -> list[str]:
        async with Client(url) as client:
            return [tool.name for tool in (await client.list_tools()).tools]

    return [f"mcp__mirrorbase__{name}" for name in asyncio.run(names())]


def answer(question: dict[str, Any], mcp_config: Path | None, tools: list[str], local: Path | None) -> dict[str, Any]:
    """Mirrorbase as the only source, or with `local`, Claude Code's file tools on that checkout."""
    cmd = ["claude", "-p", question["question"], "--output-format", "stream-json", "--verbose"]
    if local:
        cmd += ["--tools", ",".join(LOCAL_TOOLS), "--strict-mcp-config", "--allowedTools", *LOCAL_TOOLS]
        cmd += ["--append-system-prompt", LOCAL_PROMPT]
    else:
        cmd += ["--tools", "", "--strict-mcp-config", "--mcp-config", str(mcp_config), "--allowedTools", *tools]
        cmd += ["--append-system-prompt", ANSWER_PROMPT]
    cmd += ["--no-session-persistence"]
    with tempfile.TemporaryDirectory(prefix="mb-eval-") as empty:
        started = time.monotonic()
        proc = subprocess.run(
            cmd, cwd=local or empty, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=900
        )
        seconds = time.monotonic() - started
    allowed = LOCAL_TOOLS if local else tools
    used: list[str] = []
    other: list[str] = []
    result: dict[str, Any] = {}
    for line in proc.stdout.splitlines():
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if event.get("type") == "assistant":
            for part in event.get("message", {}).get("content", []):
                if part.get("type") == "tool_use":
                    name = part.get("name", "")
                    (used if name in allowed else other).append(name)
        elif event.get("type") == "result":
            result = event
    text = result.get("result", "") or proc.stderr[-500:]
    confidence = re.search(r"Confidence:\s*(\d{1,3})\s*%", text)
    return {
        "id": question["id"],
        "set": question["set"],
        "answer": text,
        "confidence": int(confidence.group(1)) if confidence else None,
        "seconds": round(seconds, 1),
        "tool_calls": len(used),
        "other_tools": other,
        "error": bool(result.get("is_error", proc.returncode != 0)),
    }


def judge(question: dict[str, Any], run: dict[str, Any], model: str | None, votes: int) -> dict[str, Any]:
    """The middle of `votes` independent grades: one grader flips borderline answers."""
    verdicts = sorted((_grade(question, run, model) for _ in range(votes)), key=lambda v: POINTS[v["grade"]])
    middle = verdicts[len(verdicts) // 2]
    return {**run, **middle, "votes": [v["grade"] for v in verdicts]}


def _grade(question: dict[str, Any], run: dict[str, Any], model: str | None) -> dict[str, str]:
    prompt = JUDGE_PROMPT.format(question=question["question"], reference=question["reference"], answer=run["answer"])
    cmd = ["claude", "-p", prompt, "--output-format", "json", "--tools", "", "--strict-mcp-config"]
    cmd += ["--no-session-persistence"] + (["--model", model] if model else [])
    with tempfile.TemporaryDirectory(prefix="mb-judge-") as cwd:
        proc = subprocess.run(cmd, cwd=cwd, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=300)
    try:
        reply = json.loads(proc.stdout).get("result", "")
        verdict = json.loads(re.search(r"\{.*\}", reply, re.S).group(0))  # type: ignore[union-attr]
        grade = verdict["grade"] if verdict.get("grade") in POINTS else "wrong"
        return {"grade": grade, "reason": verdict.get("reason", "")}
    except (json.JSONDecodeError, AttributeError, KeyError):
        return {"grade": "wrong", "reason": f"judge failed: {proc.stdout[-200:]}{proc.stderr[-200:]}"}


def summarize(runs: list[dict[str, Any]]) -> dict[str, Any]:
    grades = [r["grade"] for r in runs]
    confidences = [r["confidence"] for r in runs if r["confidence"] is not None]
    summary: dict[str, Any] = {
        "questions": len(runs),
        "correct": grades.count("correct"),
        "partly": grades.count("partly"),
        "wrong": grades.count("wrong"),
        "points": sum(POINTS[g] for g in grades),
        "median_seconds": round(statistics.median(r["seconds"] for r in runs), 1),
        "median_confidence": statistics.median(confidences) if confidences else None,
        "mean_confidence": round(statistics.mean(confidences), 1) if confidences else None,
        "errors": sum(r["error"] for r in runs),
        "other_tools": sum(len(r["other_tools"]) for r in runs),
    }
    for name in sorted({r["set"] for r in runs}):
        part = [r for r in runs if r["set"] == name]
        summary[name] = {
            "median_seconds": round(statistics.median(r["seconds"] for r in part), 1),
            "grades": [sum(r["grade"] == g for r in part) for g in POINTS],
        }
    return summary


def gate(summary: dict[str, Any], baseline: dict[str, Any], args: argparse.Namespace) -> list[str]:
    """Reasons the run fails against the baseline; empty when it passes."""
    base = baseline["summary"]
    failures = []
    if summary["errors"] or summary["other_tools"]:
        failures.append(f"{summary['errors']} errored answers, {summary['other_tools']} calls to other tools")
    if summary["points"] < base["points"] - args.points_tolerance:
        failures.append(
            f"accuracy {summary['points']} points (correct 1, partly 0.5) < baseline {base['points']} "
            f"- {args.points_tolerance}"
        )
    limit = round(base["median_seconds"] * args.time_tolerance, 1)
    if summary["median_seconds"] > limit:
        failures.append(f"median {summary['median_seconds']} s > {limit} s (baseline x {args.time_tolerance})")
    return failures


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--url", default="http://localhost:8080/mcp", help="the Mirrorbase MCP endpoint to test")
    parser.add_argument("--set", help="only this set: product-support, darb-agent or cross-repo")
    parser.add_argument("--workers", type=int, default=3, help="questions answered at once")
    parser.add_argument("--judge-model", help="model for grading (default: the CLI's default)")
    parser.add_argument("--judge-votes", type=int, default=3, help="grades per answer; the middle one counts")
    parser.add_argument("--local", type=Path, help="benchmark: answer from this checkout instead (no gate)")
    parser.add_argument("--grade", type=Path, help="re-grade the answers in this results file instead of asking")
    parser.add_argument("--write-baseline", action="store_true", help="save this run as eval/baseline.json")
    parser.add_argument("--points-tolerance", type=float, default=2.0, help="points below baseline allowed")
    parser.add_argument("--time-tolerance", type=float, default=1.25, help="allowed median time, x baseline")
    args = parser.parse_args()

    questions = json.loads(QUESTIONS.read_text())
    if args.set:
        questions = [q for q in questions if q["set"] == args.set]
    by_id = {q["id"]: q for q in questions}

    if args.grade:
        runs = [r for r in json.loads(args.grade.read_text())["results"] if r["id"] in by_id]
    elif args.local:
        local = args.local.resolve()
        with ThreadPoolExecutor(max_workers=args.workers) as pool:
            runs = list(pool.map(lambda q: answer(q, None, [], local), questions))
    else:
        tools = mirrorbase_tools(args.url)
        with tempfile.TemporaryDirectory(prefix="mb-eval-cfg-") as cfg:
            mcp_config = Path(cfg) / "mcp.json"
            mcp_config.write_text(json.dumps({"mcpServers": {"mirrorbase": {"type": "http", "url": args.url}}}))
            with ThreadPoolExecutor(max_workers=args.workers) as pool:
                runs = list(pool.map(lambda q: answer(q, mcp_config, tools, None), questions))
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        graded = list(pool.map(lambda r: judge(by_id[r["id"]], r, args.judge_model, args.judge_votes), runs))

    summary = summarize(graded)
    source = f"local:{args.local.resolve()}" if args.local else args.url
    record = {"created": datetime.now(UTC).isoformat(timespec="seconds"), "source": source, "summary": summary}
    record["results"] = graded
    RESULTS.mkdir(exist_ok=True)
    out = RESULTS / f"{datetime.now(UTC):%Y%m%d-%H%M%S}.json"
    out.write_text(json.dumps(record, indent=2, ensure_ascii=False) + "\n")

    marks = {"correct": "✅", "partly": "🟡", "wrong": "✗"}
    for r in graded:
        print(f"{r['id']:>6} {marks[r['grade']]} {r['seconds']:6.1f}s conf {r['confidence']}  {r['reason']}")
    print(
        f"\n{summary['correct']} correct, {summary['partly']} partly, {summary['wrong']} wrong "
        f"({summary['points']}/{summary['questions']} points), median {summary['median_seconds']} s, "
        f"confidence median {summary['median_confidence']}% (mean {summary['mean_confidence']}%)\nSaved {out}"
    )

    if args.local:
        print("No gate: local benchmark")
        return
    if args.write_baseline:
        BASELINE.write_text(json.dumps(record, indent=2, ensure_ascii=False) + "\n")
        print(f"Baseline written to {BASELINE}")
        return
    if args.set or not BASELINE.exists():
        print("No gate: " + ("partial run" if args.set else "no baseline yet (run with --write-baseline)"))
        return
    baseline = json.loads(BASELINE.read_text())
    base_grades = {r["id"]: r["grade"] for r in baseline["results"]}
    worse = [r["id"] for r in graded if POINTS[r["grade"]] < POINTS[base_grades.get(r["id"], "wrong")]]
    if worse:
        print(f"Worse than baseline: {', '.join(worse)}")
    failures = gate(summary, baseline, args)
    if failures:
        print("FAIL: " + "; ".join(failures))
        sys.exit(1)
    print(f"PASS against baseline of {baseline['created']}")


if __name__ == "__main__":
    main()

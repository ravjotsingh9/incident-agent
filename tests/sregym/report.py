"""The page that shows where the agent stands, made from the runs of the benchmark.

    python -m tests.sregym.report                              write the page again
    python -m tests.sregym.report --add <folder> --run <url>   first save the results of a new run

It needs no package. `benchmarks/sregym-lite/results/` holds one file for each run, and everything else there is made
from those files. A test fails when the page and the files differ.
"""

from __future__ import annotations

import argparse
import html
import json
import re
import sys
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from tests.sregym.benchmark import PROFILE
from tests.sregym.cases import SREGYM_COMMIT
from tests.sregym.lite import BY_NAME, PROBLEMS, Problem

ROOT = Path(__file__).resolve().parents[2]
PAGE = ROOT / "benchmarks" / "sregym-lite"
LEADERBOARD = json.loads(Path(__file__).with_name("leaderboard.json").read_text(encoding="utf-8"))
REPOSITORY = "https://github.com/ravjotsingh9/incident-agent"

FOUND, MISSED, NONE = "found", "missed", "none"
SHOWN = {FOUND: "✅ Found", MISSED: "❌ Missed", NONE: "➖ No result"}
# The three parts of the judge's checklist, in words for a person.
PARTS = {
    "Fault Localization": "Names the part that is broken",
    "Fault Characterization": "Says what is wrong with it",
    "Scope Precision": "Blames nothing else, and describes the effect",
}


# What a run says -----------------------------------------------------------------------------


def outcome(result: Optional[dict[str, Any]]) -> tuple[str, str]:
    """What happened with one problem, and why there is no result. Only a graded diagnosis counts for or against the agent."""
    if result is None:
        return NONE, "The run did not get as far as a diagnosis."
    if result["provider_failed"]:
        return NONE, "The model provider did not answer."
    if "grade" not in result:
        return NONE, "The judge gave no grade."
    return (FOUND if result["grade"]["passed"] else MISSED), ""


def counts(run: dict[str, Any]) -> Counter[str]:
    return Counter(outcome(run["results"].get(problem.name))[0] for problem in PROBLEMS)


def percent(run: dict[str, Any]) -> Optional[float]:
    """The share of graded diagnoses that are right."""
    count = counts(run)
    graded = count[FOUND] + count[MISSED]
    return 100 * count[FOUND] / graded if graded else None


def headline(run: dict[str, Any]) -> str:
    count = counts(run)
    text = f"The agent found the root cause of **{count[FOUND]} of {count[FOUND] + count[MISSED]}** problems"
    share = percent(run)
    text += f" ({share:.0f}%)." if share is not None else "."
    if count[NONE]:
        text += f" {count[NONE]} of the {len(PROBLEMS)} problems gave no result, and {'is' if count[NONE] == 1 else 'are'} not counted."
    return text


def comparison(run: dict[str, Any]) -> str:
    share, rows = percent(run), LEADERBOARD["rows"]
    if share is None or counts(run)[NONE]:
        return "This run is not compared with other agents, because that needs a grade for every problem."
    below = sum(row["diagnosis"] < share for row in rows)
    return f"For diagnosis alone, that is higher than {below} of the {len(rows)} entries on SREGym's public leaderboard."


# The picture ---------------------------------------------------------------------------------

THEMES = {
    "light": {"surface": "#ffffff", "ink": "#191919", "soft": "#666666", "rule": "#dddddd", "dot": "#a8a8a8", "ours": "#257de0", FOUND: "#0aac23", MISSED: "#dc3c3d", NONE: "#8a8a8a"},
    "dark": {"surface": "#191919", "ink": "#efefef", "soft": "#9c9c9c", "rule": "#3a3a3a", "dot": "#707070", "ours": "#338ced", FOUND: "#0aac23", MISSED: "#dc3c3d", NONE: "#8a8a8a"},
}
# Drawn and not typed, so they look the same with every font.
MARKS = {FOUND: "M-6 0 L-2 4 L6 -5", MISSED: "M-5 -5 L5 5 M5 -5 L-5 5", NONE: "M-5 0 L5 0"}


def _text(x: float, y: float, words: str, size: int, color: str, anchor: str = "start", weight: int = 400) -> str:
    return f'<text x="{x:g}" y="{y:g}" font-size="{size}" fill="{color}" text-anchor="{anchor}" font-weight="{weight}">{html.escape(words)}</text>'


def picture(run: dict[str, Any], theme: str) -> str:
    """The result, one tile for each problem, and the agent among the entries of the leaderboard."""
    c, count, share = THEMES[theme], counts(run), percent(run)
    width, left, right = 860, 40, 820
    body = [
        _text(left, 78, f"{count[FOUND]} of {count[FOUND] + count[MISSED]}", 56, c["ink"], weight=700),
        _text(left, 108, "root causes found on SREGym Lite", 18, c["soft"]),
        _text(right, 108, run["date"], 14, c["soft"], "end"),
    ]
    tile, gap = 40, 6.25
    for index, problem in enumerate(PROBLEMS):
        kind = outcome(run["results"].get(problem.name))[0]
        x = left + index * (tile + gap)
        body.append(f'<rect x="{x:g}" y="136" width="{tile}" height="{tile}" rx="6" fill="{c[kind]}"/>')
        body.append(f'<path transform="translate({x + tile / 2:g} {136 + tile / 2})" d="{MARKS[kind]}" fill="none" stroke="#ffffff" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round"/>')
        body.append(_text(x + tile / 2, 194, str(problem.number), 12, c["soft"], "middle"))
    names = {FOUND: "Found", MISSED: "Missed", NONE: "No result"}
    x = float(left)
    for kind, name in names.items():
        if count[kind]:
            body.append(f'<rect x="{x:g}" y="210" width="12" height="12" rx="3" fill="{c[kind]}"/>')
            label = f"{name}: {count[kind]}"
            body.append(_text(x + 18, 221, label, 14, c["ink"]))
            x += 18 + 8 * len(label) + 24
    height = 246
    if share is not None and not count[NONE]:
        # One dot for each entry, at its diagnosis score. Equal scores are stacked.
        base, height = 470, 540
        scale = lambda value: left + (right - left) * value / 100  # noqa: E731
        body.append(_text(left, 278, "Diagnosis score of this agent and of every entry on the leaderboard", 16, c["ink"], weight=600))
        stacked: Counter[int] = Counter()
        for row in sorted(LEADERBOARD["rows"], key=lambda row: row["diagnosis"]):
            place = round(row["diagnosis"] / 2)
            body.append(f'<circle cx="{scale(place * 2):g}" cy="{base - 9 - 12 * stacked[place]:g}" r="5" fill="{c["dot"]}"/>')
            stacked[place] += 1
        body.append(f'<path d="M{left} {base} H{right}" stroke="{c["rule"]}"/>')
        for value in range(0, 101, 25):
            body.append(_text(scale(value), base + 20, f"{value}%", 13, c["soft"], "middle"))
        ours = scale(share)
        anchor = "end" if share > 60 else "start"
        body.append(f'<path d="M{ours:g} 306 V{base}" stroke="{c["ours"]}" stroke-width="2"/>')
        body.append(f'<circle cx="{ours:g}" cy="{base}" r="7" fill="{c["ours"]}" stroke="{c["surface"]}" stroke-width="2"/>')
        body.append(_text(ours + (-10 if anchor == "end" else 10), 318, f"This agent: {share:.0f}%", 15, c["ink"], anchor, 600))
        body.append(f'<circle cx="{left + 5}" cy="517" r="5" fill="{c["dot"]}"/>')
        body.append(_text(left + 18, 522, f"An entry on the leaderboard, read on {LEADERBOARD['read']}. Those agents also repair the fault.", 13, c["soft"]))
    label = html.escape(re.sub(r"\*\*", "", headline(run)))
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {width} {height}" width="{width}" height="{height}" role="img" aria-label="{label}" '
        f'font-family="system-ui, -apple-system, Segoe UI, Helvetica, Arial, sans-serif">\n'
        f'<rect width="{width}" height="{height}" rx="10" fill="{c["surface"]}"/>\n' + "\n".join(body) + "\n</svg>\n"
    )


# The page ------------------------------------------------------------------------------------


def plain(text: str) -> str:
    """The text of a model as text alone. No link, image, mention, or HTML in it works on the page."""
    escaped = "".join(each if each.isalnum() or each in " .,;:'\"/%=+?" else f"&#{ord(each)};" for each in " ".join(text.split()))
    # GitHub makes a link from a bare address too.
    return re.sub(r"(?i)(https?|ftp|www)(?=[:.])", lambda found: f"{found[0][0]}&#8203;{found[0][1:]}", escaped)


def _minutes(result: dict[str, Any]) -> str:
    return f"{result['seconds'] / 60:.1f} min"


def _row(problem: Problem, result: Optional[dict[str, Any]]) -> str:
    kind, _ = outcome(result)
    score = f"{result['grade']['score']:.2f}" if result and kind != NONE else ""
    return f"| {problem.number} | {SHOWN[kind]} | {problem.fault} | {problem.app} | {score} | {_minutes(result) if result else ''} |"


def _details(problem: Problem, result: Optional[dict[str, Any]]) -> list[str]:
    kind, reason = outcome(result)
    lines = ["<details>", f"<summary><b>{problem.number}. {problem.fault}</b>: {SHOWN[kind]}</summary>", "", f"SREGym calls it `{problem.name}`. {reason}".rstrip(), ""]
    if result and not result["provider_failed"]:
        lines += ["The agent's diagnosis:", "", f"> {plain(result['diagnosis'])}", ""]
    if result and kind != NONE:
        missed = [each["question"] for part in result["grade"]["parts"] for each in part["questions"] if each["answer"] == "no"]
        lines += ["The judge answered no to:", "", *(f"- {plain(each)}" for each in missed), ""] if missed else ["The judge answered yes to every question.", ""]
    return [*lines, "</details>", ""]


def _strengths(run: dict[str, Any]) -> list[str]:
    graded = [result["grade"] for problem in PROBLEMS if (result := run["results"].get(problem.name)) and outcome(result)[0] != NONE]
    if not graded:
        return []
    lines = ["## Strong and weak points", "", "| What the judge asks | Average score |", "| --- | --- |"]
    for name, words in PARTS.items():
        scores = [part["score"] for each in graded for part in each["parts"] if part["name"] == name]
        lines.append(f"| {words} | {100 * sum(scores) / len(scores):.0f}% |")
    lines += ["", "| Application | Found |", "| --- | --- |"]
    for app in dict.fromkeys(problem.app for problem in PROBLEMS):
        kinds = Counter(outcome(run["results"].get(problem.name))[0] for problem in PROBLEMS if problem.app == app)
        lines.append(f"| {app} | {kinds[FOUND]} of {kinds[FOUND] + kinds[MISSED]} |")
    return [*lines, ""]


def _others(run: dict[str, Any]) -> list[str]:
    rows = [(row["diagnosis"], f"| {row['agent']} | {row['model']} | {row['diagnosis']:.1f}% |") for row in LEADERBOARD["rows"]]
    share = percent(run)
    if share is not None and not counts(run)[NONE]:
        rows.append((share, f"| **This agent** | **{', '.join(models(run))}** | **{share:.1f}%** |"))
    ordered = [line for _, line in sorted(rows, key=lambda row: -row[0])]
    return ["<details>", "<summary>Every entry, by diagnosis score</summary>", "", "| Agent | Model | Diagnosis |", "| --- | --- | --- |", *ordered, "", "</details>", ""]


def models(run: dict[str, Any]) -> list[str]:
    return sorted({model for result in run["results"].values() for model in result["models"]})


def _judges(run: dict[str, Any]) -> str:
    return ", ".join(sorted({result["grade"]["judge_model"] for result in run["results"].values() if "grade" in result})) or "none"


HOW = f"""## How it is measured

[SREGym](https://github.com/SREGym/SREGym) is a public benchmark for agents that work on incidents. Its Lite set breaks real applications on Kubernetes in {len(PROBLEMS)} ways. For each one, the workflow [benchmark-sregym.yml](../../.github/workflows/benchmark-sregym.yml):

1. Creates a new cluster, deploys the application, and lets SREGym break it.
2. Gives the agent what SREGym gives to every agent: the name of the application, its namespaces, a description, and that something is wrong. The agent sees the cluster through SREGym's own filter, which hides the test equipment.
3. Lets SREGym's judge compare the diagnosis with the known cause. The judge is a separate model call with a checklist of nine questions. 70% is enough to pass. A diagnosis that gives up is graded too.

## What it does not say

- **It measures the diagnosis alone.** The agent reads and does not repair here. The agents on the leaderboard also repair, and are ranked by both.
- **Each problem runs once.** One problem is {100 / len(PROBLEMS):.0f} points, and a model can answer in another way the next time. SREGym advises three runs of each.
- **The judge is the model that the agent uses too.** The two can share a blind spot. The leaderboard can use another judge, so a difference of a few points means little, and this is not an entry on the leaderboard.
- **The agent works without metrics and logs servers.** SREGym offers them, and this agent has only its Kubernetes tools here.
"""


def page(runs: list[dict[str, Any]]) -> str:
    """`runs` starts with the newest."""
    lines = ["# Where the agent stands", ""]
    if not runs:
        return "\n".join([*lines, "The benchmark has not run yet. The owner of the repository starts it under **Actions**, with **Benchmark the agent on SREGym Lite**.", "", HOW])
    run = runs[0]
    lines += [
        "<picture>",
        '  <source media="(prefers-color-scheme: dark)" srcset="result-dark.svg">',
        f'  <img alt="{html.escape(headline(run).replace("**", ""))}" src="result-light.svg">',
        "</picture>",
        "",
        f"{headline(run)} {comparison(run)}",
        "",
        "| | |",
        "| --- | --- |",
        f"| Date | {run['date']} |",
        f"| Agent | [`{run['commit'][:7]}`]({REPOSITORY}/commit/{run['commit']}) with {', '.join(f'`{model}`' for model in models(run)) or 'no model'} |",
        f"| Judge | `{_judges(run)}` |",
        f"| SREGym | [`{run['sregym_commit'][:7]}`](https://github.com/SREGym/SREGym/tree/{run['sregym_commit']}), profile `{run['profile']}` |",
        f"| Log | [The run on GitHub]({run['run']}) |",
        "",
        "## Every problem",
        "",
        "| | Result | What was broken | Application | Score | Time |",
        "| --- | --- | --- | --- | --- | --- |",
        *(_row(problem, run["results"].get(problem.name)) for problem in PROBLEMS),
        "",
        *_strengths(run),
        "## Next to other agents",
        "",
        f"{comparison(run)} The scores are from the [leaderboard of SREGym Lite]({LEADERBOARD['source']}) ({LEADERBOARD['cohort']}), read on {LEADERBOARD['read']}.",
        "",
        *_others(run),
        HOW,
        "## What the agent said",
        "",
        "A model wrote these texts. They are shown as they are.",
        "",
        *(line for problem in PROBLEMS for line in _details(problem, run["results"].get(problem.name))),
        "## Every run",
        "",
        "| Date | Found | No result | Agent | Models |",
        "| --- | --- | --- | --- | --- |",
    ]
    for each in runs:
        count = counts(each)
        lines.append(f"| [{each['date']}]({each['run']}) | {count[FOUND]} of {count[FOUND] + count[MISSED]} | {count[NONE]} | `{each['commit'][:7]}` | {', '.join(models(each))} |")
    return "\n".join(lines) + "\n"


# The files -----------------------------------------------------------------------------------


def files(folder: Path) -> dict[str, str]:
    """Everything that is made from the runs in a folder."""
    runs = [json.loads(path.read_text(encoding="utf-8")) for path in (folder / "results").glob("*.json")]
    runs.sort(key=lambda run: (run["started"], run["run"]), reverse=True)
    made = {"README.md": page(runs)}
    if runs:
        made |= {f"result-{theme}.svg": picture(runs[0], theme) for theme in THEMES}
    return made


def write(folder: Path = PAGE) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    for name, text in files(folder).items():
        (folder / name).write_text(text, encoding="utf-8")


def add(results: Path, commit: str, run: str, folder: Path = PAGE, now: Optional[datetime] = None) -> dict[str, Any]:
    """Save the results of one run of the benchmark."""
    now = now or datetime.now(timezone.utc)
    found = {name: json.loads(path.read_text(encoding="utf-8")) for name in BY_NAME if (path := results / f"{name}.json").exists()}
    if not any("grade" in result for result in found.values()):
        raise ValueError("no diagnosis was graded, so there is nothing to show")
    saved = {
        "date": f"{now:%Y-%m-%d}",
        "started": f"{now:%Y-%m-%dT%H:%M:%SZ}",
        "commit": commit,
        "run": run,
        "sregym_commit": SREGYM_COMMIT,
        "profile": PROFILE,
        "results": found,
    }
    (folder / "results").mkdir(parents=True, exist_ok=True)
    name = f"{now:%Y-%m-%d}-{run.rstrip('/').rsplit('/', 1)[-1]}.json"
    (folder / "results" / name).write_text(json.dumps(saved, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return saved


def main() -> int:
    parser = argparse.ArgumentParser(description="Write the page that shows where the agent stands.")
    parser.add_argument("--add", type=Path, metavar="FOLDER", help="first save the results in this folder as a new run")
    parser.add_argument("--run", help="the address of that run on GitHub")
    parser.add_argument("--commit", help="the commit of the agent that ran")
    arguments = parser.parse_args()
    if arguments.add:
        if not (arguments.run and arguments.commit):
            parser.error("--add needs --run and --commit")
        try:
            saved = add(arguments.add, arguments.commit, arguments.run)
        except ValueError as error:
            print(f"report: {error}", file=sys.stderr)
            return 1
        print(f"{headline(saved)} {comparison(saved)}")
    write()
    return 0


if __name__ == "__main__":
    sys.exit(main())

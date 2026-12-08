"""Run one review round: blind -> cross -> synth.

    python -m collab.round all   --round 1 --proposal proposal/v1.md
    python -m collab.round blind --round 1 --proposal proposal/v1.md
    python -m collab.round cross --round 1
    python -m collab.round synth --round 1

Outputs land in reviews/round-N/. Existing files are kept unless --force,
so a failed stage can be re-run without paying for the others again.
"""

from __future__ import annotations

import argparse
import json
import sys
import tomllib
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from .providers import ADAPTERS, ReviewError, call

ROOT = Path(__file__).resolve().parent.parent


def load_config(path: Path) -> tuple[list[dict], str]:
    cfg = tomllib.loads(path.read_text(encoding="utf-8"))
    reviewers = []
    for r in cfg.get("reviewer", []):
        if r["kind"] not in ADAPTERS:
            sys.exit(f"reviewers.toml: 未知的 kind '{r['kind']}'（{r['name']}）")
        if r["kind"] == "cli" and not r.get("command"):
            sys.exit(f"reviewers.toml: {r['name']} 是 cli 类型，需要 command")
        if r["kind"] not in ("mock", "cli") and not r.get("model"):
            print(f"跳过 {r['name']}：未填写 model")
            continue
        reviewers.append(r)
    if not reviewers:
        sys.exit("reviewers.toml 里没有可用的评审者")
    synth = cfg.get("synthesis", {}).get("reviewer", reviewers[0]["name"])
    return reviewers, synth


def prompt(name: str) -> str:
    return (ROOT / "prompts" / f"{name}.md").read_text(encoding="utf-8")


def record(meta_path: Path, stage: str, name: str, entry: dict) -> None:
    meta = json.loads(meta_path.read_text(encoding="utf-8")) if meta_path.exists() else {}
    meta.setdefault(stage, {})[name] = entry
    meta_path.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")


def run_stage(stage: str, jobs: list[tuple[dict, str, Path]], system: str,
              meta_path: Path, force: bool) -> bool:
    """Run (reviewer, user_message, out_path) jobs in parallel. True if all succeeded."""
    todo = []
    for cfg, user, out in jobs:
        if out.exists() and not force:
            print(f"[{stage}] {cfg['name']}: 已存在，跳过（--force 可重跑）")
        else:
            todo.append((cfg, user, out))

    def one(job):
        cfg, user, out = job
        try:
            return job, call(cfg, system, user), None
        except ReviewError as e:
            return job, None, str(e)

    ok = True
    with ThreadPoolExecutor(max_workers=max(len(todo), 1)) as pool:
        for (cfg, _, out), result, err in pool.map(one, todo):
            if err:
                ok = False
                print(f"[{stage}] {cfg['name']}: 失败 — {err}")
                record(meta_path, stage, cfg["name"], {"error": err})
                continue
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_text(result.text.rstrip() + "\n", encoding="utf-8")
            record(meta_path, stage, cfg["name"], {"model": result.model, "usage": result.usage})
            print(f"[{stage}] {cfg['name']}: 完成 → {out.relative_to(ROOT)}  {result.usage}")
    return ok


def section(title: str, body: str) -> str:
    return f"<{title}>\n{body.strip()}\n</{title}>\n\n"


def read_reviews(folder: Path, reviewers: list[dict]) -> dict[str, str]:
    return {r["name"]: (folder / f"{r['name']}.md").read_text(encoding="utf-8")
            for r in reviewers if (folder / f"{r['name']}.md").exists()}


def stage_blind(rdir: Path, reviewers, proposal: Path, force: bool) -> bool:
    material = section("proposal", proposal.read_text(encoding="utf-8"))
    decisions = ROOT / "decisions.md"
    if decisions.exists():
        material += section("decisions_so_far", decisions.read_text(encoding="utf-8"))
    (rdir / "proposal.md").write_text(proposal.read_text(encoding="utf-8"), encoding="utf-8")
    jobs = [(r, material, rdir / "blind" / f"{r['name']}.md") for r in reviewers]
    return run_stage("blind", jobs, prompt("blind"), rdir / "meta.json", force)


def stage_cross(rdir: Path, reviewers, force: bool) -> bool:
    blind = read_reviews(rdir / "blind", reviewers)
    if len(blind) < 2:
        sys.exit("交叉评审至少需要两份盲审意见")
    proposal = (rdir / "proposal.md").read_text(encoding="utf-8")
    jobs = []
    for r in reviewers:
        if r["name"] not in blind:
            continue
        user = section("proposal", proposal) + section("your_blind_review", blind[r["name"]])
        for other, text in blind.items():
            if other != r["name"]:
                user += section(f"review_by_{other}", text)
        jobs.append((r, user, rdir / "cross" / f"{r['name']}.md"))
    return run_stage("cross", jobs, prompt("cross"), rdir / "meta.json", force)


def stage_synth(rdir: Path, reviewers, synth_name: str, force: bool) -> bool:
    synth = next((r for r in reviewers if r["name"] == synth_name), reviewers[0])
    user = ""
    for stage in ("blind", "cross"):
        for name, text in read_reviews(rdir / stage, reviewers).items():
            user += section(f"{stage}_review_by_{name}", text)
    if not user:
        sys.exit("没有可归纳的评审意见")
    return run_stage("synth", [(synth, user, rdir / "summary.md")],
                     prompt("synthesis"), rdir / "meta.json", force)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("stage", choices=["blind", "cross", "synth", "all"])
    ap.add_argument("--round", type=int, required=True, dest="n")
    ap.add_argument("--proposal", type=Path, help="方案文件（blind / all 阶段必填）")
    ap.add_argument("--config", type=Path, default=ROOT / "reviewers.toml")
    ap.add_argument("--force", action="store_true", help="覆盖已有输出")
    args = ap.parse_args()

    reviewers, synth_name = load_config(args.config)
    rdir = ROOT / "reviews" / f"round-{args.n}"
    rdir.mkdir(parents=True, exist_ok=True)

    fail = "有评审者失败，见上方日志；修好后重跑同一命令即可，已完成的不会重复计费"
    if args.stage in ("blind", "all"):
        if not args.proposal:
            sys.exit("blind 阶段需要 --proposal")
        if not stage_blind(rdir, reviewers, args.proposal, args.force):
            sys.exit(fail)
    if args.stage in ("cross", "all"):
        if not stage_cross(rdir, reviewers, args.force):
            sys.exit(fail)
    if args.stage in ("synth", "all"):
        if not stage_synth(rdir, reviewers, synth_name, args.force):
            sys.exit(fail)

    print(f"\n完成。请阅读 {rdir.relative_to(ROOT)}/summary.md，然后把裁决写进 decisions.md")


if __name__ == "__main__":
    main()

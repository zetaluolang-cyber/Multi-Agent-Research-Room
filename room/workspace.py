"""Vendor-independent shared project memory: Markdown files under git.

Three kinds of data are kept apart on purpose:
  - raw discussion      -> the event store (SQLite), never edited
  - summaries / minutes -> workspace/meetings/, marked as unapproved
  - approved content    -> project files, changed only through PI approval
"""

from __future__ import annotations

import subprocess
import time
from pathlib import Path

MAX_CONTEXT_FILE = 60_000  # characters; larger files are named but not inlined

SEED = {
    "USER_PROFILE.md": "# PI 简介\n\n（由 PI 自己填写。默认不会发给模型。）\n",
    "agents/README.md": "# 成员私有说明\n\n`agents/<成员id>.md` 只会发给对应成员，用来写它的角色和注意事项。\n",
    "meetings/README.md": "# 讨论纪要\n\n由模型生成、未经 PI 批准的纪要。不是正式结论。\n",
    "artifacts/README.md": "# 产出物\n",
}
PROJECT_SEED = {
    "PROTOCOL.md": "# 研究协议\n\n（正式协议。只能经 PI 批准后修改。）\n",
    "HYPOTHESES.md": "# 假设\n",
    "DECISIONS.md": "# 已批准的决策\n\n只有 PI 批准的内容会出现在这里。\n",
    "RELATED_WORK.md": "# 相关工作\n\n每条注明：已核实 / 未核实，以及核实人。\n",
    "OPEN_QUESTIONS.md": "# 未决问题\n",
    "EXPERIMENTS/README.md": "# 实验记录\n",
    "REVIEWS/README.md": "# 评审意见\n",
}


class WorkspaceError(ValueError):
    pass


class Workspace:
    def __init__(self, root: Path | str):
        self.root = Path(root).resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        for rel, text in SEED.items():
            self._seed(self.root / rel, text)
        if not (self.root / ".git").exists():
            self._git("init", "-q")
            self._commit("初始化 workspace")

    @staticmethod
    def _seed(path: Path, text: str) -> None:
        if not path.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")

    # git ------------------------------------------------------------------
    def _git(self, *args: str) -> None:
        try:
            subprocess.run(["git", "-C", str(self.root), "-c", "user.name=PI",
                            "-c", "user.email=pi@localhost", *args],
                           capture_output=True, check=False, timeout=30)
        except (FileNotFoundError, subprocess.TimeoutExpired):
            pass  # versioning is best-effort; the files are still written

    def _commit(self, message: str) -> None:
        self._git("add", "-A")
        self._git("commit", "-q", "-m", message)

    # projects -------------------------------------------------------------
    def projects(self) -> list[str]:
        base = self.root / "projects"
        return sorted(p.name for p in base.iterdir() if p.is_dir()) if base.exists() else []

    def ensure_project(self, project: str) -> Path:
        if not project or not all(c.isalnum() or c in "-_" for c in project):
            raise WorkspaceError("项目名只能包含字母、数字、- 和 _")
        pdir = self.root / "projects" / project
        new = not pdir.exists()
        for rel, text in PROJECT_SEED.items():
            self._seed(pdir / rel, text)
        if new:
            self._commit(f"新建项目 {project}")
        return pdir

    def resolve(self, project: str, rel: str) -> Path:
        """Map a model- or user-supplied path to a Markdown file inside the project."""
        pdir = self.ensure_project(project)
        path = (pdir / rel.strip()).resolve()
        if pdir not in path.parents or path.suffix != ".md" or any(p.startswith(".") for p in path.parts):
            raise WorkspaceError(f"路径不在项目资料范围内: {rel}")
        return path

    def files(self, project: str) -> list[dict]:
        pdir = self.ensure_project(project)
        return [{"path": str(p.relative_to(pdir)), "size": p.stat().st_size}
                for p in sorted(pdir.rglob("*.md"))]

    def read(self, project: str, rel: str) -> str:
        path = self.resolve(project, rel)
        if not path.exists():
            raise WorkspaceError(f"文件不存在: {rel}")
        return path.read_text(encoding="utf-8")

    # context --------------------------------------------------------------
    def context(self, project: str, files: list[str], member: str) -> str:
        """The shared memory a member is allowed to see for this project."""
        out = []
        for rel in files:
            try:
                text = self.read(project, rel)
            except WorkspaceError:
                continue
            if len(text) > MAX_CONTEXT_FILE:
                out.append(f'<file path="{rel}" omitted="true">文件过大（{len(text)} 字符），未载入。</file>')
            else:
                out.append(f'<file path="{rel}">\n{text.strip()}\n</file>')
        private = self.root / "agents" / f"{member}.md"
        if private.exists():
            out.append(f"<your_private_notes>\n{private.read_text(encoding='utf-8').strip()}\n</your_private_notes>")
        return "\n".join(out)

    # writes ---------------------------------------------------------------
    def append_approved(self, project: str, rel: str, body: str, author: str, event_id: str) -> str:
        """Append PI-approved text. Appending means nobody's earlier work is overwritten."""
        path = self.resolve(project, rel)
        stamp = time.strftime("%Y-%m-%d %H:%M")
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as f:
            f.write(f"\n\n<!-- PI 批准于 {stamp}；提出者 {author}；来源 {event_id} -->\n{body.strip()}\n")
        self._commit(f"{project}/{rel}: PI 批准 {author} 的修改（{event_id}）")
        return str(path.relative_to(self.root))

    def write_minutes(self, session: dict, author: str, text: str) -> str:
        name = f"{time.strftime('%Y%m%d-%H%M%S')}-{session['id']}.md"
        path = self.root / "meetings" / name
        path.write_text(
            f"# 讨论纪要：{session['title']}\n\n"
            f"> 由 {author} 生成，**未经 PI 批准**。这是对讨论的归纳，不是已确认的事实或决策。\n\n"
            f"{text.strip()}\n", encoding="utf-8")
        self._commit(f"纪要 {name}")
        return str(path.relative_to(self.root))

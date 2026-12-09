"""Provider adapters. One function per vendor: (cfg, system, user, on_delta) -> Result.

Each adapter uses that vendor's official SDK (or its official CLI) and reads
credentials from the environment. SDKs are imported lazily so a missing
package only matters for the members that need it.

`on_delta(text)` is called with each streamed chunk. `cfg["cancel"]`, when
present, is a threading.Event; adapters stop early once it is set.
"""

from __future__ import annotations

import os
import re
import shlex
import shutil
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

Delta = Callable[[str], None]


@dataclass
class Result:
    text: str
    model: str
    usage: dict = field(default_factory=dict)  # {"input": int, "output": int}


class ReviewError(RuntimeError):
    """A member could not produce a usable reply."""


def _cancelled(cfg: dict) -> bool:
    ev = cfg.get("cancel")
    return bool(ev and ev.is_set())


def call_anthropic(cfg: dict, system: str, user: str, on_delta: Delta) -> Result:
    import anthropic

    client = anthropic.Anthropic()  # ANTHROPIC_API_KEY or an `ant auth login` profile
    try:
        # The fallback beta re-runs the request on another model if a safety
        # classifier declines, instead of returning an empty reply.
        with client.beta.messages.stream(
            model=cfg["model"],
            max_tokens=cfg.get("max_tokens", 64000),
            thinking={"type": "adaptive"},
            output_config={"effort": cfg.get("effort", "high")},
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",
            system=system,
            messages=[{"role": "user", "content": user}],
        ) as stream:
            for text in stream.text_stream:
                if _cancelled(cfg):
                    raise ReviewError("已取消")
                on_delta(text)
            msg = stream.get_final_message()
    except anthropic.AuthenticationError as e:
        raise ReviewError(f"Anthropic 认证失败: {e.message}") from e
    except anthropic.NotFoundError as e:
        raise ReviewError(f"Anthropic 模型不存在: {cfg['model']}") from e
    except anthropic.RateLimitError as e:
        raise ReviewError("Anthropic 限流，重试后仍失败") from e
    except anthropic.APIStatusError as e:
        raise ReviewError(f"Anthropic API 错误 {e.status_code}: {e.message}") from e
    except anthropic.APIConnectionError as e:
        raise ReviewError(f"Anthropic 网络错误: {e}") from e

    if msg.stop_reason == "refusal":
        raise ReviewError("Anthropic 拒绝了请求（含回退模型）")
    text = "".join(b.text for b in msg.content if b.type == "text")
    if msg.stop_reason == "max_tokens":
        text += "\n\n> [回复被 max_tokens 截断]"
    return Result(text, msg.model, {"input": msg.usage.input_tokens, "output": msg.usage.output_tokens})


def call_openai(cfg: dict, system: str, user: str, on_delta: Delta) -> Result:
    import openai

    client = openai.OpenAI(
        api_key=os.environ.get(cfg.get("api_key_env", "OPENAI_API_KEY")),
        base_url=cfg.get("base_url"),
    )
    parts: list[str] = []
    usage: dict = {}
    try:
        if cfg.get("api", "responses") == "chat":
            # OpenAI-compatible endpoints (DeepSeek etc.)
            stream = client.chat.completions.create(
                model=cfg["model"],
                messages=[{"role": "system", "content": system}, {"role": "user", "content": user}],
                stream=True,
                stream_options={"include_usage": True},
            )
            for chunk in stream:
                if _cancelled(cfg):
                    raise ReviewError("已取消")
                if chunk.choices and chunk.choices[0].delta.content:
                    parts.append(chunk.choices[0].delta.content)
                    on_delta(parts[-1])
                if chunk.usage:
                    usage = {"input": chunk.usage.prompt_tokens, "output": chunk.usage.completion_tokens}
        else:
            stream = client.responses.create(model=cfg["model"], instructions=system, input=user, stream=True)
            for event in stream:
                if _cancelled(cfg):
                    raise ReviewError("已取消")
                if event.type == "response.output_text.delta":
                    parts.append(event.delta)
                    on_delta(event.delta)
                elif event.type == "response.completed" and event.response.usage:
                    u = event.response.usage
                    usage = {"input": u.input_tokens, "output": u.output_tokens}
    except openai.APIError as e:
        raise ReviewError(f"OpenAI 接口错误: {e}") from e
    return Result("".join(parts), cfg["model"], usage)


def call_gemini(cfg: dict, system: str, user: str, on_delta: Delta) -> Result:
    from google import genai
    from google.genai import types

    client = genai.Client(api_key=os.environ.get(cfg.get("api_key_env", "GEMINI_API_KEY")))
    parts: list[str] = []
    usage: dict = {}
    try:
        for chunk in client.models.generate_content_stream(
            model=cfg["model"],
            contents=user,
            config=types.GenerateContentConfig(system_instruction=system),
        ):
            if _cancelled(cfg):
                raise ReviewError("已取消")
            if chunk.text:
                parts.append(chunk.text)
                on_delta(chunk.text)
            um = chunk.usage_metadata
            if um and um.prompt_token_count:
                usage = {"input": um.prompt_token_count, "output": um.candidates_token_count or 0}
    except ReviewError:
        raise
    except Exception as e:  # google-genai raises several unrelated error types
        raise ReviewError(f"Gemini 接口错误: {e}") from e
    return Result("".join(parts), cfg["model"], usage)


def call_cli(cfg: dict, system: str, user: str, on_delta: Delta) -> Result:
    """Shell out to a vendor's CLI agent, which signs in with a subscription
    instead of an API key. The whole prompt goes in on stdin, or, with
    cfg["prompt"] = "arg", as the last argument with stdin closed (for CLIs
    such as Antigravity's `agy -p` that take the prompt as a flag value).

    The prompt contains other models' messages, and CLI agents can use tools,
    so the process runs in an empty directory unless cfg["cwd"] says otherwise.
    """
    argv = shlex.split(cfg["command"])
    # On Windows, npm-installed CLIs are .cmd shims that Popen only finds by full path.
    argv[0] = shutil.which(argv[0]) or argv[0]
    cwd = cfg.get("cwd") or tempfile.mkdtemp(prefix="room-cli-")
    prompt = f"{system}\n\n{user}"
    as_arg = cfg.get("prompt") == "arg"
    if as_arg:
        # A .cmd/.bat shim runs through cmd.exe, which would interpret & | % in
        # the prompt, and the prompt carries other models' text.
        if argv[0].lower().endswith((".cmd", ".bat")):
            raise ReviewError(f"{argv[0]} 是批处理脚本，不能把提示词作为参数传入；请在 command 里写 .exe 的完整路径")
        if os.name == "nt" and len(prompt) > 30000:
            raise ReviewError(f"提示词 {len(prompt)} 字符，超过 Windows 命令行长度上限；请减少 context_files 或新开群聊")
        argv.append(prompt)
    try:
        p = subprocess.Popen(argv, stdin=subprocess.DEVNULL if as_arg else subprocess.PIPE, stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, text=True, cwd=cwd,
                             encoding="utf-8", errors="replace")  # not the Windows code page
    except FileNotFoundError as e:
        raise ReviewError(f"找不到命令 {argv[0]}，请先安装并登录") from e

    timed_out = threading.Event()

    def watchdog():
        deadline = time.monotonic() + cfg.get("timeout", 1800)
        while p.poll() is None:
            if time.monotonic() > deadline:
                timed_out.set()
            if timed_out.is_set() or _cancelled(cfg):
                p.kill()
                return
            time.sleep(0.2)

    threading.Thread(target=watchdog, daemon=True).start()
    err: list[str] = []
    threading.Thread(target=lambda: err.append(p.stderr.read()), daemon=True).start()
    if not as_arg:
        try:
            p.stdin.write(prompt)
            p.stdin.close()
        except BrokenPipeError:
            pass
    parts: list[str] = []
    for line in p.stdout:
        parts.append(line)
        on_delta(line)
    p.wait()
    if timed_out.is_set():
        raise ReviewError(f"{argv[0]} 超时")
    if _cancelled(cfg):
        raise ReviewError("已取消")
    if p.returncode != 0:
        raise ReviewError(f"{argv[0]} 退出码 {p.returncode}: {''.join(err).strip()[-500:]}")
    if not "".join(parts).strip():
        raise ReviewError(f"{argv[0]} 没有输出任何内容（可能是额度用尽或未登录）: {''.join(err).strip()[-500:]}")
    return Result("".join(parts), cfg.get("model") or Path(argv[0]).stem)


def call_mock(cfg: dict, system: str, user: str, on_delta: Delta) -> Result:
    """Offline stand-in for testing the pipeline without spending money.

    Options: mention (member to @), done_after (own turns before [DONE]),
    always (fixed reply), script (list of replies, one per own turn),
    minutes (fixed minutes text), fail (raise), delay (seconds per chunk).
    """
    if cfg.get("fail"):
        raise ReviewError("mock 故障")
    name = cfg["name"]
    turns = len(re.findall(rf"^\[evt_\d+\] {re.escape(name)}:", user, flags=re.M))
    if cfg.get("always") is not None:
        text = cfg["always"]
    elif "<instruction>" in user and "纪要" in user.split("<instruction>")[-1]:
        text = cfg.get("minutes") or ("## 已达成共识\n- (mock) 无\n## 尚存在分歧\n- (mock) 无\n## 已核实事实\n- 无\n"
                "## 待核实事实\n- 无\n## 需要人类决定的事项\n- (mock) 无\n## 下一步行动\n- 无")
    elif turns < len(cfg.get("script", [])):
        text = cfg["script"][turns]
    else:
        text = f"[mock:{name}] 第 {turns + 1} 次发言，读到 {len(user)} 字符的上下文。"
        if cfg.get("mention"):
            text += f" @{cfg['mention']} 你怎么看？"
        if turns + 1 >= cfg.get("done_after", 2):
            text += " [DONE]"
    for i in range(0, len(text), 12):
        if _cancelled(cfg):
            raise ReviewError("已取消")
        on_delta(text[i:i + 12])
        time.sleep(cfg.get("delay", 0))
    return Result(text, "mock", {"input": len(user) // 3, "output": len(text) // 3})


ADAPTERS = {
    "anthropic": call_anthropic,
    "openai": call_openai,
    "gemini": call_gemini,
    "cli": call_cli,
    "mock": call_mock,
}


def call(cfg: dict, system: str, user: str, on_delta: Delta | None = None) -> Result:
    try:
        result = ADAPTERS[cfg["kind"]](cfg, system, user, on_delta or (lambda _t: None))
    except ReviewError:
        raise
    except ImportError as e:
        raise ReviewError(f"缺少 SDK（{e.name}），请先 pip install -r requirements.txt") from e
    except Exception as e:  # missing key, bad config: report per member, keep the others running
        raise ReviewError(f"{type(e).__name__}: {e}") from e
    if not result.text.strip():
        raise ReviewError(f"{cfg['name']} 返回了空内容")
    return result

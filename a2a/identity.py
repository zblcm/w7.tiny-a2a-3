"""本机端点, 调用方身份和收件人信封."""

from dataclasses import dataclass
import json
import os
from pathlib import Path
import re

HARNESSES = ("agy", "codex")


class IdentityError(ValueError):
    """端点或选择器不合法."""


def check_handle(value: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[^@/:\s\x00-\x1f\x7f]+", value):
        raise IdentityError(f"名字或组名无效: {value!r}")
    if value in ("self", "twin"):
        raise IdentityError(f"{value} 是保留选择器")
    return value


@dataclass(frozen=True, order=True)
class Endpoint:
    harness: str
    thread_id: str

    def __post_init__(self):
        if self.harness not in HARNESSES:
            raise IdentityError(f"未知宿主: {self.harness!r}")
        tid = self.thread_id
        if (not isinstance(tid, str) or tid in (".", "..")
                or not re.fullmatch(r"[^@/:\s\x00-\x1f\x7f]+", tid)):
            raise IdentityError(f"会话 ID 无效: {tid!r}")

    def __str__(self):
        return f"{self.harness}:{self.thread_id}"

    @classmethod
    def parse(cls, text: str):
        if not isinstance(text, str) or ":" not in text:
            raise IdentityError("端点格式应为 <harness>:<thread_id>")
        return cls(*text.split(":", 1))


def current_endpoint(env=None) -> Endpoint | None:
    env = os.environ if env is None else env
    codex = env.get("CODEX_THREAD_ID")
    agy = env.get("ANTIGRAVITY_CONVERSATION_ID")
    if codex and agy:
        raise IdentityError("同时检测到 Codex 和 AGY 身份, 请用 --as 指定调用方")
    if codex:
        return Endpoint("codex", codex)
    return Endpoint("agy", agy) if agy else None


def default_state_dir() -> Path:
    root = os.getenv("XDG_STATE_HOME") or Path.home() / ".local/state"
    return Path(os.getenv("A2A_STATE_DIR") or Path(root) / "tiny-a2a-3").expanduser()


def default_socket_path(state_dir: Path | None = None) -> Path:
    return Path(os.getenv("A2A_SOCKET") or (state_dir or default_state_dir()) / "a2a.sock").expanduser()


def format_envelope(body, *, sender, name, twin, recipient, to, cc, alarm=None):
    # 同一批消息共享收件人列表, 只有真正的伙伴能收到 twin 标志.
    header = {"from": sender, "to": to}
    if name:
        header["fromName"] = name
    if recipient == twin:
        header["twin"] = True
    if cc:
        header["cc"] = cc
    if alarm is not None:
        header["alarm"] = alarm
    return f"[a2a]\n{json.dumps(header, ensure_ascii=False)}\n\n{body}"

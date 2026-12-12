"""按请求加载 TOML. [models] 为 AGY 到 Codex 的一一映射, 两张 effort 表分别配置."""

from dataclasses import dataclass
import os
from pathlib import Path
import tomllib

_DEFAULTS = {
    "models": {
        "gemini-4-carbon": "gpt-6.3-astra",
        "gemini-4-neon": "gpt-6.2-sol",
        "gemini-4-hydrogen": "gpt-6.1-terra",
    },
    "agy_to_codex": {"low": "low", "medium": "medium", "high": "high"},
    "codex_to_agy": {
        "low": "low", "medium": "medium", "high": "high", "xhigh": "high",
        "max": "high", "ultra": "high", "persistent": "high",
    },
}


def default_config_path() -> Path:
    root = os.getenv("XDG_CONFIG_HOME") or Path.home() / ".config"
    return Path(os.getenv("A2A_CONFIG") or Path(root) / "tiny-a2a-3/config.toml").expanduser()


@dataclass(frozen=True)
class PairingConfig:
    models: dict[str, str]
    agy_to_codex: dict[str, str]
    codex_to_agy: dict[str, str]

    @classmethod
    def load(cls, path=None):
        path = Path(path) if path is not None else default_config_path()
        try:
            with path.open("rb") as stream:
                config = tomllib.load(stream)
        except FileNotFoundError:
            config = {}
        if extra := config.keys() - _DEFAULTS.keys():
            raise ValueError(f"未知配置项: {sorted(extra)}")
        # 每段整体替换. 空表可用于禁用自动映射.
        tables = {key: config.get(key, default.copy()) for key, default in _DEFAULTS.items()}
        for key, table in tables.items():
            if not isinstance(table, dict) or any(
                not isinstance(v, str) or not v.strip() or not k.strip() for k, v in table.items()
            ):
                raise ValueError(f"[{key}] 必须是非空字符串之间的映射, 含点的模型名请加引号")
        if len(set(tables["models"].values())) != len(tables["models"]):
            raise ValueError("[models] 反向映射存在重复模型")
        return cls(**tables)

    def infer(self, source, model, effort, *, explicit_effort=None):
        models = self.models if source == "agy" else {v: k for k, v in self.models.items()}
        if model not in models:
            raise ValueError(f"调用方模型 {model!r} 没有配对规则, 请显式传 --model")
        if explicit_effort is not None or effort is None:
            return models[model], explicit_effort
        mapping = self.agy_to_codex if source == "agy" else self.codex_to_agy
        if effort not in mapping:
            raise ValueError(f"调用方 effort {effort!r} 没有配对规则, 请显式传 --effort")
        return models[model], mapping[effort]

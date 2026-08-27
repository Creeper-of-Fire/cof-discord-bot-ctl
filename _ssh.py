#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""SSH + deploy.env 加载共享工具。

被 discordctl.py 各子命令和 _deploy.py 共用：
- `load_env(path)`: 解析 `KEY=VALUE` 格式的 deploy.env
- `require_ssh_target(cfg)`: 校验 4 个 SSH 字段，从 cfg 拼出 `user@host`
- `ssh_run(target, key, command, ...)`: 简单 SSH 命令调用 wrapper
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path


def err(text: str) -> None:
    print(f"[red]{text}[/red]", file=sys.stderr, flush=True)


def die(text: str, code: int = 1) -> None:
    err(f"❌ {text}")
    sys.exit(code)


def load_env(path: Path) -> dict[str, str]:
    """加载 KEY=VALUE 格式的 env 文件。

    跟原 _shared/scripts/deploy.py 的实现一致——解析 deploy.env 用，不依赖 dotenv。
    """
    if not path.exists():
        die(f"无法读取 '{path}' 文件。请确保它存在且格式正确。")
    cfg: dict[str, str] = {}
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if "=" not in line:
            continue
        key, _, value = line.partition("=")
        cfg[key.strip()] = value.strip()
    return cfg


def require_ssh_target(cfg: dict[str, str]) -> tuple[str, str]:
    """校验 SSH 字段，返回 `(ssh_user, ssh_key_path)` 和 ssh_target 拼好。

    Returns:
        (ssh_target, ssh_key_path)：分别给 scp / ssh -i 用。
    """
    ssh_host = cfg.get("SSH_HOST", "")
    ssh_user = cfg.get("SSH_USER", "")
    ssh_key_path = cfg.get("SSH_PRIVATE_KEY_PATH", "")
    if not (ssh_host and ssh_user and ssh_key_path):
        die("deploy.env 缺少 SSH_HOST / SSH_USER / SSH_PRIVATE_KEY_PATH 配置。")
    return f"{ssh_user}@{ssh_host}", ssh_key_path


def ssh_run(
    target: str,
    key_path: str,
    command: str,
    *,
    check: bool = True,
    capture: bool = False,
) -> subprocess.CompletedProcess:
    """通过 SSH 在远程执行一条 shell 命令。

    Args:
        target: `user@host` 形式的 SSH target。
        key_path: SSH 私钥路径。
        command: 要在远程执行的 shell 命令字符串。
        check: True 时非零退出码 sys.exit(1)。
        capture: True 时返回 CompletedProcess（stdout/stderr 都在 result 里）；
            False 时直接打印远程输出（流式透传），返回 CompletedProcess 但 stdout/stderr 为 None。
    """
    cmd = ["ssh", "-T", "-i", key_path, target, command]
    if capture:
        return subprocess.run(cmd, check=check, capture_output=True, text=True, encoding="utf-8", errors="replace")
    print(f"   [grey50]$ ssh -i <key> {target} {command}[/grey50]")
    return subprocess.run(cmd, check=check)
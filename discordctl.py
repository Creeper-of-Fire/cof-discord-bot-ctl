#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""discordctl — Discord bot ops CLI。

子命令（需要 cwd 是 bot 仓库根）：
- deploy [--follow]   部署 bot（zip + SCP + 远程 build/up）
- restart             重启容器（docker restart <container>）
- logs [--tail N]     查看容器日志（docker logs）
- status              查看容器状态（docker ps）

约定：
- 从 cwd 加载 `deploy.env`，5 个字段原样读
- 适用三个 bot：`role_bot` / `news_bot` / `odysseia_ticket_bot`

调用姿势：

    cd <bot_repo> && python ../cof-discord-bot-ctl/discordctl.py <cmd>
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
from pathlib import Path

# 把本脚本所在目录加进 sys.path，让 `_deploy` / `_ssh` / `_remote_deploy` 能直接 import。
# 不用 package 是故意的（用户偏好：no __init__.py、独立项目）。
_THIS_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(_THIS_DIR))

from _deploy import main as deploy_main          # noqa: E402
from _ssh import die, load_env, require_ssh_target, ssh_run  # noqa: E402


# --- 子命令实现 ---


def cmd_deploy(args: argparse.Namespace) -> int:
    """deploy 子命令：委托给 _deploy.main()，自动塞 _remote_deploy.py 进 zip。"""
    return deploy_main(
        project_root=Path.cwd(),
        extra_files=[_THIS_DIR / "_remote_deploy.py"],
        follow=args.follow,
    )


def cmd_restart(args: argparse.Namespace) -> int:
    """restart 子命令：远程 `docker restart <container>`。"""
    cfg = load_env(Path("deploy.env"))
    target, key = require_ssh_target(cfg)
    container = cfg.get("DEPLOY_DOCKER_CONTAINER_NAME", "")
    if not container:
        die("deploy.env 缺少 DEPLOY_DOCKER_CONTAINER_NAME 配置。")
    print(f"🔄 正在重启容器 {container} ({target})...")
    ssh_run(target, key, f"docker restart {container}")
    print(f"✅ 容器 {container} 已重启。")
    return 0


def cmd_logs(args: argparse.Namespace) -> int:
    """logs 子命令：远程 `docker logs [-f | --tail N] <container>`。

    默认行为是 `-f` 实时跟踪（Ctrl+C 退出）；
    加 `--tail N` 时变成一次性输出最后 N 行后退出。
    """
    cfg = load_env(Path("deploy.env"))
    target, key = require_ssh_target(cfg)
    container = cfg.get("DEPLOY_DOCKER_CONTAINER_NAME", "")
    if not container:
        die("deploy.env 缺少 DEPLOY_DOCKER_CONTAINER_NAME 配置。")
    if args.tail is not None:
        remote_cmd = f"docker logs --tail {args.tail} {container}"
        print(f"📋 拉取容器 {container} 最后 {args.tail} 行日志...")
        ssh_run(target, key, remote_cmd, check=False)
    else:
        remote_cmd = f"docker logs -f {container}"
        print(f"📋 正在实时跟踪容器 {container} 日志（Ctrl+C 退出）...")
        try:
            ssh_run(target, key, remote_cmd, check=False)
        except KeyboardInterrupt:
            print("\n⏹️  退出日志跟踪。")
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    """status 子命令：远程 `docker ps --filter name=<container>`。"""
    cfg = load_env(Path("deploy.env"))
    target, key = require_ssh_target(cfg)
    container = cfg.get("DEPLOY_DOCKER_CONTAINER_NAME", "")
    if not container:
        die("deploy.env 缺少 DEPLOY_DOCKER_CONTAINER_NAME 配置。")
    # `^name$` 精确匹配，避免子串误中（比如 `foo` 匹配到 `foobar`）
    remote_cmd = (
        f"docker ps -a --filter name=^{container}$ "
        "--format 'table {{.Names}}\\t{{.Status}}\\t{{.Image}}\\t{{.Ports}}'"
    )
    print(f"ℹ️  容器 {container} 状态（{target}）：")
    result = ssh_run(target, key, remote_cmd, check=False, capture=True)
    if result.stdout:
        print(result.stdout)
    if result.returncode != 0:
        print(f"❌ 远程 docker ps 失败（exit={result.returncode}）。", file=sys.stderr)
        return result.returncode
    return 0


def cmd_shell(args: argparse.Namespace) -> int:
    """shell 子命令：远程开交互 SSH shell（替代老 connect_*.ps1）。

    用 `-tt`（双重 -t）强制 SSH 分配 pseudo-terminal——
    手动跑时 stdin 是 PowerShell console tty（自然分配 pty）；
    脚本/CI 等 stdin 是管道时也能强制分配 pty，让 vim/less/top 等交互命令可用。

    设置 `TERM=dumb` 传给 ssh 子进程，ssh 转发到远端 shell——
    远端 bash 看到 `TERM=dumb` 不发 xterm window-title OSC 序列
    （PyCharm "模拟终端" 会把这些序列当成控制命令显示成乱码）。
    不影响其他子命令（deploy / restart / logs / status 不设 TERM）。

    subprocess.call 不重定向 I/O，让 ssh 直接接管当前 tty。
    """
    cfg = load_env(Path("deploy.env"))
    target, key = require_ssh_target(cfg)
    print(f"🔌 连接到 {target}...")
    # subprocess.call 不重定向 I/O，让 ssh 接管当前 tty。
    # -tt 强制分配 pty，即使 stdin 不是 tty（CI / 管道场景也能用）。
    env = os.environ.copy()
    env["TERM"] = "dumb"
    return subprocess.call(["ssh", "-tt", "-i", key, target], env=env)


# --- argparse ---


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="discordctl",
        description=(
            "Discord bot ops CLI。需要在 bot 仓库根目录运行（cwd 加载 deploy.env）。\n"
            "适用 role_bot / news_bot / odysseia_ticket_bot 三个仓库。"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    sub = parser.add_subparsers(dest="command", required=True, metavar="<cmd>")

    # deploy
    p_deploy = sub.add_parser(
        "deploy",
        help="部署 bot（zip + SCP + 远程 build/up）",
        description="打 zip（含 _remote_deploy.py）→ SCP 到远程 → 远程 build/up。",
    )
    p_deploy.add_argument(
        "--follow",
        action="store_true",
        help="部署完后实时跟踪容器日志（Ctrl+C 退出）",
    )
    p_deploy.set_defaults(func=cmd_deploy)

    # restart
    sub.add_parser(
        "restart",
        help="重启容器（docker restart）",
        description="远程执行 `docker restart <container>`。",
    ).set_defaults(func=cmd_restart)

    # logs
    p_logs = sub.add_parser(
        "logs",
        help="查看容器日志（docker logs）",
        description="默认实时跟踪（Ctrl+C 退出）；加 --tail N 时只拉最后 N 行。",
    )
    p_logs.add_argument(
        "--tail",
        type=int,
        default=None,
        metavar="N",
        help="只显示最后 N 行（默认实时跟踪）",
    )
    p_logs.set_defaults(func=cmd_logs)

    # status
    sub.add_parser(
        "status",
        help="查看容器状态（docker ps）",
        description="远程执行 `docker ps --filter name=<container>`。",
    ).set_defaults(func=cmd_status)

    # shell（替代老 connect_*.ps1）
    sub.add_parser(
        "shell",
        help="远程开交互 SSH shell（替代老 connect_*.ps1）",
        description=(
            "读 deploy.env 后直接 `ssh user@host -i key`，开交互 shell。\n"
            "Ctrl+D 退出。"
        ),
    ).set_defaults(func=cmd_shell)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except KeyboardInterrupt:
        print("\n⏹️  中断。", file=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.exit(main())
#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""deploy 子命令实现（被 discordctl.py 调用）。

行为对齐原 _shared/scripts/deploy.py：
- 5 个 deploy.env 字段直接读
- 7z 打 zip（保留 UTF-8 文件名）
- SCP 传到远程 ~/，远程 bash 解压 → build → remote_deploy → up -d → prune → cleanup
- 总是跑 `_remote_deploy.py`（容器内 alembic 自动发现——没 alembic 就 skip）

跟原版差异：
- 去掉 `parse_args()`（CLI 在 discordctl.py 里）
- 去掉 `run_remote_deploy` 开关（_remote_deploy.py 自身 idempotent，开关冗余）
- `main()` 接受参数：`project_root` / `deploy_env_path` / `extra_files` / `follow`
- `package_project()` 接受 `extra_files`——把不在 root 下的文件塞进 zip
  （用于塞 `_remote_deploy.py`）

由 discordctl.py 调度，不直接运行。
"""

from __future__ import annotations

import shlex
import shutil
import subprocess
import sys
from datetime import datetime
from pathlib import Path

from rich.console import Console


# 默认排除模式（跟原 _shared/scripts/deploy.py 完全一致——三个 bot 通用）。
#
# - `data/`: 运行时数据目录（db / json / toml）。三个 bot 的容器都用 docker
#   命名卷映射到 `/app/data`，不依赖宿主机 `~/.../data/`——deploy 不应
#   覆盖它（早期部署可能由不同用户创建，权限不一致会导致解压失败）。
#   bot 端用 `/下载` `/上传` 等指令改的是命名卷里的副本。
DEFAULT_EXCLUDE_PATTERNS: set[str] = {
    "*.pyc", "__pycache__", ".gitignore",
    "*.db", "deploy.env",
    "deploy.py",                          # 本地 deploy 脚本，不打包
    "data/",                              # runtime data（仅顶层，不影响 shared/data/）
    ".venv", ".git", ".idea",             # 顶层目录
    "*.zip", "*.log", "*.tmp",
}

# 7z 可执行文件查找顺序（Windows 优先，因为本地 deploy 环境都是 Windows）。
# Linux/macOS fork 用户在 PATH 里装 7z 也走得到。
_SEVEN_ZIP_CANDIDATES = [
    r"C:\Program Files\7-Zip\7z.exe",
    r"C:\Program Files (x86)\7-Zip\7z.exe",
    "7z.exe",
    "7z",
]

# force_terminal=True：让 rich 强制 ANSI 颜色输出，不依赖 sys.stdout.isatty()。
# PyCharm "模拟终端" 模式下 Python 的 stdout 可能被重定向导致 isatty() 返回 False，
# 默认 auto-detect 会让 rich 输出 plain text（markup 标签当字面显示）。
# 强制 tty 模式后 PyCharm 模拟终端会正确解析 ANSI 颜色序列。
_CONSOLE = Console(highlight=False, force_terminal=True)
_ERR_CONSOLE = Console(stderr=True, highlight=False, force_terminal=True)


# --- 输出辅助 ---


def info(text: str) -> None:
    _CONSOLE.print(f"[cyan]{text}[/cyan]")


def warn(text: str) -> None:
    _CONSOLE.print(f"[yellow]{text}[/yellow]")


def ok(text: str) -> None:
    _CONSOLE.print(f"[green]{text}[/green]")


def err(text: str) -> None:
    _ERR_CONSOLE.print(f"[red]{text}[/red]")


def die(text: str, code: int = 1) -> None:
    err(f"❌ {text}")
    sys.exit(code)


# --- 1. 加载配置 ---


def load_env(path: Path) -> dict[str, str]:
    """加载 KEY=VALUE 格式的 env 文件。"""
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


# --- 2. 本地文件检查 ---


def check_local(ssh_key_path: str, compose_path: Path) -> None:
    """检查本地必需文件（SSH 私钥 + docker-compose.yml）。"""
    info("🔍 正在检查本地SSH私钥和Docker Compose文件...")
    if not Path(ssh_key_path).exists():
        die(
            f"SSH 私钥文件未在 '{ssh_key_path}' 找到。\n"
            "   请检查 deploy.env 中的 SSH_PRIVATE_KEY_PATH 配置。"
        )
    if not compose_path.exists():
        die(f"必需的 'docker-compose.yml' 文件不存在于当前目录：{compose_path}")
    ok("✅ 本地文件检查通过。")


# --- 3. 打包 ---


def _is_excluded(rel_path: str, exclude_patterns: set[str]) -> bool:
    """检查相对路径（posix 风格，用 `/`）是否匹配任一排除模式。

    - 顶层目录（data/、.venv、.git、.idea）只匹配**第一段**，避免把 `shared/data/` 这种
      代码路径误杀——`Path("data").match("data/") == True` 会让 `shared/data/x.py`
      也被排除，导致运行时 `ModuleNotFoundError: No module named 'shared.data'`。
    - 文件 glob（*.pyc、deploy.py 等）匹配任意段。
    - 之所以 Python 端决定 exclude，而不是 7z `-xr!` 模式：实测 7z 的 `-xr!data`
      会全局匹配 `shared/data/` 等嵌套同名目录，没法限定顶层。Python 端按段匹配
      行为确定。
    """
    # 顶层目录模式——只对第一段做 match
    top_level_patterns = {"data/", ".venv", ".git", ".idea"}
    first_part = rel_path.split("/", 1)[0]
    for pat in top_level_patterns & exclude_patterns:
        if Path(first_part).match(pat):
            return True

    # 文件/glob 模式——匹配任意段和文件名
    parts = rel_path.split("/")
    name = parts[-1]
    for part in parts + [name]:
        for pat in exclude_patterns - top_level_patterns:
            if part == pat or Path(part).match(pat):
                return True
    return False


def _find_seven_zip() -> str:
    """查找 7z 可执行文件路径。找不到就 die。"""
    for cand in _SEVEN_ZIP_CANDIDATES:
        p = Path(cand)
        if p.is_absolute() and p.exists():
            return str(p)
        found = shutil.which(cand)
        if found:
            return found
    die(
        "❌ 找不到 7-Zip（7z.exe）。\n"
        "deploy 用 7z 打 zip 是为了**正确处理 UTF-8 文件名**——Python 的 zipfile "
        "在某些 Windows locale 下会把中文路径写成 MBCS，导致 Linux 端 unzip "
        "解压后文件名乱码（实测：`荣誉系统使用手册.md` 被解压成 mojibake）。\n"
        "   → 安装 7-Zip for Windows：https://www.7-zip.org/\n"
        "   → 或确保 `7z.exe` 在 PATH 中。\n"
        "   → 不做 Python zipfile 兜底是故意的：它会踩同样的 UTF-8 坑。"
    )
    raise RuntimeError("unreachable")  # die() 已 sys.exit


def package_project(
    root: Path,
    exclude_patterns: set[str],
    zip_prefix: str,
    extra_files: list[Path] | None = None,
) -> Path:
    """打包本地项目到 zip：用 Python 做 exclude，把文件列表显式喂给 7z。

    为什么不用 7z 的 `-xr!` exclude：
    7z 的 `-xr!data` 会全局匹配所有名为 `data` 的目录（包括 `shared/data/` 这种
    关键代码路径），没有"只顶层"的语义。所以排除逻辑由 Python 端按段匹配（确定），
    7z 只负责压缩——通过把每个要保留的文件路径显式传给 7z。

    为什么用 7z 而不直接用 Python zipfile：
    Python zipfile 在 Windows 某些 locale 下会把中文路径按 MBCS 编码，导致 Linux
    端 unzip 6.00 解码后文件名变 mojibake，曾让 `荣誉系统使用手册.md` 被解读成乱码、
    bot 找不到 doc 文件。7z 实测跨 Windows/Linux 解码稳定。

    Args:
        root: bot 仓库根目录（要打包的根）。
        exclude_patterns: 排除模式集合。
        zip_prefix: zip 文件名前缀。
        extra_files: 额外塞进 zip 的文件（绝对路径），这些文件不在 root 下。
            用 root-relative 路径传给 7z，保证 zip 内部路径干净（不出现
            `/abs/path/file` 这种绝对路径前缀，unzip 到 remote_project_dir 后
            才能正确放到对应位置）。

    Returns:
        zip 文件路径。
    """
    info("📦 正在打包本地项目文件（Python 端 exclude + 7z 压缩）...")
    seven_zip = _find_seven_zip()
    timestamp = datetime.now().strftime("%Y%m%d%H%M%S")
    zip_name = f"{zip_prefix}_deploy_{timestamp}.zip"
    zip_path = root / zip_name

    # Python 端决定哪些文件进 zip（exclude 行为确定：顶层 / 任意段 glob）
    files_to_pack: list[str] = []   # 这里存的是 root 内的相对路径（posix 风格）
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(root).as_posix()
        if _is_excluded(rel, exclude_patterns):
            continue
        files_to_pack.append(rel)

    # 额外文件：临时复制到 root 根目录（用 basename），保证 7z 接收 root-relative 路径。
    # 打包完在 finally 里清理临时副本。这样 zip 内部路径干净（unzip 到
    # remote_project_dir 后，_remote_deploy.py 直接落到 /app/_remote_deploy.py）。
    copied_tmp: list[Path] = []
    if extra_files:
        for ef in extra_files:
            ef_abs = ef.resolve()
            if not ef_abs.is_file():
                die(f"extra file 不存在或不是文件: {ef}")
            target = root / ef_abs.name
            if target.exists():
                die(
                    f"root ({root}) 下已存在同名文件 {target.name}，拒绝覆盖。\n"
                    f"   extra file 通常由 ops 工具自带（如 _remote_deploy.py），"
                    f"   跟 bot 仓库冲突是个配置错误。"
                )
            shutil.copy2(ef_abs, target)
            copied_tmp.append(target)
            files_to_pack.append(ef_abs.name)

    if not files_to_pack:
        die(f"打包失败：没有可打包的文件（exclude 后列表为空，请检查 {root} 是否有内容）")

    # 7z a -tzip -mx=9 <archive> <file1> <file2> ...
    # 关键：cwd 必须设到 root，并传**相对路径**——否则 7z 只存 basename,
    # 同名不同目录的文件会撞车（例如 role_bot 下多个 important.py）。
    cmd = [seven_zip, "a", "-tzip", "-mx=9", str(zip_path), *files_to_pack]
    info(f"   $ 7z a -tzip -mx=9 {zip_path.name} <{len(files_to_pack)} files>")
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, cwd=str(root))
        if result.returncode != 0:
            die(
                f"7z 打包失败（exit={result.returncode}）。\n"
                f"--- stdout ---\n{result.stdout}\n"
                f"--- stderr ---\n{result.stderr}"
            )
    finally:
        # 不管 7z 成不成功，都清掉临时副本（避免污染 bot 仓库）
        for p in copied_tmp:
            try:
                p.unlink()
            except FileNotFoundError:
                pass

    ok(f"✅ 项目文件打包成功（{len(files_to_pack)} 个文件 → {zip_path.name}）。")
    return zip_path


# --- 4. 传输 ---


def run(cmd: list[str], *, check: bool = True, **kwargs) -> subprocess.CompletedProcess:
    """统一的 subprocess 调用。check=True 时非零退出码抛出。"""
    _CONSOLE.print(f"   [grey50]$ {' '.join(shlex.quote(c) for c in cmd)}[/grey50]")
    return subprocess.run(cmd, check=check, **kwargs)


def scp(local: Path, remote_target: str, ssh_key_path: str) -> None:
    """SCP 传输 zip 到远程。"""
    info(f"🚀 正在向服务器传输压缩包…")
    try:
        run(["scp", "-i", ssh_key_path, str(local), remote_target])
        ok("✅ 压缩包传输成功。")
    except subprocess.CalledProcessError as exc:
        die(f"传输压缩包失败（exit={exc.returncode}）。请检查SSH连接、权限或路径。")


# --- 5. 远程执行 ---


def build_remote_script(
    remote_project_dir: str,
    remote_zip_path: str,           # 绝对路径（含 remote_base 前缀）
    docker_container_name: str,
) -> str:
    """构造远程 bash 脚本。纯 ascii 开头，绝不带 BOM。

    步骤（固定 6 步，总是跑 `_remote_deploy.py`——它自身 idempotent，
    找不到 alembic.ini 就安静跳过）：
    1. 解压
    2. docker compose build
    3. docker compose run python3 /app/_remote_deploy.py（容器内 alembic）
    4. docker compose up -d --remove-orphans
    5. docker image prune -a -f
    6. cleanup（删 zip + remote_deploy.py）

    `remote_zip_path` 必须是绝对路径，因为 zip 落在 `~/`（home dir）但
    unzip 跑在 `~/<project_dir>/`，用相对名会找不到。
    """
    total = 6
    lines: list[str] = [
        "set -e",
        f'mkdir -p "{remote_project_dir}"',
        f'cd "{remote_project_dir}"',
        "",
        f"echo '--- [Remote] 1/{total} : 解压新文件...'",
        f'unzip -o "{remote_zip_path}" -d .',
        "",
        f"echo '--- [Remote] 2/{total} : 构建 Docker 镜像...'",
        "docker compose build",
        "",
        f"echo '--- [Remote] 3/{total} : 远程部署脚本 (_remote_deploy.py)...'",
        f"docker compose run -T --rm -v $(pwd):/app {docker_container_name} "
        "python3 /app/_remote_deploy.py < /dev/null",
        "",
        f"echo '--- [Remote] 4/{total} : 启动新容器并替换旧容器...'",
        "docker compose up -d --remove-orphans",
        "",
        f"echo '--- [Remote] 5/{total} : 清理无用的 Docker 镜像...'",
        "docker image prune -a -f",
        "",
        f"echo '--- [Remote] 6/{total} : 清理临时文件...'",
        f'rm -f "{remote_zip_path}"',
        "rm -f _remote_deploy.py",
        "",
        "echo '--- [Remote] 部署成功完成！---'",
    ]
    return "\n".join(lines) + "\n"


def ssh_run_script(ssh_target: str, ssh_key_path: str, script: str) -> None:
    """通过 SSH 在远程执行 bash 脚本（关键：通过 bytes 喂入，避免 BOM 泄漏）。"""
    info("🔧 正在连接到服务器并执行部署命令...")
    cmd = ["ssh", "-T", "-i", ssh_key_path, ssh_target, "bash -s"]
    try:
        subprocess.run(
            cmd,
            input=script.encode("utf-8"),
            check=True,
        )
    except subprocess.CalledProcessError as exc:
        die(f"在服务器上执行部署命令时失败（exit={exc.returncode}）。")


def ssh_stream_logs(ssh_target: str, ssh_key_path: str, container_name: str) -> None:
    """实时跟踪远程 Docker 容器日志（Ctrl+C 退出）。"""
    info("📋 正在实时跟踪 Docker 容器日志 (按 Ctrl+C 退出)...")
    try:
        subprocess.run(
            ["ssh", "-i", ssh_key_path, ssh_target, f"docker logs -f {container_name}"],
            check=False,
        )
    except KeyboardInterrupt:
        print()


# --- 入口 ---


def main(
    project_root: Path,
    *,
    deploy_env_path: Path | None = None,
    zip_prefix: str | None = None,
    extra_files: list[Path] | None = None,
    follow: bool = False,
) -> int:
    """deploy 子命令入口。

    Args:
        project_root: bot 仓库根目录（要打包+部署的目录）。
        deploy_env_path: deploy.env 路径（默认 `<project_root>/deploy.env`）。
        zip_prefix: zip 文件名前缀（默认用 project_name 小写）。
        extra_files: 额外塞进 zip 的文件（绝对路径列表）——cof-discord-bot-ctl
            用来塞 `_remote_deploy.py`。
        follow: 部署完后实时跟踪容器日志（Ctrl+C 退出）。

    Returns:
        退出码（0 = 成功）。
    """
    project_root = project_root.resolve()
    env_path = (deploy_env_path or (project_root / "deploy.env")).resolve()
    cfg = load_env(env_path)
    ssh_host = cfg.get("SSH_HOST", "")
    ssh_user = cfg.get("SSH_USER", "")
    ssh_key_path = cfg.get("SSH_PRIVATE_KEY_PATH", "")
    container_name = cfg.get("DEPLOY_DOCKER_CONTAINER_NAME", "")
    project_name = cfg.get("DEPLOY_REMOTE_PROJECT_NAME", "")

    if not (ssh_host and ssh_user and ssh_key_path):
        die(f"deploy.env ({env_path}) 缺少 SSH_HOST / SSH_USER / SSH_PRIVATE_KEY_PATH 配置。")
    if not (container_name and project_name):
        die(f"deploy.env ({env_path}) 缺少 DEPLOY_DOCKER_CONTAINER_NAME / DEPLOY_REMOTE_PROJECT_NAME 配置。")

    remote_base = "/root" if ssh_user == "root" else f"/home/{ssh_user}"
    remote_project_dir = f"{remote_base}/{project_name}"
    info(f"ℹ️  远程项目目录将被设置为: {remote_project_dir}")

    check_local(ssh_key_path, project_root / "docker-compose.yml")
    prefix = zip_prefix or project_name.lower()
    zip_path = package_project(project_root, DEFAULT_EXCLUDE_PATTERNS, prefix, extra_files)

    ssh_target = f"{ssh_user}@{ssh_host}"
    remote_zip_path = f"{remote_base}/{zip_path.name}"
    try:
        scp(zip_path, f"{ssh_target}:{remote_zip_path}", ssh_key_path)
    finally:
        # 任何情况下都清本地 zip
        try:
            zip_path.unlink()
            info(f"🗑️  已删除本地临时压缩包: {zip_path}")
        except FileNotFoundError:
            pass

    script = build_remote_script(
        remote_project_dir=remote_project_dir,
        remote_zip_path=remote_zip_path,    # 绝对路径（zip 在 ~/，unzip 跑在 ~/<project>）
        docker_container_name=container_name,
    )
    ssh_run_script(ssh_target, ssh_key_path, script)
    ok(f"🎉 部署成功完成！{project_name} 已在服务器上更新并启动。")

    if follow:
        ssh_stream_logs(ssh_target, ssh_key_path, container_name)
    else:
        info(f"ℹ️  部署已完成。如需查看日志，运行 `discordctl.py logs`。")

    return 0
# cof-discord-bot-ctl

Discord bot 运维 CLI（creeper-of-fire GitHub username 前缀）。把 deploy / restart /
logs / status / shell 五个动作统一成一个入口，替换三个 bot 仓库里各自重复的
`deploy.py` / `remote_deploy.py` / `connect_*.ps1` / `get_*_log.ps1`。

## 适用 bot

- `role_bot`
- `news_bot`
- `odysseia_ticket_bot`

## 安装

不需要安装。本项目就是一组 Python 脚本，依赖只有：

- Python 3.10+
- `rich`（`_deploy.py` 输出彩色日志用）
- 7-Zip（`7z.exe`，Windows 上需要装；用于打包 UTF-8 文件名）
- 系统 SSH / SCP 客户端（Windows 10+ 自带 OpenSSH）

## 调用姿势

**必须在 bot 仓库根目录运行**——CLI 从 cwd 加载 `deploy.env`：

```bash
cd role_bot
python ../cof-discord-bot-ctl/discordctl.py <cmd>

cd ../news_bot
python ../cof-discord-bot-ctl/discordctl.py <cmd>

cd ../odysseia_ticket_bot
python ../cof-discord-bot-ctl/discordctl.py <cmd>
```

> 也可以加到 PATH 或者建个 symlink/shim，但本质就是"cwd 是 bot 仓库 + 传一个子命令"。

## 子命令

| 子命令 | 说明 | 是否破坏性 |
|--------|------|------------|
| `deploy [--follow]` | 打 zip → SCP → 远程 `docker compose build && up -d` | **是**（重启容器） |
| `restart` | 远程 `docker restart <container>` | **是**（重启容器） |
| `logs [--tail N]` | 远程 `docker logs -f <container>`（默认实时跟踪；`--tail N` 改成一次性输出 N 行） | 否 |
| `status` | 远程 `docker ps --filter name=<container>` | 否 |
| `shell` | 远程开交互 SSH shell（替代老 `connect_*.ps1`）。用 `-tt` 强制分配 pty，支持 vim/less/top 等交互命令 | 否（但你 SSH 进去后可执行任何命令——自己负责） |

`deploy` 内部固定 6 步：解压 → build → `_remote_deploy.py`（容器内 alembic）→ `up -d` → prune → cleanup。
无 alembic 的 bot（news_bot / ticket_bot）会自动 skip 这步。

## `deploy.env` 约定

bot 仓库根目录的 `deploy.env` 是唯一配置源。5 个字段：

```env
SSH_HOST=<server-ip-or-hostname>                # SSH 目标
SSH_USER=<ssh-username>                          # SSH 用户
SSH_PRIVATE_KEY_PATH=<absolute-path-to-key>      # 私钥绝对路径
DEPLOY_DOCKER_CONTAINER_NAME=<container-name>    # docker-compose.yml 里的 container_name
DEPLOY_REMOTE_PROJECT_NAME=<RemoteDirName>       # 远程项目目录名（也是 zip 前缀）
```

**重要约定**：

- `DEPLOY_REMOTE_PROJECT_NAME` 决定 bot 部署到服务器的哪个目录（如 `~/MyBot/`），同时用作 zip 文件名前缀。
- 不读 bot 仓库的 `.env`（那是 Docker 用的 Discord token，ops 工具不需要）。
- 5 个字段名**全部大写**且**保持现状**——别发明新字段。

## 不做的事

- ❌ 不读 `DISCORD_BOT_TOKEN` / `.env` / 任何 Discord 相关 secret（ops 工具只用 SSH + 容器名）
- ❌ 不实现"全局多 bot 状态聚合"（`status all` 之类）——需要时手工跑三次
- ❌ 不做 PyPI 包 / `__init__.py`（独立项目，git 拉下来即用）

## 依赖结构

```
cof-discord-bot-ctl/
├── discordctl.py        # CLI 入口（argparse + 5 个子命令）
├── _deploy.py           # deploy 主逻辑（zip + SCP + 远程脚本）
├── _remote_deploy.py    # 容器内 alembic 脚本（被打进 zip 部署）
├── _ssh.py              # load_env + ssh_run 共享工具
└── README.md            # 本文件
```

`_remote_deploy.py` 是 deploy 流程的一部分（容器内跑 alembic 迁移），**单一真理源**——
放在 ops 项目里而不是 bot 仓库里，三个 bot 共享，将来修改自动同步。

## PyCharm 启动项（**本地使用，不入仓**）

> **⚠️ 注意**：本内容可能没有经过验证，由于项目的初始化是一次性的，请让你的AI代理根据你的实际情况/使用的IDE做修改。

如果你使用的IDE是JetBrains系的，比如PyCharm，可以在三个 bot 仓库的 `.idea/runConfigurations/` 下放 6 个启动项。**手动**复制下面的通用模板到
`.idea/runConfigurations/discordctl_*.xml`，替换 `<NAME>` / `<MODULE>` / `<ARGS>` 占位符即可。

**⚠️ 不入仓**：启动项里你可能加环境变量（含 Discord token / 数据库密码等），
所以建议不要默认 commit。`.idea/` 整个被 `.gitignore` ignore，让启动项只在本地 working tree 生效。
如果你对你的项目有其他想法，那就按照你的想法来。

### 6 个启动项（`<NAME>` / `<ARGS>` 替换）

| 文件名 | `<NAME>` | `<ARGS>` |
|--------|----------|----------|
| `discordctl_deploy.xml` | `discordctl: deploy` | `deploy` |
| `discordctl_restart.xml` | `discordctl: restart` | `restart` |
| `discordctl_logs.xml` | `discordctl: logs (-f)` | `logs` |
| `discordctl_logs_tail.xml` | `discordctl: logs (tail 100)` | `logs --tail 100` |
| `discordctl_status.xml` | `discordctl: status` | `status` |
| `discordctl_shell.xml` | `discordctl: shell` | `shell` |

`<MODULE>` 对应 bot 仓库：role_bot → `role_bot`，news_bot → `NewsBot`，ticket_bot → `OdysseiaTicketBot`。

### 通用 XML 模板

```xml
<?xml version="1.0" encoding="UTF-8"?>
<component name="ProjectRunConfigurationManager">
  <configuration default="false" name="<NAME>" type="PythonConfigurationType" factoryName="Python" nameIsGenerated="false">
    <module name="<MODULE>" />
    <option name="ENV_FILES" value="" />
    <option name="INTERPRETER_OPTIONS" value="" />
    <option name="PARENT_ENVS" value="true" />
    <envs>
      <env name="PYTHONUNBUFFERED" value="1" />
    </envs>
    <option name="SDK_HOME" value="" />
    <option name="WORKING_DIRECTORY" value="$PROJECT_DIR$" />
    <option name="IS_MODULE_SDK" value="true" />
    <option name="ADD_CONTENT_ROOTS" value="true" />
    <option name="ADD_SOURCE_ROOTS" value="true" />
    <EXTENSION ID="PythonCoverageRunConfigurationExtension" runner="coverage.py" />
    <option name="RUN_TOOL" value="" />
    <option name="SCRIPT_NAME" value="$PROJECT_DIR$/../cof-discord-bot-ctl/discordctl.py" />
    <option name="PARAMETERS" value="<ARGS>" />
    <option name="SHOW_COMMAND_LINE" value="false" />
    <option name="EMULATE_TERMINAL" value="false" />
    <option name="MODULE_MODE" value="false" />
    <option name="REDIRECT_INPUT" value="false" />
    <option name="INPUT_FILE" value="" />
    <method v="2" />
  </configuration>
</component>
```

**注意**：模板假设 `cof-discord-bot-ctl/` 是 bot 仓库的**同级目录**——和实际部署布局一致。
如果你的目录布局不一样，修改 `SCRIPT_NAME` 路径。

## 测试

```bash
# 1. CLI 自身能否 import + 显示 help
cd <any bot>
python ../cof-discord-bot-ctl/discordctl.py --help
python ../cof-discord-bot-ctl/discordctl.py deploy --help

# 2. 无破坏性子命令（status 不动容器，只读 docker ps）
python ../cof-discord-bot-ctl/discordctl.py status

# 3. deploy（破坏性，会重启容器！）
python ../cof-discord-bot-ctl/discordctl.py deploy
```
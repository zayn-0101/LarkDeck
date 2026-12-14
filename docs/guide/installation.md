# 安装与升级 LarkDeck

本文面向首次安装、升级、卸载或回滚 LarkDeck 的 Hermes 用户：用最短路径把插件接到官方飞书 / Lark 适配器，并验证到第一张卡片。

## 环境要求

- **Hermes Agent 0.21.1+**，`hermes --version` 能正常输出；已在 0.21.1、0.21.4 和 1.0.3 验证。
- **Hermes 1.0+**：启用同机自带的官方 `feishu` 插件 `2.0.1+`。LarkDeck 的 manifest v2 会声明依赖，让 Feishu 先注册；两个插件都要在 `plugins.enabled` 里。
- **Hermes 0.21.1–0.23.x**：官方 Feishu 仍在 Hermes 内，只需启用 `larkdeck`。
- 官方 `feishu` 平台必须在网关同一进程可用。LarkDeck 是叠加层，官方平台缺失时会打印自检失败并保持纯文本，不会伪装成已接管。
- 一个飞书 / Lark 机器人应用（App ID + App Secret），已开启机器人能力。
- macOS / Linux，或 NAS / 容器；安装需要 `bash` 和 `git`。不需要额外 Python 包，LarkDeck 复用 Hermes 的 Python 环境。

### 准备机器人凭据

推荐用 Hermes 官方向导，它会写入 `~/.hermes/.env` 并配置连接方式：

```bash
hermes gateway setup
```

选择飞书 / Lark，按提示扫码创建或手动输入 App ID 与 App Secret。国际版把 `FEISHU_DOMAIN` 设为 `lark`。生产环境建议同时设置 `FEISHU_ALLOWED_USERS` 白名单。手动创建应用的入口在飞书开放平台或 Lark 开放平台；步骤以 Hermes 官方飞书配置文档为准。

## 安装

`install.sh` 只做四件事：把插件放进 `$HERMES_HOME/plugins/larkdeck`、校验运行文件清单、**检查 `plugins/` 下有没有会遮蔽它的同名目录**、打印下一步。它不会删除或覆盖任何已有目标。

### 路径一：一行脚本

```bash
git clone https://github.com/zayn-0101/LarkDeck.git larkdeck && cd larkdeck && ./install.sh
```

默认是 `--link`（软链到当前仓库，改代码后重启网关生效）。NAS / 容器不想留软链，把末尾换成 `./install.sh --copy`。

### 路径二：手动 git

```bash
git clone https://github.com/zayn-0101/LarkDeck.git larkdeck
cd larkdeck
./install.sh --help          # 查看当前版本支持的参数
./install.sh                 # 开发机：软链（等同 --link）
./install.sh --copy          # NAS / 容器：复制运行文件
```

可用参数只有 `--link`、`--copy`、`--target <dir>`、`--fix-shadow`、`--allow-shadow`、`-h/--help`。自定义 Hermes 目录用 `HERMES_HOME=/path/to/.hermes ./install.sh --copy`。脚本检测到目标已存在时会停下，请你自行处理。

### 路径三：交给 AI Agent

把下面整段发给能操作这台机器的 Agent：

```text
请安装 LarkDeck（Hermes 的飞书卡片插件），遵守以下步骤：
1. 先运行 `hermes --version`，要求版本不低于 0.21.1；再运行 `hermes plugins list` 确认 Hermes 1.0+ 是否已安装并启用官方 `feishu` 插件 2.0.1+。缺少时先停下来告诉我，不要禁用 Feishu。
2. 把仓库克隆到持续保留的目录：`git clone https://github.com/zayn-0101/LarkDeck.git ~/larkdeck`。目录已存在就换一个，不要删除已有目录；软链安装不要放在会被清理的临时目录。
3. `cd ~/larkdeck && ./install.sh`（若上一步换了目录，这里保持一致）。NAS / 容器改用 `./install.sh --copy`；不要加其他参数。
4. 编辑 `~/.hermes/config.yaml`：保留原有内容；Hermes 1.0+ 同时启用 `feishu` 与 `larkdeck`，0.21–0.23 只加 `larkdeck`。改前备份文件。
5. 运行 `hermes gateway restart`。
6. 查看网关日志（通常是 `~/.hermes/logs/agent.log`）里最后一行以 `[larkdeck] 启动自检` 开头的记录；失败就把原文发给我，不要删除 `~/.hermes/plugins/larkdeck`。
7. 汇报：安装模式、插件目录、自检结果；如果开启了 `plugins.stream_reasoning_deltas: true`，也说明。
```

## 启用插件

编辑 `~/.hermes/config.yaml`，把 `larkdeck` 追加进已有列表（不要新建一个 `plugins:` 覆盖原来的）：

```yaml
plugins:
  enabled:
    - feishu
    - larkdeck
  stream_reasoning_deltas: true   # 可选：想看到第 N 轮思考（round）时开启
```

上面的 `feishu` 行只属于 Hermes 1.0+；0.21–0.23 的 Feishu 由 Hermes 内置，删除该行即可。列表里两行都写也不会改变卡片配置路径，LarkDeck 仍读 `plugins.entries.larkdeck.settings.*`。

保存后重启网关：

```bash
hermes gateway restart
```

插件模块不会热重载；不重启就还在跑旧代码。

## 验证

1. 插件目录已就位：

   ```bash
   ls -ld "${HERMES_HOME:-$HOME/.hermes}/plugins/larkdeck"
   ```

   开发机应该是软链，NAS / 容器应该是真实目录。

2. 启动日志有自检通过：

   ```bash
   grep '\[larkdeck\] 启动自检' "${HERMES_HOME:-$HOME/.hermes}/logs/agent.log" | tail -1
   ```

   预期（版本、Hermes 版本与钩子列表随环境变化）：

   ```text
   [larkdeck] 启动自检通过：Hermes 1.0.x · feishu 平台已由 larkdeck 接管 · native 传输 cardkit · 钩子 post_api_request/on_stream_start/on_stream_delta/on_stream_end/pre_tool_call/post_tool_call/pre_gateway_dispatch/on_session_end · /larkdeck 命令已注册 · 插件 v0.7.x @ /path/to/plugins/larkdeck
   ```

   行末的 `插件 v<版本> @ <目录>` 回答「**现在跑的到底是哪一份代码**」—— 排障时先看这一段。

3. 在飞书里私聊机器人 `/larkdeck status`，预期收到自检卡，首行类似：

   ```text
   🃏 larkdeck v<当前版本> · 传输 cardkit
   ```

   默认卡片给出七行运行概览（检测到同名遮蔽目录时顶部多一行 ⚠️）；完整的聚合诊断、能力探测与六条进程级记录用
   `/larkdeck status --detail` 查看。出现 `⚠️` 时按卡片读数处理，详见 [命令](commands.md)。

4. 给机器人发一句“你好”。预期只有一张卡片，回答在原地流式出现；回合结束后面板边框变绿，页脚显示状态、耗时、模型与上下文用量。

自检失败时日志会打 `ERROR`，飞书仍由官方适配器以纯文本工作，不会把消息弄坏。处理见 [故障排查](troubleshooting.md)。

## 升级

先确认安装方式：`ls -ld ~/.hermes/plugins/larkdeck` 是软链就是 `--link`，是目录就是 `--copy`。

```bash
# 软链安装
git -C <仓库目录> pull && hermes gateway restart
```

```bash
# 复制安装：先 git pull，再把旧目录**移出 plugins/**（不是改名留在原地），最后重跑安装
git -C <仓库目录> pull
mkdir -p "${HERMES_HOME:-$HOME/.hermes}/plugin-backups"
mv "${HERMES_HOME:-$HOME/.hermes}/plugins/larkdeck" "${HERMES_HOME:-$HOME/.hermes}/plugin-backups/larkdeck-$(date +%Y%m%d%H%M%S)"
cd <仓库目录> && ./install.sh --copy
hermes gateway restart
```

> ⚠️ **备份必须放到 `plugins/` 之外**。Hermes 会扫描 `~/.hermes/plugins/` 下的每个目录，按插件清单里的 `name`
> 记账：**顶层同名目录互相遮蔽，目录名字典序更大的那个赢**（分类子目录如 `plugins/platforms/<x>` 的键是
> `<分类>/<目录名>`，不参与这条遮蔽）。只要目录名排在 `larkdeck` 之后（`larkdeck.bak-…`、`larkdeck-old` 都是），
> 把旧目录改名留在 `plugins/` 里（例如
> `larkdeck.bak-20261008`）会让**旧版本**继续被加载 —— 升级看起来成功了，实际新代码一行都没跑，而且**默认没有任何自动告警**（`hermes plugins list` 仍会安静地显示生效的那个版本）—— 这次就是要把它变成「装不上就说装不上」。
> `install.sh` 现在会检查这种情况：发现“会赢的同名目录”就拒绝安装（退出码 3），并给出两条出路 ——
> `./install.sh --copy --fix-shadow`（自动把它们搬到 `~/.hermes/plugin-backups/`）或自己 `mv`。

升级不会动 `~/.hermes/config.yaml`。升级后按上面的“验证”再走一遍，并额外做一次 **30 秒自查**：

```bash
# ① 实际加载的是哪一份（版本必须是刚装的那版）
hermes plugins list | grep larkdeck
# ② 插件自己的自检行（行末带版本与目录）
grep '\[larkdeck\] 启动自检' "${HERMES_HOME:-$HOME/.hermes}/logs/agent.log" | tail -1
# ③ 在飞书里发 /larkdeck status：卡片首行的版本必须一致
```

（开了 `HERMES_ENABLE_PROJECT_PLUGINS=1` 时，网关还会先加载 `<工作目录>/.hermes/plugins` 里的同名插件，
它的优先级高于用户插件 —— 那种情况下以**启动自检行**和 `/larkdeck status` 为准，它们来自真正跑起来的进程。）

三条都要在**网关同一环境、同一用户、同一 `HERMES_HOME`** 下执行（装在容器里就在容器里跑）——
换用户或换 `HERMES_HOME` 看到的是另一个插件目录的结论，会得出“没问题”的假象。

## 卸载

```bash
# 1) 从 ~/.hermes/config.yaml 的 plugins.enabled 里删掉 larkdeck
# 2) 把插件目录移出 plugins/（同样别留在原地，否则下次安装会被它遮蔽）
mkdir -p "${HERMES_HOME:-$HOME/.hermes}/plugin-backups"
mv "${HERMES_HOME:-$HOME/.hermes}/plugins/larkdeck" "${HERMES_HOME:-$HOME/.hermes}/plugin-backups/larkdeck-removed-$(date +%Y%m%d%H%M%S)"
hermes gateway restart
```

目录是软链时，`mv` 只移走链接本身，源仓库不受影响。确认不再需要后，自行删除备份即可。LarkDeck 没有改写 Hermes 源码，卸载后不存在注入残留。

## 回滚

按已发布的 tag 回退，再重启网关：

```bash
git -C <仓库目录> fetch --tags
git -C <仓库目录> checkout <tag>
hermes gateway restart
```

复制安装回滚时，checkout 后在仓库目录重跑 `./install.sh --copy`：先把当前目录**移出 `plugins/`**（按“升级”一节：`mkdir -p "${HERMES_HOME:-$HOME/.hermes}/plugin-backups" && mv "${HERMES_HOME:-$HOME/.hermes}/plugins/larkdeck" "${HERMES_HOME:-$HOME/.hermes}/plugin-backups/larkdeck-$(date +%Y%m%d%H%M%S)"`），再重跑安装，最后重启网关。回滚同样不能把旧目录改名留在 `plugins/` 里。回滚只改插件代码；`~/.hermes/config.yaml` 里的 LarkDeck 配置保留，新版本新增的键会被旧版忽略。

## 常见安装错误

| 症状 | 根因 | 修复 | 预防 |
|---|---|---|---|
| `目标已存在：...` | 之前装过，或目标目录 / 软链残留 | 备份后自行移走目标再重跑；脚本不会替你删 | 安装前先 `ls -ld ~/.hermes/plugins/larkdeck` |
| `目标已是软链，指向 ...` | 软链指向另一个仓库副本 | 确认要保留哪一份，自行移除旧软链后重跑 | 一台机器只保留一份安装 |
| `Permission denied` / 无法创建目录 | `$HERMES_HOME` 不属于当前用户，常见于曾用 sudo 安装 | 修正目录属主，或用 `HERMES_HOME` 指向可写目录；不要用 sudo 跑 `install.sh` | 用运行网关的同一个用户安装 |
| `install.sh 的 FILES 清单与仓库实际运行文件不一致` | 仓库多了 / 少了运行模块，或改过 `install.sh` | 用干净 clone 安装；开发者在同步文件清单后重试 | 不要从正在手工改运行文件的目录安装 |
| 启动日志：`没有找到官方 'feishu' 适配器工厂` | 官方 `feishu` 未启用，或未在同一进程注册 | Hermes 1.0+ 把 `feishu` 与 `larkdeck` 都加进 `plugins.enabled` 后重启；0.21–0.23 确认内置 Feishu 没有被禁用 | 升级 Hermes 1.0 时保留官方 Feishu 插件，不要让其他插件抢占 `feishu` |
| Hermes 0.21.4 下插件加载超时、飞书退回纯文本 | 旧版插件与延迟平台加载流程互等 | 升级 LarkDeck 到当前版本并重启网关；不要用 `plugins.load_timeout_seconds: 0` 绕过 | 跟随当前发布版本 |
| 装了插件但回复还是纯文本 | 没重启网关，或 `plugins.enabled` 漏加 `larkdeck` | 补配置后 `hermes gateway restart`；用 `/larkdeck status` 确认已接管 | 每次改启用项后重启并验证 |
| `/larkdeck` 敲了没反应 | 老版 Hermes 没有命令注册接口，或命令是在生成回答期间发的、被排队 | 等回合结束再试；CLI / TUI 里可直接执行。仍不行就看自检卡里的命令注册说明 | 升级 Hermes 与 LarkDeck |
| 配置文件改了但行为没变 | 改的是官方文件，插件进程仍是旧值；启用项和代码升级本来就需要重启 | 在飞书发 `/larkdeck config` 看来源与提示，再 `/larkdeck config reload`；启用项改动重启网关 | 改完先 reload，再确认生效值 |

更多卡片、点击与显示问题见 [故障排查](troubleshooting.md)。

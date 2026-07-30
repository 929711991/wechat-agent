# 微信个人智能回复助手

这是一个运行在 Windows 本机的个人微信消息监听与智能回复项目。项目通过
`wxauto4` 操作微信桌面客户端，通过本地 Ollama 模型 `qwen3.5:4b`
分析消息并生成回复，使用 SQLite 保存消息、任务状态和监听检查点。

> 本项目使用个人微信桌面界面自动化，不是微信官方机器人，也不是官方消息
> 回调接口。它能尽量减少漏取和重复回复，但无法提供服务器 API 级别的
> 100% 消息送达保证。

## 主要功能

- 只监听 `contacts.yaml` 白名单中的联系人或群聊
- 支持自动回复、生成草稿、群聊触发和禁用四种联系人模式
- 优先处理未读会话，并定期检查已监听会话
- 持久化保存每个会话的监听检查点，重启后继续衔接
- 单个联系人读取失败不会阻塞其他联系人
- 会话列表暂时为空时只等待重试，不反复重建微信自动化对象
- 连续短消息合并后统一分析，避免逐条机械回复
- 使用本地 Ollama 模型，不需要把聊天内容发送给云端大模型
- 涉及金额、账号、验证码、合同、法律、医疗等内容时转人工处理
- 检测到本人手动回复后，取消该会话尚未发送的自动回复任务
- 发送前再次核对会话，发送后再次读取聊天记录确认结果
- 使用 SQLite 持久化消息、回复任务、会话状态和启动记录

## 工作流程

```mermaid
flowchart LR
    A[微信桌面客户端] --> B[消息监听器]
    B --> C[去重和连续消息合并]
    C --> D[(SQLite 数据库)]
    D --> E[Ollama 本地模型分析]
    E --> F[安全策略和联系人模式判断]
    F -->|自动回复| G[微信发送器]
    F -->|草稿| H[写入微信输入框]
    F -->|高风险或不确定| I[转为人工处理]
    G --> J[发送结果核验]
    J --> D
```

项目使用一个 Python 主进程，内部包含消息监听、消息处理、模型分析和消息发送
等工作线程。不需要 Redis、MySQL、Docker、Web 服务或外部消息队列。

## 运行环境

| 项目 | 要求 |
|---|---|
| 操作系统 | Windows 10 或 Windows 11，64 位 |
| Python | 推荐 Python 3.12，64 位 |
| 微信客户端 | 当前项目按微信 4.1.8.107 和 `wxauto4==41.1.2` 适配 |
| Ollama | 必须安装本地 Ollama 程序并保持服务可用 |
| 本地模型 | `qwen3.5:4b` |
| 桌面状态 | Windows 用户必须已登录，桌面不能锁屏 |

### 微信版本注意事项

`wxauto4` 依赖微信客户端的窗口结构。微信升级后，窗口控件或界面布局可能改变，
进而造成会话列表为空、无法切换聊天或无法读取消息。

如果微信刚升级后项目突然失效，应先检查：

1. 微信版本是否仍与 `wxauto4==41.1.2` 兼容。
2. 微信是否已登录并且主窗口可以正常打开。
3. `logs/app.log` 中是否出现初始化、会话读取或切换失败。
4. 是否需要升级 `wxauto4`，或者暂时恢复到已验证的微信版本。

### 锁屏和远程桌面注意事项

- Windows 锁屏后，界面自动化无法正常读取和操作微信。
- 远程桌面断开后，Windows 可能不再渲染完整桌面，监听可能暂停。
- 电脑休眠期间无法监听消息。
- 鼠标或键盘正在使用时，界面操作会延后到桌面空闲后执行。
- 长期运行时应保持电脑唤醒、用户已登录且微信在线。

## 目录说明

| 路径 | 说明 |
|---|---|
| `main.py` | 项目主入口 |
| `config.yaml` | 全局运行参数 |
| `contacts.yaml` | 联系人白名单和处理模式 |
| `requirements.txt` | Python 依赖及固定版本 |
| `agent/` | 监听、处理、模型、安全策略、发送和数据库代码 |
| `knowledge/profile.md` | 本人的身份背景和回复风格 |
| `knowledge/contacts/` | 可选的联系人独立资料目录 |
| `prompts/reply-system.txt` | 模型回复规则 |
| `scripts/` | 安装、启动、暂停、恢复和备份脚本 |
| `data/wechat_agent.db` | SQLite 主数据库 |
| `data/instance.lock` | 单实例进程锁 |
| `data/pause.flag` | 暂停发送标记 |
| `logs/app.log` | 主运行日志 |
| `wxauto_logs/` | `wxauto4` 生成的界面自动化诊断日志 |
| `backups/` | 数据和配置备份 |

## 首次安装

### 1. 安装并登录微信

安装 Windows 微信桌面客户端，登录账号并确认微信主窗口能够正常打开。

### 2. 安装 Ollama 和模型

安装 Ollama 后，在 PowerShell 中执行：

```powershell
ollama pull qwen3.5:4b
ollama list
```

如果 Ollama 没有自动启动，可以执行：

```powershell
ollama serve
```

`requirements.txt` 中的 Python 包不能代替 Ollama 本地服务，也不会自动下载
`qwen3.5:4b` 模型。

### 3. 创建 Python 环境

在项目根目录打开 PowerShell：

```powershell
cd D:\workspace_agent\wechat-agent
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install --upgrade pip
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m pip check
```

如果项目移动到了其他目录，只需将第一行改成实际项目路径。

## 配置联系人

联系人名称必须与微信左侧会话列表中显示的名称完全一致，包括空格、符号和表情。

编辑 `contacts.yaml`：

```yaml
contacts:
  张三:
    mode: "auto"

  李四:
    mode: "draft"

  工作群:
    mode: "mention"
    trigger_words:
      - "@wechat-agent"
      - "帮忙"

  王五:
    mode: "disabled"
```

| 联系人模式 | 实际行为 |
|---|---|
| `auto` | 只有低风险、高置信度且通过全部安全检查的回复才会自动发送 |
| `draft` | 将回复写入微信输入框，由本人检查、修改并手动发送 |
| `mention` | 私聊正常处理；群聊仅在包含触发词或指定提及时处理 |
| `disabled` | 不监听、不分析、不回复 |

未写入 `contacts.yaml` 的联系人不会被处理。联系人配置在进程启动时加载，
修改后需要重启项目才能完全生效。

### 限制监听范围

`config.yaml` 中的 `wechat.listen_chats` 可以在白名单基础上进一步缩小范围：

```yaml
wechat:
  listen_chats:
    - "张三"
    - "工作群"
```

保持为空列表表示监听 `contacts.yaml` 中所有未禁用的联系人：

```yaml
wechat:
  listen_chats: []
```

## 配置回复风格和联系人背景

### 本人回复风格

编辑 `knowledge/profile.md`，填写身份背景、常用语气、称呼习惯和不希望自动回答的
内容。这里的文字只作为模型背景，不会覆盖代码中的安全规则。

### 联系人独立资料

如需为某个联系人提供独立背景，新建：

```text
knowledge/contacts/张三.md
```

文件名应与微信会话名称一致。每个联系人的历史消息和资料单独加载，不会与其他
联系人混用。

## 全局配置

主要参数位于 `config.yaml`：

| 配置项 | 当前值 | 说明 |
|---|---:|---|
| `application.mode` | `auto` | 启动日志中的运行标识；实际发送权限仍以联系人模式和安全策略为准 |
| `wechat.user_idle_seconds` | `3` | 读取或填写草稿前要求的桌面空闲秒数 |
| `wechat.auto_send_idle_seconds` | `3` | 自动发送前要求的桌面空闲秒数 |
| `ollama.model` | `qwen3.5:4b` | 本地模型名称 |
| `ollama.timeout_seconds` | `45` | 单次模型请求超时时间 |
| `merge.default_wait_seconds` | `3` | 收到最后一条消息后等待合并的时间 |
| `merge.max_messages` | `10` | 单次最多合并的消息数 |
| `reply.confidence_threshold` | `0.85` | 自动发送最低置信度 |
| `reply.min_interval_seconds` | `5` | 同一联系人自动回复最短间隔 |
| `reply.global_max_per_minute` | `6` | 每分钟全局自动回复上限 |
| `reply.group_max_per_minute` | `1` | 每个群每分钟自动回复上限 |
| `reply.human_takeover_seconds` | `3` | 检测到本人回复后的人工接管时间 |
| `recovery.max_consecutive_errors` | `3` | 全局错误恢复阈值 |

修改 `config.yaml` 后需要重启项目。YAML 缩进错误、未知字段或参数超出允许范围时，
项目会拒绝启动，并在日志中记录配置错误。

## 启动项目

### 双击启动

直接双击项目根目录中的：

```text
启动微信助手.cmd
```

启动脚本会：

1. 自动定位项目目录。
2. 检查 `.venv` 和 `main.py`。
3. 检查是否已经有一个助手实例运行。
4. 检查 Ollama，必要时尝试启动本机 Ollama 服务。
5. 检查微信进程。
6. 启动微信消息监听、处理和发送组件。

### PowerShell 启动

```powershell
.\scripts\start.ps1
```

### 判断是否启动成功

执行：

```powershell
Get-Content .\logs\app.log -Encoding utf8 -Tail 80 -Wait
```

正常启动后应看到类似日志：

```text
All components started. wechat-agent is running.
Visible monitored chats synchronized: ...
```

收到消息后应看到：

```text
New message: 联系人/发送者 [text]
```

`data/instance.lock` 第一行保存当前助手进程号。启动脚本发现已有有效进程时会直接
提示“已经运行”，不会重复启动第二个实例。

## 停止、暂停和恢复

### 停止项目

如果通过命令窗口运行，可以按 `Ctrl+C`，或者关闭对应的启动窗口。正常停止会释放
数据库连接和单实例锁。不要在项目仍运行时手动删除 `data/instance.lock`。

### 暂停自动发送

```powershell
.\scripts\pause.ps1
```

该脚本创建 `data/pause.flag`。暂停期间监听仍会继续，消息也可能完成合并和分析，
但发送器不会发送自动回复或填写新的草稿，待发送任务会保留。

### 恢复发送

```powershell
.\scripts\resume.ps1
```

恢复后，仍在有效期内且继续满足安全条件的任务会重新处理；过旧或状态不确定的任务
可能转为人工处理，不会无条件批量发送。

## 监听和重启恢复机制

监听器针对桌面界面自动化做了以下保护：

1. 每个会话保存最近消息签名、已见计数和会话标记。
2. 重启后从 SQLite 恢复检查点，不把完整历史重新当成新消息。
3. 启动时若微信明确标记了未读消息，只处理对应的最新未读文本。
4. 有未读标记的会话优先于普通基线会话。
5. 单个联系人读取失败时继续检查其他联系人。
6. 会话列表为空时保留现有检查点并等待，不反复销毁、重建微信对象。
7. 联系人暂时不在左侧会话列表时跳过；其会话再次出现后自动接入。
8. 定期强制检查已同步会话，降低仅依赖微信会话标记造成的遗漏。

首次加入白名单时，已经读过且没有未读标记的旧消息只用于建立基线，不会自动回复。
这是为了防止刚启动项目时对历史聊天集中补发回复。

## 自动回复安全规则

联系人设为 `auto` 不代表所有消息都会自动发送。以下条件必须同时满足：

1. 消息来自白名单联系人。
2. 消息为可处理的文本类型。
3. 模型决定需要回复。
4. 风险等级为 `LOW`。
5. 置信度不低于 `0.85`。
6. 未触发金额、银行卡、验证码、密码、合同、法律、医疗、精确地址等敏感规则。
7. 当前不在人工接管或冷却状态。
8. 未超过联系人、群聊和全局频率限制。
9. 桌面达到配置的空闲时间。
10. 发送前后的聊天会话核验均通过。

其他保护措施：

- 输入框中已有本人草稿时不会覆盖。
- 本人手动发送消息后，会取消该会话当时尚未发送的自动任务。
- 模型没有文件、浏览器、命令行或微信工具权限。
- 模型输出必须符合固定 JSON 格式，异常输出转为人工处理。
- 回复最多 200 个字符。
- 发送结果无法确认时标记为状态不确定，不盲目重复发送。

## 数据、隐私和备份

聊天消息、模型决策和回复任务保存在本机：

| 数据 | 位置 |
|---|---|
| 消息和任务数据库 | `data/wechat_agent.db` |
| 监听检查点 | `data/wechat_agent.db` 中的 `listener_checkpoint` 表 |
| 联系人和运行配置 | `contacts.yaml`、`config.yaml` |
| 本人和联系人背景 | `knowledge/` |
| 运行日志 | `logs/app.log` |

虽然模型在本地运行，但数据库和日志可能包含聊天内容。请限制项目目录访问权限，
不要随意把 `data/`、`logs/`、`knowledge/` 和备份文件上传到公共仓库。

### 创建备份

```powershell
.\scripts\backup.ps1
```

备份包含数据库、配置、提示词和知识文件，默认保留最近 7 份。

仅查看备份范围而不实际复制：

```powershell
.\scripts\backup.ps1 -DryRun
```

### 恢复备份

1. 先停止微信助手。
2. 备份当前数据。
3. 将目标备份中的 `wechat_agent.db` 放回 `data/`。
4. 按需恢复 `config.yaml`、`contacts.yaml`、`prompts/` 和 `knowledge/`。
5. 重新启动项目并检查日志。

## 开机或登录后自动启动

由于项目依赖可见桌面，只能配置为“用户登录时运行”，不能配置为无用户会话的后台
服务。

在 Windows 任务计划程序中：

1. 新建任务，触发器选择“用户登录时”。
2. 选择“仅当用户登录时运行”。
3. 程序填写 `powershell.exe`。
4. 参数填写：

```text
-NoProfile -ExecutionPolicy Bypass -File "D:\workspace_agent\wechat-agent\scripts\start.ps1"
```

5. “起始于”填写：

```text
D:\workspace_agent\wechat-agent
```

如果项目移动了位置，需要同步修改以上两个路径。不要选择“无论用户是否登录都运行”，
否则微信界面自动化无法访问桌面。

## 常见问题

### 项目无法启动

依次检查：

```powershell
.\.venv\Scripts\python.exe --version
.\.venv\Scripts\python.exe -m pip check
ollama list
Get-Content .\logs\app.log -Encoding utf8 -Tail 100
```

同时确认微信已经登录、版本兼容，并且没有另一个助手实例占用
`data/instance.lock`。

### 项目显示运行，但没有进入监听

1. 在日志中查找 `Visible monitored chats synchronized`。
2. 确认联系人名称与 `contacts.yaml` 完全一致。
3. 确认该联系人出现在微信左侧会话列表中。
4. 停止鼠标和键盘操作至少 3 秒，让监听器完成首次同步。
5. 确认 Windows 未锁屏、未休眠，远程桌面会话没有断开。
6. 检查日志中是否存在微信版本、会话列表或聊天切换错误。

### 收到了消息但没有自动回复

先查看日志中是否出现：

```text
New message: 联系人/发送者 [text]
```

- 没有该日志：问题发生在微信监听或联系人匹配阶段。
- 有该日志但没有回复：继续检查 Ollama、安全策略、联系人模式和发送阶段。

常见原因包括：

- 联系人模式不是 `auto`
- 收到的不是普通文本消息
- 内容触发敏感规则，任务已转为人工处理
- 模型置信度低于阈值
- Ollama 未运行或模型不存在
- `data/pause.flag` 仍然存在
- 本人刚刚手动回复，当前处于人工接管状态
- 回复触发频率限制
- 桌面一直有人操作，发送尚在等待

### 微信窗口无法正常操作

先停止微信助手进程，但不要结束微信客户端。确认微信窗口恢复后再启动项目。
当前监听器在空会话或单联系人失败时不会反复重建微信自动化对象；如果仍出现窗口焦点
异常，请保留 `logs/app.log` 和 `wxauto_logs/` 供排查。

### 日志中的中文显示乱码

使用 UTF-8 编码读取：

```powershell
Get-Content .\logs\app.log -Encoding utf8 -Tail 100
```

### 会话列表暂时为空

监听器会保持空闲并继续重试，不会因为空会话列表反复重启微信对象。确认微信窗口已
打开、处于登录状态并等待会话列表恢复即可。

## 测试

检查依赖和运行全部自动测试：

```powershell
.\.venv\Scripts\python.exe -m pip check
.\.venv\Scripts\python.exe -m pytest -q
```

当前项目基线为 94 项测试通过。修改监听、发送、安全策略或数据库代码后应重新运行
全部测试。

## 升级和回退

升级前：

1. 运行 `.\scripts\backup.ps1`。
2. 记录当前微信、Python、`wxauto4` 和 Ollama 模型版本。
3. 更新代码或依赖。
4. 运行依赖检查和全部测试。
5. 重启后观察监听同步和一条真实测试消息。

如果升级后微信界面识别失败，应恢复已验证的代码和依赖版本，并检查微信客户端是否
同时发生了升级。

## 已知限制

- 个人微信没有供本项目使用的官方好友消息机器人接口。
- 界面自动化依赖已登录、未锁屏且能够正常渲染的 Windows 桌面。
- 微信升级、界面变化、弹窗和异常焦点都可能影响消息读取。
- 只有出现在微信会话列表中的白名单会话才能被轮询。
- 当前主要处理普通文本；图片、语音、文件、红包等不会自动理解和回复。
- 群聊识别和提及判断使用启发式规则，复杂群名或特殊消息格式可能需要人工验证。
- 已经读过且没有未读标记的历史消息不会在首次加入白名单时补发回复。
- 对消息接收率有严格服务器级要求时，应评估企业微信官方回调或其他官方开放能力。

## 使用范围

本项目用于个人本地辅助回复。使用者应自行保护聊天数据、遵守平台规则，并对最终
发送内容负责。

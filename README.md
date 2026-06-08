# Codex Desktop NAS Sync

通过 NAS/Qsync/OneDrive/坚果云等“文件夹同步工具”在多台 Windows 电脑之间同步 Codex Desktop 本地对话记录。

这个项目的目标很窄：不接管账号、不碰云端接口，只在 Codex Desktop 启动前和关闭后，对本机 `%USERPROFILE%\.codex` 中的会话文件、桌面索引和项目归属做增量导入/导出。

## 适用场景

- 你在两台或多台 Windows 电脑上使用 Codex Desktop。
- 这些电脑之间有一个会自动同步的项目文件夹，例如 QNAP Qsync、Synology Drive、OneDrive、Dropbox 等。
- 你希望在电脑 A 关闭 Codex 后，电脑 B 下次启动 Codex 时能接上 A 的历史对话和项目会话列表。

## 工作方式

每台电脑会把自己的会话归档到：

```text
payload\machine-archives\<COMPUTERNAME-USERNAME>
```

启动 Codex 前：

1. 关闭已有 Codex 进程，避免本地数据库被占用。
2. 读取其它电脑的 `payload\machine-archives\*`。
3. 增量导入更晚的会话 JSONL。
4. 同步桌面端标题、`session_index.jsonl`、`state_5.sqlite`。
5. 将源电脑项目路径重映射成本机项目路径。
6. 清理 Codex 自动创建的临时无项目目录，避免出现“暂无对话”的空项目。
7. 启动 Codex Desktop。

关闭 Codex 后：

1. 导出本机最新会话到自己的 machine archive。
2. 写入 `machine-sync.json`，记录本机项目根目录、用户目录和导出时间。
3. 由 Qsync/NAS 等工具同步到其它电脑。

## 快速开始

假设你的目录结构是：

```text
D:\Projects
└─ codex-desktop-nas-sync
```

并且两台电脑都用同步工具同步整个 `codex-desktop-nas-sync` 文件夹。

1. 在每台电脑上把本仓库放到自己的项目根目录下。
2. 确保同步工具会同步 `payload\machine-archives`。
3. 使用项目根目录中的启动 bat 打开 Codex：

```powershell
.\Start-Codex-With-Nas-Sync.bat
```

这个 bat 会自动推导：

```text
RepoRoot    = bat 所在目录
ProjectRoot = RepoRoot 的上一级目录
```

如果你的项目根目录不是仓库上一级，可以直接运行 PowerShell 启动器：

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass `
  -File .\scripts\Start-Codex-With-Nas-Sync.ps1 `
  -ProjectRoot "D:\Projects"
```

## 代理配置

默认 bat 会设置：

```text
HTTP_PROXY=http://127.0.0.1:10809
HTTPS_PROXY=http://127.0.0.1:10809
ALL_PROXY=http://127.0.0.1:10809
```

如果你不需要代理，编辑 `Start-Codex-With-Nas-Sync.bat`，把 `PROXY` 改成空值，或直接调用 PowerShell 脚本并传入自己的参数。

## 手动 dry-run

不启动 Codex、不关闭 Codex、不写入 `.codex`，只看会发生什么：

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass `
  -File .\scripts\Start-Codex-With-Nas-Sync.ps1 `
  -NoLaunch -KeepExistingCodex -DryRun
```

## 重要隐私提醒

不要把下面这些目录提交到 Git：

```text
payload\
backups\
logs\
snapshots\
```

其中 `payload\machine-archives` 会包含你的真实 Codex 对话内容。仓库已通过 `.gitignore` 默认排除这些目录。

## 限制

- 只针对 Windows 上的 Codex Desktop 本地文件结构做过验证。
- Codex Desktop 内部存储结构如果改版，本项目可能需要调整。
- 同一条会话在两台电脑上同一时间被改动时，脚本默认不会盲目覆盖，而是保留冲突文件。
- 这个项目不会同步登录态，也不会复制 `auth.json`。

## 建议工作流

1. 在电脑 A 使用 Codex。
2. 关闭 Codex，等待启动器导出完成。
3. 等同步工具完成文件夹同步。
4. 在电脑 B 通过本项目 bat 启动 Codex。
5. 电脑 B 会先导入 A 的更新，再启动 Codex。

反向流程同理。

# aur-auto-updater

[![自动更新](https://github.com/xhuohai/aur-auto-updater/actions/workflows/update.yml/badge.svg)](https://github.com/xhuohai/aur-auto-updater/actions/workflows/update.yml)
[![仓库检查](https://github.com/xhuohai/aur-auto-updater/actions/workflows/validate.yml/badge.svg)](https://github.com/xhuohai/aur-auto-updater/actions/workflows/validate.yml)

使用 GitHub Actions 自动维护 AUR 二进制软件包，跟踪上游版本、更新打包定义、验证构建并发布到 AUR。

本仓库维护打包配置，不包含上游应用的源代码。各包在 AUR 上保持独立，支持通过 `yay`、`paru` 或 `makepkg` 安装。

## 软件包

| 软件 | AUR 包 | 上游项目 | 支持架构 |
| --- | --- | --- | --- |
| Alma | [`alma-desktop-bin`](https://aur.archlinux.org/packages/alma-desktop-bin) | [yetone/alma-releases](https://github.com/yetone/alma-releases) | `x86_64`、`aarch64` |
| Paseo | [`paseo-desktop-bin`](https://aur.archlinux.org/packages/paseo-desktop-bin) | [getpaseo/paseo](https://github.com/getpaseo/paseo) | `x86_64` |
| Sparkle | [`sparkle-bin`](https://aur.archlinux.org/packages/sparkle-bin) | [xishang0128/sparkle](https://github.com/xishang0128/sparkle) | `x86_64`、`aarch64` |
| SyncClipboard | [`syncclipboard-desktop-bin`](https://aur.archlinux.org/packages/syncclipboard-desktop-bin) | [Jeric-X/SyncClipboard](https://github.com/Jeric-X/SyncClipboard) | `x86_64` |
| LLM Wiki | [`llm-wiki-bin`](https://aur.archlinux.org/packages/llm-wiki-bin) | [nashsu/llm_wiki](https://github.com/nashsu/llm_wiki) | `x86_64` |

包定义位于 [`packages/`](packages)。

## 安装

使用 AUR helper 安装所需的软件包，例如：

```bash
paru -S alma-desktop-bin
# 或
yay -S alma-desktop-bin
```

也可以直接从 AUR 构建：

```bash
git clone https://aur.archlinux.org/alma-desktop-bin.git
cd alma-desktop-bin
makepkg -si
```

将示例中的包名替换为表格中的其他包名，即可安装对应软件。

## 自动更新

[`update.yml`](.github/workflows/update.yml) 按 UTC 的 `17 */4 * * *` 每 4 小时触发一次，也支持手动触发。GitHub 定时任务可能延迟，不保证精确执行时间。

```mermaid
flowchart TD
    Trigger[每 4 小时或手动触发] --> Discover[发现包目录并选择目标包]
    Discover --> Check[各包独立检查上游版本]
    Check --> Needed{发现新版本或指定强制构建?}
    Needed -->|否| Done[本包结束]
    Needed -->|是| Update[准备包定义并更新校验和]
    Update --> Sources[验证所有声明架构的源文件]
    Sources --> Build[在 x86_64 上构建并生成 .SRCINFO]
    Build --> Artifact[上传成功包的定义与版本状态]
    Artifact --> Collect[单个发布任务汇总成功产物]
    Collect --> Enabled{默认分支且已启用发布?}
    Enabled -->|否| Inspect[保留产物，不修改 AUR 和版本状态]
    Enabled -->|是| Publish[分别推送到各包的 AUR 仓库]
    Publish --> Saved[仅回写发布成功的包]
    Saved --> Commit[统一提交到 GitHub]
```

各包使用独立的 Arch Linux 容器和临时构建目录。一个包检查或构建失败，不会取消其他包；发布任务仍会处理已经构建成功的包。

只有发布任务持有 AUR 私钥。发布前会校验 AUR SSH 主机指纹。某个包发布失败时，不推进它的版本状态；其他包的成功结果仍会保存。AUR 已推送但 GitHub 回写失败时，重新运行可补齐状态。

成功构建的 `PKGBUILD`、`.SRCINFO` 和版本状态以 Actions artifact 保存 7 天。二进制构建产物不会上传到 AUR，也不会提交到本仓库。

### 架构验证范围

工作流按软件包生成任务，不按架构复制工作流。各包的架构和下载源由 `PKGBUILD` 声明，公共脚本读取 `makepkg --printsrcinfo` 的结果，再逐个验证架构。

- `updpkgsums` 更新包定义中各下载源的校验和。
- 对每个声明架构生成临时 `makepkg` 配置，并运行 `makepkg --verifysource`。
- 在当前 GitHub runner 的 `x86_64` 架构上执行构建，再生成包含各架构源信息的 `.SRCINFO`。

因此，Alma 和 Sparkle 会验证 `x86_64`、`aarch64` 两组源文件，其他包只验证 `x86_64`。设置 `CARCH` 只用于选择源文件，不会模拟 ARM CPU。**当前 CI 不执行 ARM 构建，也不验证任何架构下应用启动后的运行行为。**

## 维护配置

在仓库的 **Settings → Secrets and variables → Actions** 中配置：

| 类型 | 名称 | 用途 |
| --- | --- | --- |
| Secret | `AUR_SSH_PRIVATE_KEY` | 拥有目标 AUR 包推送权限的 SSH 私钥 |
| Variable | `AUR_PUBLISH_ENABLED` | 设为 `true`，允许默认分支上的工作流发布并回写状态 |

未启用发布时，工作流仍可检查和验证构建，但不推送 AUR 或回写包定义与版本状态。不要将私钥写入包定义或提交到仓库。确保同一个 AUR 包只有一套自动发布任务负责更新。

### 手动触发

在 **Actions → Update AUR packages → Run workflow** 中设置：

| 参数 | 含义 |
| --- | --- |
| `package` | 填写包目录名，或使用 `all` 检查全部包 |
| `force` | 即使没有新版本，也重新验证源文件并构建 |

也可以使用 GitHub CLI：

```bash
gh workflow run update.yml -R xhuohai/aur-auto-updater \
  -f package=all -F force=false
```

`force` 不会绕过发布开关。非默认分支上的运行不会发布。

### 添加软件包

在 `packages/<pkgbase>/` 中添加以下文件：

- `PKGBUILD`：版本、架构、下载源、依赖和打包步骤。
- `.SRCINFO`：由 `makepkg --printsrcinfo` 生成的 AUR 元数据。
- `nvchecker.toml`：上游版本检查配置，条目名与包目录名一致。
- `nvchecker_oldver.json`：与当前包版本对应的 nvchecker 状态。

公共工作流自动发现包含这些文件的包目录，不需要增加 workflow。架构或打包方式的差异放在各自的 `PKGBUILD` 中。当前公共构建任务要求软件包支持 `x86_64` 或 `any`。

## 本地维护

检查自动化代码需要 Python 3.11 或更新版本、Bash 和 [actionlint](https://github.com/rhysd/actionlint)：

```bash
make check
```

版本检查需要安装 [nvchecker](https://github.com/lilydjwg/nvchecker)。在仓库根目录运行，可通过 `GH_TOKEN` 提供 GitHub API 凭证：

```bash
python3 scripts/update.py plan
python3 scripts/update.py check alma-desktop-bin --output /tmp/alma-check.json
```

构建需要 Arch Linux 的 `base-devel`、`pacman-contrib` 和 `nvchecker`，以及可以安装依赖的普通用户。不要以 root 执行构建：

```bash
python3 scripts/update.py check alma-desktop-bin --output /tmp/alma-check.json --force
python3 scripts/update.py build alma-desktop-bin --check /tmp/alma-check.json --output /tmp/aur-results
```

上述命令只在临时目录中准备更新，不会修改仓库中的包定义或已发布版本状态。正式发布由 GitHub Actions 的发布任务处理。

## 反馈与许可证

包构建、依赖、AUR 发布或自动更新问题，请提交到[本仓库的 Issues](https://github.com/xhuohai/aur-auto-updater/issues)。应用功能问题请反馈给表格中对应的上游项目。

上游软件的许可证由各包的 `PKGBUILD` 声明。

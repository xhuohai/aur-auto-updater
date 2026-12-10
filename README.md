# aur-auto-updater

统一维护多个 AUR 软件包。GitHub Actions 每 4 小时检查全部包，有新版本才下载源文件、更新校验和并验证构建。

## 软件包

| AUR 包 | 上游 | 原维护仓库 |
| --- | --- | --- |
| [`alma-desktop-bin`](https://aur.archlinux.org/packages/alma-desktop-bin) | [yetone/alma-releases](https://github.com/yetone/alma-releases) | [alma-auto-updater](https://github.com/xhuohai/alma-auto-updater/tree/27016273bd16bf418496ef135f24aab3fb4e4582) |
| [`paseo-desktop-bin`](https://aur.archlinux.org/packages/paseo-desktop-bin) | [getpaseo/paseo](https://github.com/getpaseo/paseo) | [paseo-auto-updater](https://github.com/xhuohai/paseo-auto-updater/tree/2809bb2dca8336e15c1f5fa0a90298597488622d) |
| [`sparkle-bin`](https://aur.archlinux.org/packages/sparkle-bin) | [xishang0128/sparkle](https://github.com/xishang0128/sparkle) | [sparkle-auto-updater](https://github.com/xhuohai/sparkle-auto-updater/tree/f67826af74cc959b85e1daf236b137ce32d09764) |
| [`syncclipboard-desktop-bin`](https://aur.archlinux.org/packages/syncclipboard-desktop-bin) | [Jeric-X/SyncClipboard](https://github.com/Jeric-X/SyncClipboard) | [syncclipboard-auto-updater](https://github.com/xhuohai/syncclipboard-auto-updater/tree/b55055da495daf8825197699b882939ec9fae437) |
| [`llm-wiki-bin`](https://aur.archlinux.org/packages/llm-wiki-bin) | [nashsu/llm_wiki](https://github.com/nashsu/llm_wiki) | [llm-wiki-auto-updater](https://github.com/xhuohai/llm-wiki-auto-updater/tree/042f49cb1c1116bd9eb7455a1363a040e1ca5546) |

每个 `packages/<pkgbase>/` 目录包含独立的 `PKGBUILD`、`.SRCINFO`、`nvchecker.toml` 和 `nvchecker_oldver.json`。AUR 上仍然是独立仓库，安装命令不变。

## 运行更新

在 **Actions → Update AUR packages → Run workflow** 中选择包名，或使用 `all` 检查全部包。启用 `force` 可在版本未变化时重新验证构建。

定时任务使用 `17 */4 * * *`，按 UTC 每 4 小时触发一次。GitHub 的定时任务可能延迟，不保证精确执行时间。

各包在独立 Arch Linux 容器中检查和构建。一个包失败不会取消其他包。工作流验证每个声明架构的源文件，并只在 runner 的原生架构上构建，不验证 ARM 应用运行。

成功构建的包定义会保留为 Actions artifact，保留期为 7 天。二进制构建产物不会提交到 GitHub 或 AUR。

## 启用 AUR 发布

**默认只预演，不推送 AUR，也不回写包定义和版本状态。旧仓库的自动任务不会因为创建本仓库而停止。**

1. 在本仓库的 **Settings → Secrets and variables → Actions** 中添加 Secret `AUR_SSH_PRIVATE_KEY`。私钥需要拥有这些 AUR 包的推送权限。不要把私钥提交到仓库。
2. 手动运行 `all` 并启用 `force`，检查每个包的构建结果。
3. 停用对应旧仓库的自动更新工作流。
4. 在本仓库添加 Actions Variable `AUR_PUBLISH_ENABLED`，值设为 `true`。
5. 手动运行更新，检查 AUR 发布结果。

发布密钥只交给汇总发布任务，不交给包构建任务。发布任务验证 AUR SSH 主机指纹。每个包成功推送 AUR 后才回写它的包定义和版本状态，最后统一提交到 GitHub。某个包发布失败时，其他成功包仍会回写，失败包下次继续尝试。

将 `AUR_PUBLISH_ENABLED` 改为 `false` 可恢复预演模式。发布前确保没有旧仓库的更新任务仍在运行。

## 本地检查

检查自动化代码需要 Python 3.11 或更新版本、Bash 和 [actionlint](https://github.com/rhysd/actionlint)。

```bash
make check
```

下面的命令需要安装 `nvchecker`，并在仓库根目录运行。可通过 `GH_TOKEN` 提供 GitHub API 凭证。

```bash
python3 scripts/update.py plan
python3 scripts/update.py check alma-desktop-bin --output /tmp/alma-check.json
```

构建需要 Arch Linux 的 `base-devel`、`pacman-contrib`、`nvchecker` 和可安装依赖的普通用户。不要以 root 执行构建。

```bash
python3 scripts/update.py check alma-desktop-bin --output /tmp/alma-check.json --force
python3 scripts/update.py build alma-desktop-bin --check /tmp/alma-check.json --output /tmp/aur-results
python3 scripts/publish.py /tmp/aur-results
```

最后一条命令只预览结果。`scripts/publish.py --publish` 会执行真实发布并推送本仓库，仅供配置了凭证的维护环境使用。

## 添加软件包

在 `packages/<pkgbase>/` 中添加 `PKGBUILD`、对应的 `.SRCINFO`、`nvchecker.toml` 和 `nvchecker_oldver.json`。nvchecker 的条目名与目录名一致，状态文件使用相对路径。公共工作流自动发现包目录，不需要复制 workflow。

上游软件的许可证由各包的 `PKGBUILD` 声明。此仓库保存打包配置，不包含这些应用的源代码。

<div align="center">

<p>
  <a href="README.md">English</a> &nbsp;·&nbsp; <strong>简体中文</strong> &nbsp;·&nbsp; <a href="LICENSE">MPL-2.0</a>
</p>

<h1>
  <img src="docs/assets/macfoundry-wordmark.svg" alt="MacFoundry · Apple Silicon · macOS 14+ · v0.7.1" width="420" />
</h1>

<p>
  <strong>面向 macOS 的扩展框架，提供原生管理器和插件 SDK。</strong>
</p>

<p>
  <img src="docs/assets/macfoundry-app-showcase.png" alt="MacFoundry 生态目录页展示历史项目和本地源码清单。" width="820" />
</p>

<p>
  <sub>开发版的隔离状态模式（<strong>Isolated State Mode</strong>）。源码清单匹配不等于已验证二进制或真实应用效果。</sub>
</p>

</div>

- **核心特性**：MacFoundry.app 在同一窗口中汇集了模块列表、环境诊断和活动日志。
- **逐目标准入**：查看当前二进制已获哪些应用的批准。部分批准不等于全部批准，开关表示启用意图，不代表已经运行。
- **插件 SDK**：用 C、Objective-C 或 Swift 构建 ABI v1 模块。[Afloat](Modules/Afloat) 和 [Win Buddy](Modules/WinBuddy) 同时声明「文本编辑」和「预览」两个目标；[Preview No Sidebar](Modules/PreviewNoSidebar) 专用于「预览」。
- **第五批模块（Batch 5）**：[Goodbye](Modules/Goodbye) 在最后一个文档窗口关闭后请求应用退出；[FFS](Modules/FFS) 让绿色按钮执行缩放；[GrayFocus](Modules/GrayFocus) 降低非活动窗口的饱和度；[ZestyWin](Modules/ZestyWin) 为窗口添加半透明背景。
- **第六批模块（Batch 6）**：[BlurFocus](Modules/BlurFocus) 模糊失焦的文档窗口；[ScrollbarsOnTheLeft](Modules/ScrollbarsOnTheLeft) 将垂直滚动条移到左侧，不改变文字方向；[NoTitleBarTerminal](Modules/NoTitleBarTerminal) 隐藏「终端」标题栏，保留原生标签页。
- **第七批模块（Batch 7）**：[Menufela](Modules/Menufela) 按应用控制菜单栏与 Dock 的显隐；[Traffic Lights Disabler](Modules/TrafficLightsDisabler) 可分别禁用窗口按钮而不隐藏它们；[WindowInverter](Modules/WindowInverter) 可对单个或全部文档窗口反色。
- **截图校验**：[Verification/ScreenshotDiff/assert_diff.py](Verification/ScreenshotDiff/assert_diff.py) 可比较已有 PNG，也可用三张图检查效果是否生效、卸载后是否恢复。

> **系统要求：** Apple Silicon Mac，macOS 14 或更高版本。离线 SDK 自检无需更改 SIP 或 Authenticated Root。部分系统宿主模块需要比 macOS 默认值更宽松的 SIP 配置。声明目标不等于已验证兼容。

## 安装与使用

**DMG** — 下载 [MacFoundry-v0.7.1-macos-arm64.dmg](https://github.com/jiwangyihao/MacFoundry/releases/tag/v0.7.1)，将 `MacFoundry.app` 拖入 `/Applications`。App 是管理器，CLI 和 SDK 位于镜像的 `CLI-SDK` 目录。首次安装且没有现有运行时或 Homebrew 安装时，先将该目录复制到标准位置，再打开管理器：

```sh
root="$HOME/.local/share/MacFoundry"
mkdir -p "$root" && test ! -e "$root/runtime" && ditto "/Volumes/MacFoundry v0.7.1/CLI-SDK" "$root/runtime"
```

只拖入 App 不会替换已有的外置运行时。当前源码版管理器会拒用版本缺失或不匹配的外置 CLI。执行 `MacFoundry.app/Contents/MacOS/MacFoundry --selftest-resolve` 可查看所选路径和版本，不会运行 CLI。

**Homebrew**

```sh
brew install --formula Packaging/homebrew/macfoundry.rb
```

**CLI（源码运行）**

```sh
./Scripts/macfoundry doctor
./Scripts/macfoundry install
./Scripts/macfoundry enable
./Scripts/macfoundry status
./Scripts/macfoundry disable
```

构建 Manager 时，通过 `CODESIGN_IDENTITY` 选择本机已有的有效代码签名身份，再执行 `make manager-app`。身份缺失或歧义会明确失败，不会回退到 ad-hoc。`make deploy-runtime` 仅更新外置 Python Runtime，不编译 Swift、不签主 App，也不修改其内嵌资源。

`make manager-app-unsigned` 无需证书，产物位于 `build/manager-app/unsigned/MacFoundry.app`。推送版本标签或手动运行 **Unsigned release validation** 时，GitHub 托管 macOS 只上传标有 `unsigned-validation` 的工作流校验件，不发布 Release、不生成 Homebrew 配方。

**目录审查**：在仓库根目录执行 `python3 Verification/CatalogManager/generate.py --check`。一致时无输出；不一致时只列差异并返回非零退出码。去掉 `--check` 可根据已审核的历史快照、原生模块关联和本地清单重新生成 Manager 目录。再生目录不代表二进制已经通过验证。

**发布校验**：`python3 Scripts/check_release_catalog.py --source-only` 仅用于没有构建产物的开发检查。默认校验要求完整的构建索引。**Publish signed release** 要求受保护的 `main`、指向同一提交的标签、`macfoundry-signing` 环境和专属签名 runner。索引缺失或陈旧时停止发布，发布前核对 Manager、解包后的归档和只读挂载的 DMG。未签名校验件不是正式版。

`make -f Apps/MacFoundryApp/Makefile verify-sign` 仅只读验证已有包及真实指定要求，不构建、不选择签名身份、不签署，缺包明确失败。产物内容和实际证书未变时，重复 `make manager-app` 不会重新签署；用同一证书的名字或指纹选择，也不会误判成身份变化。

从 ad-hoc 迁移到证书签名，可能需要一次标准辅助功能确认。后续在同 bundle ID、同证书下构建时保持同一指定要求；证书轮换或过期仍可能需要重新复核。

### Manager UI-only 自绘快照（未发布）

如需在不开窗口、不调用 CLI 的情况下查看布局，请在 macOS 上用 `make manager-app` 构建本分支，然后从仓库根目录执行：

```sh
build/manager-app/MacFoundry.app/Contents/MacOS/MacFoundry \
  --smoke-ui-only --smoke-snapshot build/manager-ui.png \
  --smoke-tab modules --smoke-report build/manager-ui.json
```

`--smoke-snapshot` 必须指定 PNG 路径。JSON 报告输出到标准输出；可用 `--smoke-report` 另存到与 PNG 不同的路径。`--smoke-tab` 可选 `environment`（默认，别名 `env`）、`modules`（`mod`）、`ecosystem`（`catalog`）或 `activity`（`logs`）。

- **UI-only 自绘**：当 `mode: "ui-only"`、`okScope: "render-only"` 时，`ok: true` 仅表示 Manager 已绘制自身视图并写入非空 PNG。`badgeState`、`diagnostics`、`service`、`permissions` 和 `systemEffects` 均为 `not_checked`；`doctorLoaded`、`statusLoaded` 和 `policyLoaded` 均为 `false`。
- **实时诊断**：使用 `--smoke-snapshot` 而不加 `--smoke-ui-only` 时，Manager 先通过 CLI 刷新数据，再绘制自身窗口内容。诊断结果需单独查看，`ok` 不代表环境已就绪。
- **系统窗口验收**：两种快照都不是系统桌面截屏。须由你本人在实际目标窗口中确认预期效果。

## 访达集成

签名版 App 内含可选的 [Finder Sync 扩展](Modules/FinderSidebar/README.md) **MacFoundry Modules**。在系统设置中启用或执行 `macfoundry finder-sync enable` 后，扩展默认监看 `~/.local/share/MacFoundry/modules`。如需更改目录，请从访达工具栏菜单选择 **Choose Modules Folder…**。将目录拖入「个人收藏」即可使用侧栏图标。扩展不会给系统内置收藏换色，也不会替你批准插件。

## 构建和审核插件

安装 Xcode Command Line Tools 后，在源码根目录或解压的 `CLI-SDK` 目录执行：

```sh
make check-sdk check-sdk-v1-hooks
make -C SDK/examples/reading_width test
```

自检只使用本地测试进程。要体验完整的 C 模块，执行 `make -C SDK/examples/minimal_observer`，然后在 **Modules → Import Module…** 中选择这个示例目录。导入默认不启用。

对于 [Afloat](Modules/Afloat) 等多目标模块，在 **Target Approvals…** 中核对 SHA-256，仅批准所需的应用。批准「文本编辑」不会同时批准「预览」。实际运行状态看实例报告，而不是开关。

**服务与模块状态**：下图是隔离测试示例。服务显示 `Active`，但 Dock Zero-Slot 仍显示 `disable_requested`，表示已请求停用，尚未确认卸载。刷新服务状态不会改变模块状态。

<img src="docs/assets/macfoundry-module-pending.png" alt="模块页同时显示服务运行中和 Dock Zero-Slot 待卸载。" width="820" />

生命周期、构建命令与更多示例见 [SDK 指南](SDK/README.md)。运行机制见[架构说明](docs/ARCHITECTURE.md)。

### 阅读宽度（Reading Width）

[阅读宽度示例](SDK/README.md#reading-width)使用自有宿主，不在「文本编辑」或「预览」进程内运行。上面的 macOS `test` 目标包含以下离线检查，构建后也可分别执行：

```sh
SDK/examples/reading_width/build/reading-width --check-selection TextEdit 12 /absolute/path/notes.txt 760
SDK/examples/reading_width/build/reading-width --check-selection Preview 12 /absolute/path/book.pdf 900
SDK/examples/reading_width/build/reading-width --check
```

- `--check-selection` 只校验参数，不加载插件。示例 PID 和路径不必实际存在。
- `--check` 在同一宿主进程中实际加载同目录的 `ReadingWidth.bundle` 两轮。每轮都检查插件能否拒绝无效上下文和顺序错误的调用，核对卸载后状态已清空，再关闭 bundle，确认 `RTLD_NOLOAD=present->NULL`。首轮通过后才重新加载。
- 两种检查都不访问「辅助功能」，不能证明真实窗口已调宽或恢复。只有在本人已授权「辅助功能」的自有 Mac 上，使用自己已打开的文档和应用的真实 PID，不带这两个选项运行会话，才能验证窗口效果。

## License

[MPL-2.0](LICENSE)

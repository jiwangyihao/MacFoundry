[English](README.md) | 简体中文 | [架构说明](docs/ARCHITECTURE.md) | [安全模型](docs/SECURITY.md) | [模块 SDK](SDK/README.md)

# MacFoundry

> 面向 Apple Silicon macOS 的现代 MacForge 继任者与插件平台（原原型代号 *ExtensionWorkbench*），采用 MPL-2.0 开源协议。
>
> 开源仓库：<https://github.com/jiwangyihao/MacFoundry>

**MacFoundry** 是运行在普通用户态、严格默认拒绝（fail-closed）的 Apple Silicon macOS 插件平台，整合四大核心能力：
- **SDK v1 通用 C/ObjC/Swift Hook 原语与崩溃隔离**（`SDK/include/MacFoundrySDK.h`、`ew_hooks.h`、`ew_crash_guard.c`、`ew_swift_bridge.h`）；
- **声明式 `module.json` 开发者与运维 CLI 工具链**（`Scripts/macfoundry`，保留 `Scripts/ewctl` 兼容软链）；
- **原生 macOS SwiftUI 菜单栏管理应用**（`Apps/MacFoundryApp/` → `MacFoundry.app`）；
- **两大内置 SDK v1 参考插件**：
  - **DockZeroSlot（`Modules/DockZeroSlot/`）**：在保留苹果原版 Dock 的前提下实现当前桌面无窗口自动收回槽位、开窗或切回桌面立即恢复；
  - **WindowEnhancer（`Modules/WindowEnhancer/`）**：面向普通 Cocoa 应用的非 Dock 参考插件，完整演示 ObjC 方法 swizzle（`-[NSWindow setTitle:]`）、C 符号 GOT/`__auth_got` 拦截、热更新配置、崩溃隔离与零残留卸载还原。

## 核心安全前提与红线

- **普通用户态运行，无需 `sudo` 或 root 守护进程**：仅使用当前登录用户自己的 LaunchAgent（`gui/$(id -u)`）；`MacFoundry.app` 为纯普通用户 `LSUIElement` 界面，全部操作通过 `Scripts/macfoundry --json` 转发（零直接 `task_for_pid` / `frida.attach`）。
- **保持 Authenticated Root（SSV）、Kext Signing 与 Kernel Integrity 开启**：绝不修改磁盘上的 `/System/Library/CoreServices/Dock.app` 或任何受封印的系统卷文件。
- **必须由机主显式放开系统调试前提**：在 Apple Silicon 上附加到受保护系统进程，需要机主自行在 macOS 恢复模式放开 SIP Debugging Restrictions（如 `csrutil enable --without debug --without fs --without nvram`），并在 `kern.bootargs` 配置 `-arm64e_preview_abi`。
- **两道独立准入门槛（fail-closed）**：
  - **门槛 1（`env_opt_in`）**：持久化机主环境开关（`0600` 原子写入 JSON 账本，默认 `false`）。
  - **门槛 2（模块 × 目标 × 实时 SHA-256）**：精确绑定 `(module_id, target_bundle_id, code_sha256)`，拒绝通配符 `*`，并在附加前再次重算校验（防 TOCTOU）。
- **安装绝不静默注入**：`macfoundry install` 与 `macfoundry install-module` 均保持严格 fail-closed（`env_opt_in=false`，新装模块默认未批准且未启用），直到机主显式批准并启用。
- **11 项受保护日常应用 + 非对称防抖**：默认保护访达、Dock、终端、微信、Edge、Tern、iTerm2、系统设置等应用不被隐藏；隐藏动作默认延迟 `250ms`，期间收到 `show` 或 `unknown`（如 `Cmd+H`）时 **0ms 立即取消/恢复**。

## 快速上手（`Scripts/macfoundry` 与 `MacFoundry.app`）

`Scripts/macfoundry` 为主 CLI 入口（同时保留 `Scripts/ewctl` 指向 `macfoundry` 的向后兼容软链；环境变量优先支持 `MF_*` 并向后兼容 `EW_*`）。所有子命令均支持 `--json` 机器可读输出。

### 1. 前置准备

- Apple Silicon Mac（macOS 14+），已安装 Xcode Command Line Tools（`xcode-select --install`）。
- 已按上述安全红线放开 SIP Debugging Restrictions、保持 **Authenticated Root 开启**、配置 `-arm64e_preview_abi`（运行 `./Scripts/macfoundry doctor` 一键体检）。
- 创建带哈希校验的固定版 Frida `17.27.5` 虚拟环境：

```sh
python3 -m venv build/frida-verify-venv
build/frida-verify-venv/bin/python -m pip install --only-binary=:all: --require-hashes \
  -r Verification/Frida/requirements-arm64.txt
```

### 2. 原生菜单栏与 SwiftUI 管理应用（`MacFoundry.app`）

命令行一键构建并签名 `build/manager-app/MacFoundry.app`（无需打开 Xcode GUI）：

```sh
make verify-manager-app
open build/manager-app/MacFoundry.app
```

`MacFoundry.app` 通过 `Scripts/macfoundry --json` 提供环境体检（Environment/Doctor）、模块注册表管理（安装/批准/启停/热配置/撤销/卸载）、Zero-Slot 策略与防抖调节、一键应急回滚及运行日志视图。

### 3. 核心服务运维命令（`Scripts/macfoundry`）

```sh
./Scripts/macfoundry doctor
./Scripts/macfoundry install
./Scripts/macfoundry enable
./Scripts/macfoundry status
./Scripts/macfoundry policy --add-exclude com.example.KeepInDock --hide-debounce-ms 300
./Scripts/macfoundry disable
./Scripts/macfoundry rollback
./Scripts/macfoundry uninstall --purge-state
```

### 4. 声明式模块开发与管理工具链

```sh
./Scripts/macfoundry new-module org.example.my_mod --dir ./my-mod --lang c --target com.apple.TextEdit
./Scripts/macfoundry build-module ./my-mod
./Scripts/macfoundry install-module ./my-mod
./Scripts/macfoundry approve org.example.my_mod
./Scripts/macfoundry toggle-module org.example.my_mod --on
./Scripts/macfoundry list-modules --json
./Scripts/macfoundry module-config org.example.my_mod --set-json '{"pollIntervalMs": 500}'
./Scripts/macfoundry module-status org.example.my_mod
./Scripts/macfoundry revoke org.example.my_mod
./Scripts/macfoundry uninstall-module org.example.my_mod
```

### 5. SDK v1 通用 Hook 原语、崩溃隔离与 Swift 桥接（`SDK/`）

基于 `SDK/include/MacFoundrySDK.h` 零内依赖开发 C / Objective-C / Swift 插件（详见 [SDK/README.md](SDK/README.md)）：
- **ObjC 方法 Swizzle（`ew_hook_objc_swizzle`）**：继承链安全隔离，支持句柄追踪与严格 LIFO 逆序还原（`ew_hook_revert` / `ew_hooks_revert_all`）。
- **Mach-O C 符号重绑定（`ew_hook_c_rebind`）**：支持 arm64e PAC `__auth_got` / GOT 符号拦截与原值逐字节恢复。
- **线程局部崩溃隔离（`ew_crash_guard_run_v1`）**：基于 `sigsetjmp`/`siglongjmp` 捕获 `SIGSEGV`/`SIGBUS`/`SIGILL`/`SIGTRAP`，返回 `EW_ERR_FAULT_ISOLATED (-10)` 而不拖垮宿主进程。
- **Swift 模块桥接（`ew_swift_bridge.h` + `module.modulemap`）**：参考示例见 `SDK/examples/swift_observer/`（`make sdk-swift-example`）。

## 架构概览

```mermaid
flowchart LR
  App["Apps/MacFoundryApp（MacFoundry.app SwiftUI）"] -->|"JSON CLI"| CLI["Scripts/macfoundry（ewctl 兼容软链）"]
  CLI --> Gates["AdmissionStore（门槛 1 + 门槛 2）"]
  CLI --> Reg["ModuleRegistry + manifest.py + AF_UNIX IPC"]
  CLI --> Policy["ZeroSlotPolicyStore（11 项默认保护 + 250ms 防抖）"]
  CLI --> LA["LaunchAgentManager（gui/$UID，无 sudo）"]
  LA --> Daemon["ReconcileDaemon + FridaPersistentBackend"]
  Gates --> Daemon
  Policy --> Daemon
  Preflight["build/ew-preflight（只读身份预检）"] --> Daemon
  Obs["Modules/DockSpaceObserver（AX + WindowServer 双模式）"] -->|"show / hide / unknown JSONL"| Daemon
  Daemon -->|"非对称防抖 + Frida 17.27.5"| DockMod["Modules/DockZeroSlot（SDK v1 + ew_hooks + 崩溃隔离）"]
  DockMod -->|"DockAnimationThread 串行队列"| Dock["苹果原版 com.apple.dock"]
  SDK["SDK v1（ew_hooks + ew_crash_guard + Swift 桥接）"] --> WinMod["Modules/WindowEnhancer（非 Dock 参考插件）"]
```

详细实现见 [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)，安全模型与应急回滚手册见 [docs/SECURITY.md](docs/SECURITY.md)。

## 仓库目录与组件

| 路径 | 职责 |
|---|---|
| `Apps/MacFoundryApp/` | 原生 macOS 14+ SwiftUI 与菜单栏管理应用（`build/manager-app/MacFoundry.app`） |
| `Scripts/macfoundry` | 面向最终用户与开发者的主 CLI（`Scripts/ewctl` 为兼容软链） |
| `Scripts/package_release.py` | 可复现发布打包器（`MacFoundry-<ver>-macos-arm64.{tar.gz,dmg}`、`SHA256SUMS.txt`、Homebrew Formula） |
| `Runtime/ew_framework/` | 双门槛准入账本、声明式 `manifest.py`、模块注册表 `registry.py`、`ipc.py`、`scaffold.py`、Zero-Slot 策略库、协调守护与 LaunchAgent 管理器 |
| `SDK/` | 稳定 C ABI v1 头文件（`MacFoundrySDK.h`、`ew_module_sdk.h`、`ew_hooks.h`、`ew_swift_bridge.h`）、纯 C Hook 与崩溃隔离源码（`SDK/src/`）及 C/Swift 示例 |
| `Modules/DockZeroSlot/` | 基于 SDK v1 重构的 Dock 槽位折叠模块（`DockZeroSlotModule.c`、`DockZeroSlotProbe.js`、`module.json`） |
| `Modules/WindowEnhancer/` | 非 Dock Cocoa SDK v1 参考插件（`WindowEnhancerModule.c`、`WindowEnhancerProbe.js`、`verify_window_enhancer.py`、`module.json`） |
| `Modules/DockSpaceObserver/` | 只读 C++/ObjC++ 当前桌面窗口观察器（`space-observer`），支持普通桌面（`type=0`）与原生全屏（`type=4`），带 WindowServer 只读兜底 |
| `Verification/ZeroSlotFixture/` | 非激活可控测试宿主、非目标槽位漂移校准验证脚本与只读 `DockTileInspector` |
| `Sources/Preflight/` | 只读系统策略与宿主签名/CDHash 预检工具（`build/ew-preflight`） |
| `Sources/Catalog/` | 离线旧 MacForge `packages.plist` → schema v1 JSON 元数据导入工具（`build/mf-catalog`） |
| `Packaging/homebrew/macfoundry.rb` | 指向 GitHub Releases 的 Homebrew Formula |
| `.github/workflows/` | GitHub Actions 持续集成（`ci.yml`）与标签发布打包（`release.yml`）流水线 |
| `Tests/` | 离线与 macOS 单元测试（准入、守护、策略、LaunchAgent、CLI、SDK v1 Hook、SwiftUI 应用、模块工具链、发布打包、开源卫生守卫） |

## 发布打包与离线校验

```sh
# 构建签名 MacFoundry.app 并生成确定性 tar.gz、hdiutil 验真的 DMG、SHA256SUMS.txt 与 Homebrew Formula
make verify-manager-app
python3 Scripts/package_release.py --version v0.2.0 --output-dir build/release-v0.2.0 --include-app build/manager-app/MacFoundry.app --homebrew-out Packaging/homebrew/macfoundry.rb --json

# 离线验证全部单元测试与开源卫生（不触碰正在运行的 Dock）
make check-runtime check-daemon check-policy-and-service check-ewctl check-sdk-v1-hooks check-menubar-app check-module-toolchain check-packaging check-oss-hygiene
```

## 已验证范围与已知边界

- **单显示器桌面拓扑**：`DockSpaceObserver` 当前覆盖单显示器下的普通桌面（`type=0`）和原生全屏 Space（`type=4`）；遇到不支持的多屏或未知 Space 类型时保守输出 `unknown`，不猜测隐藏。
- **日常边缘场景、非 Dock 插件与稳定性保障**：已在 Apple Silicon macOS 上实测验证 `WindowEnhancer` 非 Dock `NSWindow` 标题 swizzle / `getpid` C 符号拦截 / 热配置 / SIGSEGV 崩溃隔离 / 卸载 100% 还原、`DockZeroSlot` SDK v1 原版 Dock 5 态闭环、`Cmd+H`（`unknown` 0ms 取消/恢复）、`8×60ms` 高频开关窗防抖、隐藏态退出/重开竞态防护、真实系统 `TextEdit` 折叠/还原，以及 60 秒混合浸泡与 `space-observer` 异常退出自动拉起。
- **原版 Dock 版本依赖**：`DockZeroSlotModule.c` 在执行任何槽位改动前都会在运行时校验 `DockBar` 类名，但全局 `DockBar` 指针偏移针对已验证的 Apple Dock `2571.1.32.402`（`arm64e`）。未来 macOS 大版本更新后需先复核偏移再重新启用。

## 开源协议与第三方声明

- MacFoundry 采用 **Mozilla Public License Version 2.0（MPL-2.0）** 开源，完整正文见 [LICENSE](LICENSE)。
- 运行时外部附加后端采用固定版本 **Frida Core / Gum `17.27.5`**（**wxWindows Library Licence 3.1**），由用户通过 `Verification/Frida/requirements-arm64.txt`（带 SHA-256 哈希校验）安装在本地隔离 venv，仓库本身不打包分发 Frida 二进制。
- `Sources/Catalog/` 仅兼容旧 MacForge `packages.plist` 目录元数据格式，不承诺运行或兼容旧插件二进制 ABI。

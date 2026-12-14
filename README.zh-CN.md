[English](README.md) | 简体中文 | [架构说明](docs/ARCHITECTURE.md) | [安全模型](docs/SECURITY.md) | [模块 SDK](SDK/README.md)

# MacFoundry

> 面向 Apple Silicon macOS 的现代 MacForge 继任者与插件框架（原原型代号 *ExtensionWorkbench*），采用 MPL-2.0 开源协议。
>
> 开源仓库：<https://github.com/jiwangyihao/MacFoundry>

**MacFoundry** 是运行在普通用户态、严格默认拒绝（fail-closed）的 Apple Silicon macOS 进程扩展框架、声明式 SDK v1 模块工具链与运行平台。其内置参考模块 **DockZeroSlot** 在保留苹果原版 Dock、不新增第二条任务栏、且不要求各应用主动适配的前提下，实现类似 Windows 的“当前桌面有窗口才占位”规则——未固定应用在当前桌面无打开窗口时真正收回 Dock 槽位（相邻图标补位、Dock 宽度收缩），打开窗口或切回对应桌面时立即恢复。

## 核心安全前提与红线

- **普通用户态运行，无需 `sudo` 或 root 守护进程**：仅使用当前登录用户自己的 LaunchAgent（`gui/$(id -u)`）。
- **保持 Authenticated Root（SSV）、Kext Signing 与 Kernel Integrity 开启**：绝不修改磁盘上的 `/System/Library/CoreServices/Dock.app` 或任何受封印的系统卷文件。
- **必须由机主显式放开系统调试前提**：在 Apple Silicon 上附加到苹果原版 Dock，需要机主自行在 macOS 恢复模式放开 SIP Debugging Restrictions（如 `csrutil enable --without debug --without fs --without nvram`），并在 `kern.bootargs` 配置 `-arm64e_preview_abi` 以加载自定义 `arm64e` 原生模块。
- **两道独立准入门槛（fail-closed）**：
  - **门槛 1（`env_opt_in`）**：持久化机主环境开关（`0600` 原子写入 JSON 账本，默认 `false`）。
  - **门槛 2（模块 × 目标 × 实时 SHA-256）**：精确绑定 `(module_id, target_bundle_id, code_sha256)`，拒绝通配符 `*`，并在附加前再次重算校验（防 TOCTOU）。
- **安装绝不静默注入**：`macfoundry install` 与 `macfoundry install-module` 均保持严格 fail-closed（`env_opt_in=false`，新装模块默认未批准且未启用），直到机主显式批准并启用。
- **11 项受保护日常应用 + 非对称防抖**：默认保护访达、Dock、终端、微信、Edge、Tern、iTerm2、系统设置等应用不被隐藏；隐藏动作默认延迟 `250ms`（`hide_debounce_ms`），期间收到 `show` 或 `unknown`（如 `Cmd+H` 隐藏应用）时 **0ms 立即取消/恢复**，避免闪动与误隐藏。

## 快速上手（`Scripts/macfoundry`）

`Scripts/macfoundry` 为主 CLI 入口（同时保留 `Scripts/ewctl` 指向 `macfoundry` 的向后兼容软链；环境变量优先支持 `MF_*` 并向后兼容 `EW_*`）。所有子命令均支持 `--json` 机器可读输出。

### 1. 前置准备

- Apple Silicon Mac，已安装 Xcode Command Line Tools（`xcode-select --install`）。
- 已按上述安全红线放开 SIP Debugging Restrictions、保持 **Authenticated Root 开启**、配置 `-arm64e_preview_abi`（运行 `./Scripts/macfoundry doctor` 一键体检）。
- 创建带哈希校验的固定版 Frida `17.27.5` 虚拟环境：

```sh
python3 -m venv build/frida-verify-venv
build/frida-verify-venv/bin/python -m pip install --only-binary=:all: --require-hashes \
  -r Verification/Frida/requirements-arm64.txt
```

### 2. 核心服务运维命令（`Scripts/macfoundry`）

```sh
# 1. 只读体检：检查架构/系统版本、SIP、Authenticated Root、boot-args、clang、Frida venv、核心二进制、原版 Dock 身份与双门槛
./Scripts/macfoundry doctor

# 2. 按需编译、初始化默认安全策略（11 项受保护名单 + 250ms 防抖）、安装并校验用户级 LaunchAgent plist（fail-closed，不注入）
./Scripts/macfoundry install

# 3. 显式启用门槛 1 + 现算 Probe/Dylib SHA-256 批准给 com.apple.dock + 启动 LaunchAgent
./Scripts/macfoundry enable

# 4. 查看 LaunchAgent、Dock PID、当前隐藏槽位、防抖毫秒数、重启/observer 计数与 RSS
./Scripts/macfoundry status

# 5. 管理排除名单或调整非对称隐藏防抖毫秒数（0..5000）
./Scripts/macfoundry policy
./Scripts/macfoundry policy --add-exclude com.example.KeepInDock --hide-debounce-ms 300
./Scripts/macfoundry policy --remove-exclude com.example.KeepInDock

# 6. 优雅停服并关闭门槛 1（立即恢复全部被隐藏 Dock 槽位，保留安装文件）
./Scripts/macfoundry disable

# 7. 一键应急安全回滚（env-disable → bootout → 删除 plist → 核验原版 Dock AX 健康）
./Scripts/macfoundry rollback

# 8. 停服并移除 LaunchAgent plist（加 --purge-state 同步清理运行态与日志）
./Scripts/macfoundry uninstall --purge-state
```

### 3. 声明式模块开发与管理工具链

通过统一 CLI 创建、编译（`arm64e`、零 ObjC 类段）、签名、安装、批准、热配置与卸载独立 SDK v1 模块（`module.json` schema v1）：

```sh
# 生成开箱可编译的 C / Objective-C / Swift SDK v1 模块脚手架
./Scripts/macfoundry new-module org.example.my_mod --dir ./my-mod --lang c --target com.apple.TextEdit

# 编译 arm64e dylib、ad-hoc 签名、校验 codesign 与零 ObjC 类段，输出 SHA-256
./Scripts/macfoundry build-module ./my-mod

# 校验 module.json、严格 codesign 与 conflictPolicy 后装入注册表（默认未批准、未启用）
./Scripts/macfoundry install-module ./my-mod

# 按磁盘现算 SHA-256 写入准入账本并启用模块
./Scripts/macfoundry approve org.example.my_mod
./Scripts/macfoundry toggle-module org.example.my_mod --on

# 查询模块列表、校验并热下发 config.json（支持本地 UNIX Socket / 0600 原子文件 IPC）、查看状态
./Scripts/macfoundry list-modules --json
./Scripts/macfoundry module-config org.example.my_mod --set-json '{"pollIntervalMs": 500}'
./Scripts/macfoundry module-status org.example.my_mod

# 撤销批准（自动停用）或彻底卸载模块
./Scripts/macfoundry revoke org.example.my_mod
./Scripts/macfoundry uninstall-module org.example.my_mod
```

## 架构概览

```mermaid
flowchart LR
  CLI["Scripts/macfoundry（ewctl 兼容软链）"] --> Gates["AdmissionStore（门槛 1 + 门槛 2）"]
  CLI --> Reg["ModuleRegistry + manifest.py + AF_UNIX IPC"]
  CLI --> Policy["ZeroSlotPolicyStore（11 项默认保护 + 250ms 防抖）"]
  CLI --> LA["LaunchAgentManager（gui/$UID，无 sudo）"]
  LA --> Daemon["ReconcileDaemon + FridaPersistentBackend"]
  Gates --> Daemon
  Policy --> Daemon
  Preflight["build/ew-preflight（只读身份预检）"] --> Daemon
  Obs["Modules/DockSpaceObserver（AX + WindowServer 双模式）"] -->|"show / hide / unknown JSONL"| Daemon
  Daemon -->|"非对称防抖 + Frida 17.27.5"| Probe["DockZeroSlotProbe.js"]
  Probe -->|"dlopen / dlclose"| Dylib["libew_dock_zero_slot_arm64e.dylib（纯 C）"]
  Dylib -->|"DockAnimationThread 串行队列"| Dock["苹果原版 com.apple.dock"]
```

详细实现见 [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)，安全模型与应急回滚手册见 [docs/SECURITY.md](docs/SECURITY.md)。

## 仓库目录与组件

| 路径 | 职责 |
|---|---|
| `Scripts/macfoundry` | 面向最终用户与开发者的主 CLI（`Scripts/ewctl` 为兼容软链） |
| `Scripts/package_release.py` | 可复现发布打包器（`MacFoundry-<ver>-macos-arm64.{tar.gz,dmg}`、`SHA256SUMS.txt`、Homebrew Formula） |
| `Runtime/ew_framework/` | 双门槛准入账本、声明式 `manifest.py`、模块注册表 `registry.py`、`ipc.py`、`scaffold.py`、Zero-Slot 策略库、协调守护与 LaunchAgent 管理器 |
| `Modules/DockSpaceObserver/` | 只读 C++/ObjC++ 当前桌面窗口观察器（`space-observer`），支持普通桌面（`type=0`）与原生全屏（`type=4`），带 WindowServer 只读兜底 |
| `Verification/DockZeroSlot/` | 纯 C `arm64e` Dock 槽位折叠模块（`DockZeroSlotModule.c`）与 Frida 装载脚本（`DockZeroSlotProbe.js`） |
| `Verification/ZeroSlotFixture/` | 非激活可控测试宿主、非目标槽位漂移校准验证脚本与只读 `DockTileInspector` |
| `Sources/Preflight/` | 只读系统策略与宿主签名/CDHash 预检工具（`build/ew-preflight`） |
| `Sources/Catalog/` | 离线旧 MacForge `packages.plist` → schema v1 JSON 元数据导入工具（`build/mf-catalog`） |
| `Packaging/homebrew/macfoundry.rb` | 指向 GitHub Releases 的 Homebrew Formula |
| `.github/workflows/` | GitHub Actions 持续集成（`ci.yml`）与标签发布打包（`release.yml`）流水线 |
| `SDK/` | 独立零内依赖 C ABI v1 模块 SDK（`SDK/include/ew_module_sdk.h`）与 `arm64e` 示例 |
| `Tests/` | 离线与 macOS 单元测试（准入、守护、策略、LaunchAgent、CLI、模块工具链、发布打包、SDK 契约、开源卫生守卫） |

## 发布打包与离线校验

```sh
# 生成确定性 tar.gz、hdiutil 验真的 macOS DMG、SHA256SUMS.txt 与 Homebrew Formula
python3 Scripts/package_release.py --version v0.2.0 --output-dir build/release --homebrew-out Packaging/homebrew/macfoundry.rb --json

# 离线验证全部单元测试与开源卫生（不触碰正在运行的 Dock）
make check-runtime check-daemon check-policy-and-service check-ewctl check-module-toolchain check-packaging check-oss-hygiene
```

## 已验证范围与已知边界

- **单显示器桌面拓扑**：`DockSpaceObserver` 当前覆盖单显示器下的普通桌面（`type=0`）和原生全屏 Space（`type=4`）；遇到不支持的多屏或未知 Space 类型时保守输出 `unknown`，不猜测隐藏。
- **日常边缘场景与稳定性保障**：已在原版 Apple Dock 上覆盖 `Cmd+H` 隐藏应用（`unknown` 0ms 取消/恢复、零误隐藏）、`8×60ms` 高频开关窗防抖、隐藏态退出/重开竞态防护、真实系统 `TextEdit` 折叠/还原，以及 60 秒混合浸泡与 `space-observer` 异常退出自动拉起。
- **原版 Dock 版本依赖**：`DockZeroSlotModule.c` 在执行任何槽位改动前都会在运行时校验 `DockBar` 类名，但全局 `DockBar` 指针偏移针对已验证的 Apple Dock `2571.1.32.402`（`arm64e`）。未来 macOS 大版本更新后需先复核偏移再重新启用。

## 开源协议与第三方声明

- MacFoundry 采用 **Mozilla Public License Version 2.0（MPL-2.0）** 开源，完整正文见 [LICENSE](LICENSE)。
- 运行时外部附加后端采用固定版本 **Frida Core / Gum `17.27.5`**（**wxWindows Library Licence 3.1**），由用户通过 `Verification/Frida/requirements-arm64.txt`（带 SHA-256 哈希校验）安装在本地隔离 venv，仓库本身不打包分发 Frida 二进制。
- `Sources/Catalog/` 仅兼容旧 MacForge `packages.plist` 目录元数据格式，不承诺运行或兼容旧插件二进制 ABI。

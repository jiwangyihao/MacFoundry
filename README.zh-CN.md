[English](README.md) | 简体中文 | [架构说明](docs/ARCHITECTURE.md) | [安全模型](docs/SECURITY.md) | [模块 SDK](SDK/README.md)

# ExtensionWorkbench

面向 Apple Silicon macOS 的普通用户态、默认拒绝（fail-closed）进程扩展框架，内置参考模块 **DockZeroSlot**：在保留苹果原版 Dock、不新增第二条任务栏、且不要求各应用主动适配的前提下，实现类似 Windows 的“当前桌面有窗口才占位”规则——未固定的应用在当前桌面没有打开窗口时真正收回 Dock 槽位（相邻图标补位、Dock 宽度收缩），打开窗口或切回有窗口的桌面时立即恢复。

## 核心安全前提与红线

- **普通用户态运行，无需 `sudo` 或 root 守护进程**：仅使用当前登录用户自己的 LaunchAgent（`gui/$(id -u)`）。
- **保持 Authenticated Root（SSV）、Kext Signing 与 Kernel Integrity 开启**：绝不修改磁盘上的 `/System/Library/CoreServices/Dock.app` 或任何受封印的系统卷文件。
- **必须由机主显式放开系统调试前提**：在 Apple Silicon 上附加到苹果原版 Dock，需要机主自行在 macOS 恢复模式放开 SIP Debugging Restrictions（如 `csrutil enable --without debug --without fs --without nvram`），并在 `kern.bootargs` 配置 `-arm64e_preview_abi` 以加载自定义 `arm64e` 原生模块。
- **两道独立准入门槛（fail-closed）**：
  - **门槛 1（`env_opt_in`）**：持久化机主环境开关（`0600` 原子写入 JSON 账本，默认 `false`）。
  - **门槛 2（模块 × 目标 × 实时 SHA-256）**：精确绑定 `(module_id, target_bundle_id, code_sha256)`，拒绝通配符 `*`，并在附加前再次重算校验（防 TOCTOU）。
- **安装绝不静默注入**：`ewctl install` 仅构建本地产物、初始化安全策略并校验 LaunchAgent plist，保持 `env_opt_in=false` 与 0 次附加；只有显式运行 `ewctl enable` 后才启动。
- **11 项受保护日常应用 + 非对称防抖**：默认保护访达、Dock、终端、微信、Edge、Tern、iTerm2、系统设置等应用不被隐藏；隐藏动作默认延迟 `250ms`（`hide_debounce_ms`），期间收到 `show` 或 `unknown`（如 `Cmd+H` 隐藏应用）时 **0ms 立即取消/恢复**，避免闪动与误隐藏。

## 快速上手（`Scripts/ewctl`）

### 1. 前置准备

- Apple Silicon Mac，已安装 Xcode Command Line Tools（`xcode-select --install`）。
- 已按上述安全红线放开 SIP Debugging Restrictions、保持 **Authenticated Root 开启**、配置 `-arm64e_preview_abi`（可用 `Scripts/ewctl doctor` 一键检查）。
- 创建带哈希校验的固定版 Frida `17.27.5` 虚拟环境：

```sh
python3 -m venv build/frida-verify-venv
build/frida-verify-venv/bin/python -m pip install --only-binary=:all: --require-hashes \
  -r Verification/Frida/requirements-arm64.txt
```

### 2. 一键运维命令（`Scripts/ewctl`）

所有子命令均支持 `--json` 机器可读输出：

```sh
# 1. 只读体检：检查系统架构/版本、SIP、Authenticated Root、boot-args、clang、Frida venv、
#    核心二进制、原版 Dock 身份、两道准入与策略状态，缺项给出明确修复指引
./Scripts/ewctl doctor

# 2. 按需编译工具/模块、初始化默认安全策略（11 项受保护名单 + 250ms 非对称防抖）、
#    安装并 plutil -lint 校验用户级 LaunchAgent plist（保持 fail-closed，不注入）
./Scripts/ewctl install

# 3. 显式启用门槛 1 + 现场计算 Probe/Dylib SHA-256 批准给 com.apple.dock + 启动 LaunchAgent
./Scripts/ewctl enable

# 4. 统一查看 LaunchAgent 状态、受控 Dock PID、当前隐藏槽位、防抖毫秒数、
#    Dock 重启再准入次数、observer 自动恢复次数、内存占用（RSS）与双门槛状态
./Scripts/ewctl status

# 5. 查看/增删用户排除名单或调整非对称防抖毫秒数（0..5000）
./Scripts/ewctl policy
./Scripts/ewctl policy --add-exclude com.example.KeepInDock --hide-debounce-ms 300
./Scripts/ewctl policy --remove-exclude com.example.KeepInDock

# 6. 优雅停服并关闭门槛 1（立即恢复全部被隐藏 Dock 槽位，保留安装文件）
./Scripts/ewctl disable

# 7. 一键应急安全回滚（env-disable → bootout → 删除 plist → 核验原版 Dock AX 健康）
./Scripts/ewctl rollback

# 8. 停服并移除 LaunchAgent plist（加 --purge-state 同步清理运行态与日志）
./Scripts/ewctl uninstall --purge-state
```

仓库同样提供 `Makefile` 快捷目标（`make ewctl-doctor` / `ewctl-install` / `ewctl-enable` / `ewctl-status` / `ewctl-disable` / `ewctl-rollback` / `ewctl-uninstall`）以及向后兼容包装脚本 `Scripts/ew-dock-service.sh`。

## 架构概览

```mermaid
flowchart LR
  CLI["Scripts/ewctl / ew_framework CLI"] --> Gates["AdmissionStore（门槛 1 + 门槛 2）"]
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

详细实现与数据流见 [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)，安全边界与应急回滚手册见 [docs/SECURITY.md](docs/SECURITY.md)。

## 仓库目录与组件

| 路径 | 职责 |
|---|---|
| `Scripts/ewctl` | 面向最终用户的一键运维 CLI（`doctor`/`install`/`enable`/`disable`/`status`/`rollback`/`uninstall`/`policy`） |
| `Runtime/ew_framework/` | 双门槛准入账本、Zero-Slot 策略库、常驻协调守护（非对称防抖 + observer 崩溃自拉起）、用户级 LaunchAgent 管理器与 `ewctl` 控制器 |
| `Modules/DockSpaceObserver/` | 只读 C++/ObjC++ 当前桌面窗口观察器（`space-observer`），支持普通桌面（`type=0`）与原生全屏（`type=4`），带 WindowServer 只读兜底 |
| `Verification/DockZeroSlot/` | 纯 C `arm64e` Dock 槽位折叠模块（`DockZeroSlotModule.c`）与 Frida 装载脚本（`DockZeroSlotProbe.js`） |
| `Verification/ZeroSlotFixture/` | 非激活可控测试宿主（`ZeroSlotFixture.app`、`ZeroSlotFixtureB.app`）与只读 `DockTileInspector` |
| `Sources/Preflight/` | 只读系统策略与宿主签名/CDHash 预检工具（`build/ew-preflight`） |
| `Sources/Catalog/` | 离线 MacForge `packages.plist` → schema v1 JSON 元数据导入工具（`build/mf-catalog`） |
| `Native/` | 协作式 AppKit 宿主示例（`ExtensionWorkbench.app`）及两个内嵌窗口动作模块 |
| `SDK/` | 独立零内依赖 C ABI v1 模块 SDK（`SDK/include/ew_module_sdk.h`）与 `arm64e` 示例 |
| `Tests/` | 离线单元测试（准入、守护、策略、LaunchAgent、`ewctl`、非对称防抖、SDK 契约、开源卫生守卫） |

## 第三方模块 SDK

无需依赖 ExtensionWorkbench 内部源码即可编写独立 `arm64e` 模块，3 步上手指南见 [SDK/README.md](SDK/README.md)：

```sh
make -C SDK/examples/minimal_observer
make -C SDK/examples/minimal_observer verify
```

## 已验证范围与已知边界

- **单显示器桌面拓扑**：`DockSpaceObserver` 当前覆盖单显示器下的普通桌面（`type=0`）和原生全屏 Space（`type=4`）；遇到不支持的多屏或未知 Space 类型时保守输出 `unknown`，不猜测隐藏。
- **日常边缘场景与稳定性保障**：已在原版 Apple Dock 上覆盖 `Cmd+H` 隐藏应用（`unknown` 0ms 取消/恢复、零误隐藏）、`8×60ms` 高频开关窗防抖（250ms 非对称防抖零闪动）、隐藏态退出/重开竞态防护（模块绑定 PID 与 `CPSProcessSerNum` 自动清理失效槽位）、真实系统 `TextEdit` 折叠/还原，以及 60 秒混合浸泡与 `space-observer` 异常退出自动拉起。
- **原版 Dock 版本依赖**：`DockZeroSlotModule.c` 在执行任何槽位改动前都会在运行时校验 `DockBar` 类名，但全局 `DockBar` 指针偏移针对已验证的 Apple Dock `2571.1.32.402`（`arm64e`）。未来 macOS 大版本更新后需先复核偏移再重新启用。
- **离线测试**：运行 `make check-runtime check-daemon check-policy-and-service check-ewctl check-oss-hygiene`（或在 macOS 上运行 `Scripts/mac_regression.py --mode offline --skip-sync --managed-dir "$PWD"`），全过程不附加、不触碰正在运行的 Dock。

## 开源协议与第三方声明

- 本项目采用 **Mozilla Public License Version 2.0（MPL-2.0）** 开源，完整正文见 [LICENSE](LICENSE)。
- 运行时外部附加后端采用固定版本 **Frida Core / Gum `17.27.5`**（**wxWindows Library Licence 3.1**），由用户通过 `Verification/Frida/requirements-arm64.txt`（带 SHA-256 哈希校验）安装在本地隔离 venv，仓库本身不打包分发 Frida 二进制。
- `Sources/Catalog/` 仅兼容旧 MacForge `packages.plist` 目录元数据格式，不承诺运行或兼容旧插件二进制 ABI。

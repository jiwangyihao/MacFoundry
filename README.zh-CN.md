<div align="center">
  <img src="docs/assets/macfoundry-hero.svg" alt="MacFoundry — 专为 Apple Silicon 打造的现代 macOS 原生进程扩展框架与插件 SDK" width="100%" />

  <p><strong><em>专为 Apple Silicon 打造的现代 macOS 原生进程扩展框架与插件 SDK。</em></strong></p>

  <p>
    <img src="https://img.shields.io/badge/macOS-14%2B%20Apple%20Silicon-0A84FF?style=for-the-badge&amp;logo=apple&amp;logoColor=white" alt="macOS 14+ Apple Silicon" />
    <img src="https://img.shields.io/badge/Release-v0.2.0-10B981?style=for-the-badge" alt="Release v0.2.0" />
    <img src="https://img.shields.io/badge/License-MPL--2.0-8B5CF6?style=for-the-badge" alt="License MPL-2.0" />
    <img src="https://img.shields.io/badge/Zero_sudo-SSV_Intact-0EA5E9?style=for-the-badge" alt="无 sudo · 保留 Authenticated Root" />
    <img src="https://img.shields.io/badge/SwiftUI_%2B_ABI_v1-C%2FObjC%2FSwift-F59E0B?style=for-the-badge&amp;logo=swift&amp;logoColor=white" alt="SwiftUI + C/ObjC/Swift ABI v1" />
  </p>

  <p>
    <a href="README.md">English</a> &nbsp;·&nbsp; <strong>简体中文</strong>
  </p>

  <p>
    <a href="#核心特性">核心特性</a> &nbsp;·&nbsp;
    <a href="#dockzeroslot-效果演示">DockZeroSlot</a> &nbsp;·&nbsp;
    <a href="#三步快速安装">快速安装</a> &nbsp;·&nbsp;
    <a href="#30-秒写出你的第一个插件">编写插件</a> &nbsp;·&nbsp;
    <a href="docs/ARCHITECTURE.md">架构设计</a> &nbsp;·&nbsp;
    <a href="docs/SECURITY.md">安全与回滚</a>
  </p>

  <br />

  <img src="docs/assets/macfoundry-app-showcase.png" alt="MacFoundry.app 原生 SwiftUI 管理应用 — 模块管理与环境诊断" width="940" />
</div>

---

## DockZeroSlot 效果演示

直接为 **Apple 原版程序坞（Dock）** 赋予 Windows 风格的**当前桌面窗口语义**——不替换任务栏、不重启 Dock、不留空白洞。

<div align="center">
  <img src="docs/assets/dock-zeroslot-showcase.svg" alt="DockZeroSlot 效果对比 — Apple 原版 Dock 零窗口平滑塌缩" width="940" />
</div>

---

## 核心特性

<table>
  <tr>
    <td width="50%" valign="top">
      <h3>原生 <code>arm64e</code> · 零 <code>sudo</code> · 保留系统卷完整</h3>
      <p>全程以普通登录用户（<code>gui/$UID</code> LaunchAgent）运行，始终保持 <strong>Authenticated Root</strong>、<strong>Kext Signing</strong> 与<strong>内核完整性</strong>开启，绝不修改 <code>/System</code>。</p>
    </td>
    <td width="50%" valign="top">
      <h3>通用 Hook SDK v1（C / ObjC / Swift）</h3>
      <p>独立 <code>MacFoundrySDK.h</code> 提供 PAC 兼容的 ObjC Swizzle、Mach-O GOT/<code>__auth_got</code> C 符号拦截、LIFO 零残桩 <code>dlclose()</code> 与线程级 <code>SIGSEGV</code> 崩溃隔离。</p>
    </td>
  </tr>
  <tr>
    <td width="50%" valign="top">
      <h3>原生 SwiftUI 菜单栏应用与一键安全回滚</h3>
      <p><code>MacFoundry.app</code> 集成环境诊断、显式 SHA-256 双门槛审批弹窗、防抖与排除名单配置、实时日志查看，以及顶栏常驻的<strong>一键安全模式与应急回滚</strong>。</p>
    </td>
    <td width="50%" valign="top">
      <h3>开箱即用的双参考插件</h3>
      <p>内置 <strong><code>DockZeroSlot</code></strong>（原版 Dock 当前桌面零槽位平滑塌缩 + <code>Cmd+H</code> 零误隐藏）与 <strong><code>WindowEnhancer</code></strong>（非 Dock Cocoa 窗口 Swizzle 与 C 符号拦截）。</p>
    </td>
  </tr>
</table>

---

## 三步快速安装

### 方式 A — 下载 `MacFoundry.app` 安装包（DMG）

前往 [GitHub Releases](https://github.com/jiwangyihao/MacFoundry/releases) 下载 **`MacFoundry-v0.2.0-macos-arm64.dmg`**，将 **`MacFoundry.app`** 拖入 `/Applications` 即可启动。

### 方式 B — Homebrew 安装

```sh
brew install --formula Packaging/homebrew/macfoundry.rb
```

### 方式 C — 命令行 3 步启用（源码）

```sh
./Scripts/macfoundry doctor    # 诊断 SIP 调试限制、SSV、arm64e 启动参数、工具链与 Dock 状态
./Scripts/macfoundry install   # 编译核心 arm64e 产物并安全安装 LaunchAgent（默认不注入）
./Scripts/macfoundry enable    # 显式完成双门槛 SHA-256 批准并启动守护
```

> 随时一键恢复干净的原版 Dock：`./Scripts/macfoundry rollback --json`

<details>
<summary><strong>Apple Silicon 宿主环境前提（一次性 Recovery Mode 配置）</strong></summary>

向 `com.apple.dock` 等 Apple 签名进程加载模块需要机主仅放宽 SIP 调试/文件系统/NVRAM 限制，同时**保持 Authenticated Root 开启**：

1. 关机长按电源进入 **macOS 恢复模式 → 实用工具 → 终端**，执行：
   ```sh
   csrutil enable --without debug --without fs --without nvram
   nvram boot-args="-arm64e_preview_abi"
   ```
2. 正常重启后执行 `./Scripts/macfoundry doctor`，确认 `Authenticated Root status: enabled`。
3. 按 `Verification/Frida/requirements-arm64.txt` 一次性安装哈希锁定的普通用户 Frida 虚拟环境。完整安全边界与恢复默认命令见 [docs/SECURITY.md](docs/SECURITY.md)。

</details>

---

## 30 秒写出你的第一个插件

每个 MacFoundry 插件均直接面向 `SDK/include/MacFoundrySDK.h` 编译为独立 `arm64e` dylib——零宿主源码耦合、零 ObjC 类段、卸载即 LIFO 完整还原：

```c
#include <MacFoundrySDK.h>

EW_DEFINE_MODULE_V1("org.example.title_tag", "1.0.0", "You", "MPL-2.0",
                    "com.apple.TextEdit", EW_CAP_HOOK_WINDOW, "Prefix window titles")

static ew_hook_registry_t g_hooks;
static void (*g_orig_set_title)(id, SEL, id) = NULL;

static void hooked_set_title(id self, SEL _cmd, id title) {
    g_orig_set_title(self, _cmd, title); /* 在崩溃隔离保护下安全扩展 */
}

EW_SDK_EXPORT int ew_module_enable_v1(const char *config_json) {
    (void)config_json;
    ew_hook_registry_init(&g_hooks);
    return ew_hook_objc_swizzle(&g_hooks, "NSWindow", "setTitle:", false,
                                (IMP)hooked_set_title, (IMP *)&g_orig_set_title, NULL);
}

EW_SDK_EXPORT int ew_module_unload_v1(void) {
    return ew_hooks_revert_all(&g_hooks); /* 严格 LIFO 逆序还原 -> 彻底 dlclose() */
}
```

3 条命令完成脚手架创建、编译签名与审批启用：

```sh
./Scripts/macfoundry new-module org.example.title_tag --dir ./title-tag --lang c --target com.apple.TextEdit
./Scripts/macfoundry build-module ./title-tag
./Scripts/macfoundry install-module ./title-tag && ./Scripts/macfoundry approve org.example.title_tag && ./Scripts/macfoundry toggle-module org.example.title_tag --on
```

---

## 文档与开源协议

- **[架构设计（Architecture）](docs/ARCHITECTURE.md)** — 双门槛准入、`space-observer`、SDK v1 底层原理与打包。
- **[安全模型与回滚（Security）](docs/SECURITY.md)** — 威胁边界、11 个日常应用保护名单与应急回滚手册。
- **[插件 SDK 参考（SDK）](SDK/README.md)** — C / ObjC / Swift ABI v1 符号、Hook 原语与崩溃隔离。
- **开源协议：** [Mozilla Public License 2.0 (MPL-2.0)](LICENSE)。

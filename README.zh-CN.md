<div align="center">

<p>
  <a href="README.md">English</a> &nbsp;·&nbsp; <strong>简体中文</strong> &nbsp;·&nbsp; <a href="LICENSE">MPL-2.0</a>
</p>

<h1>
  <img src="docs/assets/macfoundry-wordmark.svg" alt="MacFoundry · Apple Silicon · macOS 14+ · v0.2.1" width="420" />
</h1>

<p>
  <strong>面向 macOS 的扩展框架，提供原生管理器和插件 SDK。</strong>
</p>

<p>
  <img src="docs/assets/macfoundry-app-showcase.png" alt="MacFoundry 的模块列表显示 DockZeroSlot 和 WindowEnhancer，后方是环境诊断窗口。" width="820" />
</p>

<p>
  <sub>隔离状态模式（<strong>Isolated State Mode</strong>）下的模块列表和环境诊断。</sub>
</p>

</div>

- **核心特性**：MacFoundry.app 在同一窗口中汇集了模块列表、环境诊断和活动日志。
- **快速上手**：模块列表中的每张卡片都显示模块的版本、目标应用和批准状态。
- **插件 SDK**：支持用 C、Objective-C 或 Swift 开发插件。

> **系统要求：** v0.2.1 适用于运行 macOS 14 或更高版本的 Apple Silicon Mac。Authenticated Root 保持开启，但框架所需的系统完整性保护（SIP）配置比 macOS 默认配置更宽松。

## 安装与使用

**DMG** — 前往 [Releases](https://github.com/jiwangyihao/MacFoundry/releases) 下载 `MacFoundry-v0.2.1-macos-arm64.dmg`，将 `MacFoundry.app` 拖入 `/Applications`。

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

## 系统前提

- Apple Silicon Mac（macOS 14+），已安装 Xcode Command Line Tools（`xcode-select --install`）。
- 在 macOS 恢复模式终端执行以下两条命令并重启（Authenticated Root 保持开启）：

```sh
csrutil enable --without debug --without fs --without nvram
nvram boot-args="-arm64e_preview_abi"
```

## 编写插件

```c
#include <MacFoundrySDK.h>

static ew_hook_registry_t g_hooks;
static void (*g_orig_set_title)(id, SEL, id);

static void hooked_set_title(id self, SEL _cmd, id title) {
    g_orig_set_title(self, _cmd, title);
}

EW_SDK_EXPORT int ew_module_enable_v1(const char *config_json) {
    (void)config_json;
    ew_hook_registry_init(&g_hooks);
    return ew_hook_objc_swizzle(&g_hooks, "NSWindow", "setTitle:", false,
                                (IMP)hooked_set_title, (IMP *)&g_orig_set_title, NULL);
}

EW_SDK_EXPORT int ew_module_disable_v1(void) {
    return ew_hooks_revert_all(&g_hooks);
}
```

通过 CLI 生成、编译并加载模块（支持 `--lang c|objc|swift`）：

```sh
macfoundry new-module com.example.my-mod --dir ./my-mod --lang c --target com.apple.TextEdit
macfoundry build-module ./my-mod
macfoundry install-module ./my-mod
macfoundry approve com.example.my-mod && macfoundry toggle-module com.example.my-mod --on
```

完整的系统进程模块实例见 [`Modules/DockZeroSlot`](Modules/DockZeroSlot)（在原版 Dock 中按当前桌面窗口状态自动显隐未固定应用），Hook API 见 [`SDK/README.md`](SDK/README.md)，内部实现见 [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md)。

## License

[MPL-2.0](LICENSE)

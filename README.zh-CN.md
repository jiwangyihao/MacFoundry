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

构建 Manager 时，通过 `CODESIGN_IDENTITY` 选择本机已有的有效代码签名身份，再执行 `make manager-app`。身份缺失或歧义会明确失败，不会回退到 ad-hoc。`make deploy-runtime` 仅更新外置 Python Runtime，不编译 Swift、不签主 App，也不修改其内嵌资源。

`make manager-app-unsigned` 无需证书，产物位于 `build/manager-app/unsigned/MacFoundry.app`。推送版本标签或手动运行 **Unsigned release validation** 时，GitHub 托管 macOS 只上传标有 `unsigned-validation` 的工作流校验件，不发布 Release、不生成 Homebrew 配方。

正式发布须从受保护的 `main` 手动运行 **Publish signed release**，输入指向本次提交的已有版本标签。将带 `self-hosted, macOS, ARM64, macfoundry-signing` 标签的专用 runner 组限定给 `main` 上的该工作流，并保护 `macfoundry-signing` 环境。签名机须预先具备有效证书和私钥、Xcode、Python、Ruby、`gh`；在该环境的 Actions 变量中配置 `CODESIGN_IDENTITY` 选择身份，名称本身不是签名凭据。未配置 runner 就不能执行签名，身份缺失会在编译前失败。通过校验的归档、校验和与配方作为新 Release 的附件发布。

`make -f Apps/MacFoundryApp/Makefile verify-sign` 仅只读验证已有包及真实指定要求，不构建、不选择签名身份、不签署，缺包明确失败。产物内容和实际证书未变时，重复 `make manager-app` 不会重新签署；用同一证书的名字或指纹选择，也不会误判成身份变化。

从 ad-hoc 迁移到证书签名，可能需要一次标准辅助功能确认。后续在同 bundle ID、同证书下构建时保持同一指定要求；证书轮换或过期仍可能需要重新复核。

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

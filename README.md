# ExtensionWorkbench

macOS 上的目录迁移和进程扩展示例。`mf-catalog` 只读取 MacForge 的本地 plist，输出版本化 JSON；原生示例只允许在**它自己**的 AppKit 进程中启用随应用构建的示例模块。目录导入和模块执行之间没有自动通路。没有守护进程、网络依赖、root 授权、自动安装或开机启动。它不是可对任意 App 生效的 Xposed，也不接管 Dock。

## 构建

在装有 Xcode Command Line Tools 的 Mac 上，在仓库根目录运行 `make`。产物在 `build/`，不需要安装到 `/Applications`。`make check-catalog` 运行离线的目录兼容性测试。

## 导入一个真实目录

```sh
curl --fail --location 'https://raw.githubusercontent.com/MacEnhance/MacForgeRepo/8cfc36ce41ac1153f99ceb91a80af03834535a45/repo/packages.plist' -o build/macforge-catalog.plist
build/mf-catalog import build/macforge-catalog.plist > build/catalog-v1.json
build/mf-catalog import build/macforge-catalog.plist \
  net.infinite-labs.Afloat me.inket.GlobalNoWindowTitle com.BenTrask.ScrollbarsOnTheLeft
```

下载仅为重现这个样本所需；工具接受本地 XML 或二进制 plist。标准输出为 JSON，错误写入标准错误；未知 ID 或无效目录以非零状态退出，不写部分结果。选择器按**外层目录键**匹配，不将其与内层 `package` 标识混为一谈。结果按 ID 排序。`packageType=unknown` 表示上游没有声明类型；不探测、下载或运行任何包来猜测。`legacyTargets` 保留目标字典及其附加约束，仅用于迁移，不是授权名单。

三个非 Dock 样本、维护者证据、兼容性结论见 [MIGRATION.md](MIGRATION.md)。

## 试用原生扩展示例

示例宿主和插件要求 macOS 14 或更高版本，不用管理员权限。运行 `make native-demo-disabled`，在示例窗口点 **Enable module**，再勾选该功能；`make native-demo` 会预先启用两个模块，但不会预先打开其动作。两个示例都使用 `EWWindowActionV1`，不会读取或改变别的应用的窗口。

`make native-smoke` 会测试默认拒绝、API 版本和目标宿主不匹配，以及执行窗口动作后的真实属性。`make native-snapshot` 另将本应用的内容视图保存为 `build/native-window.png`，无须屏幕录制权限。示例只接收本次构建中固定的两个内嵌 bundle（本地 ad-hoc 签名、固定代码哈希）；这不是第三方插件市场的生产签名策略，也不是对进程内插件的沙箱。

## 框架环境预检（只读，不加载）

```sh
make preflight
./build/ew-preflight                    # 默认观察原版 com.apple.dock
./build/ew-preflight com.apple.finder   # 也可指定一个明确的、正在运行的宿主
make check-preflight
```

`ew-preflight` 输出 schema 1 JSON：系统版本/build、SIP 与 Authenticated Root 的原始查询结果、当前检查进程的辅助功能授权、宿主 PID/启动时间、动态代码签名身份和 CDHash。对默认 Dock 还验证 Apple 签名锚及系统安装路径；名称相同不够。宿主不存在或不唯一、身份读取失败、策略查询失败或格式不明时，输出不完整报告并以 1 退出；通配符、额外参数或未知选项以 2 退出且不输出报告。

**退出码 0 仅表示获得这些观察值，不表示环境已启用、模块已批准或可以注入。** `admission.assessed=false`，`executionEvidence=none`。本工具没有附加、加载、安装、修改策略或授权请求入口；不需要 `sudo`。它不是通用加载器，也没有通过产品的两道准入/进程内执行验收。

`signatureLibraryValidationFlag` 与 `dynamicLibraryValidationFlag` 分别来自签名和运行中的代码状态，可能不同。任一位未设置都不证明库能加载；辅助功能授权也不是 task port 或模块授权。`custom` 不等于完全关闭 SIP，未知格式不会被当作已关闭。进程身份与标志都是一次观察，后续加载前仍须重新核验；本报告不是可长期复用的授权令牌。

社区后端选择和本次实测见 [交接记录](HANDOFF.md#框架开发准备--2026-11-25)。

## Frida 实测工具（不是产品加载入口）

`Verification/Frida/run.py` 保留可复现的自建宿主验证。它只向自己启动的独立 C 进程加载固定的身份脚本，不接受外部 PID，也不向原版 Dock 附加 Frida。目标没有嵌入 SDK 或加载代码；`executable-memory` 样本通过它自己的签名声明 `get-task-allow` 和 `allow-unsigned-executable-memory`。这些是测试样本的权限，不是修改系统安全策略，也不构成任意第三方应用的默认加载许可。

首次建立隔离环境及运行：

```sh
python3 -m venv build/frida-verify-venv
build/frida-verify-venv/bin/python -m pip install --only-binary=:all: --require-hashes \
  -r Verification/Frida/requirements-arm64.txt
make preflight
make -f Verification/Frida/build.mk build/frida-verification/ExecutableMemoryHost
build/frida-verify-venv/bin/python Verification/Frida/run.py --fixture executable-memory
```

验证内容：进程内原生 PID/UID、可执行路径和随机挑战与外部记录相符；卸载后 RPC 被拒绝；会话断开后同一进程继续响应，最后正常退出。JSON 证据保存在 `build/frida-verification/evidence-*.json`。失败也保存报告；不会把自建进程通过当作系统 Dock 通过，也不把脚本卸载当作任意原生插件的完整卸载。

`hardened` 是负对照，需要先构建对应目标；本机已观察到其被代码签名检查终止，正常验证应显式选择上面的 `executable-memory`。可选的 `--query-dock-task-port` 需先构建 `TaskPortProbe`，只向经过 Apple 签名和系统路径核验的真实 Dock 查询控制权并立即释放，不执行远程内存操作或代码加载。管理员条件的查询是单独、经机主授权的一次性操作，脚本不会自行提权。

### 原版 Dock 的一次性身份诊断

`dock_identity.py` 只接受现场核验的当前用户 Apple 原版 `com.apple.dock`，不接受自选 PID、脚本或模块；复用固定的 `IdentityProbe.js`，不安装 Hook。两个显式参数分别确认机主启用本次诊断与批准这份探针的 SHA-256；它们不是生产批准库，也不替代产品的环境/模块两道门槛验收。

```sh
make -f Verification/Frida/build.mk build/frida-verification/TaskPortProbe build/frida-verification/DockHealthProbe
PROBE_SHA=$(shasum -a 256 Verification/Frida/IdentityProbe.js | awk '{print $1}')
build/frida-verify-venv/bin/python Verification/Frida/dock_identity.py \
  --owner-opt-in --approve-probe-sha256 "$PROBE_SHA"
```

开始附加前检查现场签名、路径、UID、PID/启动时间、CDHash、调试环境和响应性，并实际取得、释放 task port。`run.py` 与 `dock_identity.py` 均通过 `frida_cache.py` 在首次导入 Frida/解析 GLib 缓存前创建进程独占短缓存（`/tmp/ew-frida-*`，`0700`，退出即清理并恢复 `XDG_CACHE_HOME`），避免继承长桥缓存路径溢出固定版 Frida 17.27.5 的 256 字节 `dylib_path_storage`，并在证据中记录原长缓存、短缓存与实际解压 `.dylib` 的 UTF-8 字节数。独立父进程监督 Frida 子进程，默认 25 秒截止；中断/超时先回收子进程。正常路径验证进程内随机挑战、原生/运行时 PID、UID、路径；脚本卸载后 RPC 必须拒绝，会话必须断开，前后系统版本/签名身份、安全配置和 Dock 响应性不变。固定探针不读取签名和系统版本，这两项由绑定同一进程生命周期的外部预检验证，证据明确区分来源。

证据默认保存在 `build/frida-verification/dock-identity-<UTC>-<随机后缀>/`（支持 `--output-dir` 指定临时目录），包含 `evidence.json`、阶段事件、工作进程日志和命令原始 stdout/stderr；失败不会被包装成通过。仅在本次已尝试附加、原进程身份未变且有限时 AX 查询证实失去响应时，才定向终止原 Dock 让系统恢复；自然重启属于失败，不再杀新进程。原 Dock 已消失且无替代进程时只请求系统 Dock 后台启动。健康成功路径没有 Dock 重启或后台计时器。恢复后也不会计为同进程通过。

针对性边界测试（不附加或重启 Dock，输出隔离在临时目录，不污染 `build/frida-verification/`）：

```sh
build/frida-verify-venv/bin/python -m unittest discover -s Verification/Frida -p test_dock_identity.py -v
```


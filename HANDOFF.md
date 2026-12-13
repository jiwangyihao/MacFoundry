# ExtensionWorkbench 交接记录 · 2026-11-25

**接手结论：可以在现有安全设置下继续开发，不需要降级 macOS 或修改启动映像。** 已交付的是可运行的目录导入器，以及在协作宿主中经过验证的进程内扩展接口；还没有交付面向任意第三方应用的通用扩展产品。功能基线为 `main` 的 `d840e07ae2`。构建说明见 [README.md](README.md)，样本证据见 [MIGRATION.md](MIGRATION.md)。

本文记录原型基线。当前产品定义、分工和首个里程碑见 [产品交接](PRODUCT-HANDOFF.md)：框架必须能向未接入的苹果原版系统 Dock 注入 Agent；下文的协作宿主与 SDK 验收不替代这项要求。

## 目标、边界和分工

- **本仓库负责通用产品。** 设计选择是一个面向用户的产品，内部分开扩展运行时和特权授权服务。进程扩展是一等能力，但进程内模块不等于 root 服务，启用模块也不等于授予管理员权限。
- **Dock 适配由用户安排的其他 Agent 验证，不在本仓库重复开发。** 用户要求的是原版 Dock 主栏：同一应用多窗口合成一格；最小化仍算打开；关闭最后一个窗口时进程不退、相邻图标补位，再开窗时恢复。不接受第二条栏、仍占位的透明图标、付费或定期购买提醒。
- **兼容决策：**优先兼容 MacForge 的目录和包描述，不承诺旧插件二进制 ABI。官方目录有历史积累，但第三方作者是否仍依赖旧 API，要逐项目验证。我们没有联系维护者，也没有获得迁移承诺。

## 已有实现与验证

| 组件 | 入口 | 已验证的行为 |
|---|---|---|
| 本地 MacForge 目录导入 | `Sources/Catalog/main.swift`，产物 `build/mf-catalog` | 在固定上游快照中导入 **67/67 项、76 条目标记录**；区分外层目录键与内层包 ID，缺失类型保留为 `unknown`。保留目标声明不代表授予加载权。无效输入或未知 ID 返回非零，不输出半份 JSON。3 个离线回归测试通过。 |
| 宿主与插件接口 | `Native/App.m`、`Native/ExampleWindowAction.h`、`Native/EmbeddedAction.m` | 自建 AppKit 宿主只认两个随应用构建的内嵌 bundle，校验身份、固定代码哈希、API 版本和目标宿主。未启用、API 不符、目标不符时均为 **0 次加载尝试**。目录导入不会触发插件安装或执行。 |
| 两个独立模块 | `Native/WindowFloat.m`、`Native/WindowTitle.m` | 共用 `EWWindowActionV1`。通过窗口控件触发，实测 `NSWindow.level` 从 `0 → 3 → 0`；标题从可见到隐藏再恢复，两种动作互不覆盖。验证的是本应用的真实窗口，不是苹果 Dock 或其他应用。 |

已重做的是经典 Afloat 的**置顶功能**和 GlobalNoWindowTitle 的**隐藏标题功能**，不是移植两个完整旧插件。第三个样本 ScrollbarsOnTheLeft 没有迁移成功：只改 `NSScrollView` 的布局方向，滚动条仍在右侧。不要把这个负结果列为支持项。

## 接手后怎么跑

```sh
cd ~/Developer/ExtensionWorkbench
make
make check-catalog         # 离线回归
make native-smoke          # 加载拒绝路径与真实窗口动作
make native-demo-disabled  # 手动体验：先启用模块，再勾选动作
```

`make native-snapshot` 还会输出本应用内容视图的预览。`build/` 不入 Git；当前机器上保留了 `macforge-catalog.plist`、`catalog-v1.json` 和 `native-window.png`。全新检出时按 README 重新取得[固定快照](https://github.com/MacEnhance/MacForgeRepo/blob/8cfc36ce41ac1153f99ceb91a80af03834535a45/repo/packages.plist)。这次交接是文档更新，上面的通过结果来自功能基线的验收，不是本次重新跑出的结果。

## 系统状态与上下游证据

- 本机为 Apple Silicon，先前实测系统版本为 **macOS 27.2.1**。交接前只读查询结果：**SIP = enabled，Authenticated Root = enabled**。没有为本项目更改两者，没有安装特权守护进程。这两项查询不是对所有进程 Library Validation 状态的测量。
- [MacForge 上游 README（固定提交）](https://github.com/MacEnhance/MacForge/blob/518f071b04367b42552492c93e9ceaa0251906ee/README.md)确实写明，历史版本向多数应用加载插件依赖放宽 SIP 和 Library Validation；同一文档也说部分由它分发的应用不需要。这是**旧加载路径**的要求，不是编译本仓库、开发插件接口或测试协作宿主的前置条件，也不是在当前系统上的兼容证明。
- 此前在原版 Dock 上用未固定的自建测试应用测得：普通应用关闭最后一扇窗口仍占一格；窗口数保持为零，让应用更改**自身**激活策略后，槽位可以真正消失并恢复。这是对照实验，不是对任意应用已实现的全局规则。Dock 线的最终结果以负责该项的 Agent 的实测为准。

## 原型后续事项（产品优先级见[产品交接](PRODUCT-HANDOFF.md)）

1. **把“两个内嵌样例”推进到独立开发者可用的 SDK。** 首个验收：在独立工程中只依赖版本化接口构建一个非 Dock 模块，由明确接入运行时的另一个宿主识别；未批准时不执行，版本不符时能解释原因。当前固定哈希机制仅适合随宿主一起构建的样例，不是第三方发布、更新或沙箱方案。
2. **特权代理仍是设计，未实现。** 若引入真实的特权操作，应把调用方身份、允许的操作、用户批准、到期与撤销作为单独契约验证。当前窗口动作不依赖 root；已验证的进程内执行仅限协作宿主，未接入宿主的通用注入与原版 Dock 进程内执行尚未验收。
3. **向 Dock 线收可复核结果，不以中间事件代替验收。** 需要 OS/Dock 版本、同一 PID、关闭前后槽位数或相邻条目位置、是否重启 Dock，以及重开窗口后是否还原。收到这些证据后，再决定该适配是否应进入通用框架，而不是反过来把演示宿主成功当作系统宿主兼容。

## 框架开发准备 · 2026-11-25

已阅读当前产品交接；本次只新增通用框架的只读预检入口，不修改 `Native/` 示例、不处理 Dock 槽位模块、不更改产品验收标准。**通用进程加载、模块批准存储与特权代理仍未交付；不能把下面的预检通过写成首个里程碑通过。**

### 代码与实测

- `Sources/Preflight/` → `build/ew-preflight`。以公开 Security API 读取正在运行的宿主，而非仅检查磁盘文件；记录 PID、启动时间、签名 ID、CDHash、动态状态，并检查观察期间进程身份稳定。默认宿主另外要求 Apple 签名锚和系统 Dock 安装路径。
- `csrutil` 仅执行 `status` 与 `authenticated-root status`。辅助功能仅调用 `AXIsProcessTrusted()`，不请求权限。没有调用 `task_for_pid`、远程加载、提权、安装守护进程或改写安全策略。
- `make check-preflight`：11 种策略输出情形、2 个 CLI 合约测试通过，覆盖不存在的宿主、通配符/多目标/未知选项拒绝；测试不加载模块。它们是预检测试，**不是两道加载门槛测试**。
- 随后实际运行 CLI 并检查 JSON 布尔值类型：macOS **27.2.1 / 26B131**、arm64；SIP **enabled**，Authenticated Root **enabled**，检查进程辅助功能已授权。原版 Dock **2571.1.32.402**，PID **1599**，Apple 签名与运行身份验证通过。静态签名 flags 为 **0**，动态代码状态为 **637631233**，动态库验证标志为 **true**。这只是签名状态观察，未探测库装载是否成功。
- CLI 输出 `admission.assessed=false`、`executionEvidence=none`。未将环境观察转成自动授权，未运行旧原型的已有测试来重新证明其交接结果。

### 社区实现与复用选择

| 项目 | 已核实的依据 | 本产品的选择 |
| --- | --- | --- |
| [MacForge](https://github.com/MacEnhance/MacForge/blob/518f071b04367b42552492c93e9ceaa0251906ee/CHANGELOG.md) / [目录与模板](https://github.com/MacEnhance/MacForgeRepo/tree/8cfc36ce41ac1153f99ceb91a80af03834535a45/templates) | 历史上有未接入宿主的加载器；1.2.0 Beta 1 记录 M1 支持，但插件各自需适配 arm64/arm64e。原版默认分支的最新提交为 2023-07-04。旧筛选器按插件自报目标、版本与黑名单决定，并不是模块代码版本绑定的机主批准。 | 继续兼容目录/包描述，不直接部署旧助手。根许可证是 MIT，但内嵌 `SIMBL.m` 有 GPLv2 文件头，逐组件评估，不把整条加载链按 MIT 搬入。 |
| [Frida 17.27.5](https://frida.re/news/2026/11/23/frida-17-27-5-released/) | 2026-11-23 官方发布，有 macOS arm64/arm64e Core devkit。[固定 Core 版本](https://github.com/frida/frida-core/tree/075600d94f1a78c389c5da7d81dd72077e3de85d) 的 Darwin Session 支持外部宿主，不要求其嵌入 Gadget。Core/Gum 为 wxWindows Library Licence 3.1，分发时仍须核对传递依赖通知。 | 优先评估其本地、短生命周期 Session/Script 后端，不自写通用注入器。本次未安装或运行 Frida。尚无本机 build × 此版 Frida × 原版 Dock 的成功证据。 |
| [SIMBL](https://github.com/msolo/simbl/wiki#license) / [mySIMBL](https://github.com/w0lfschild/mySIMBL) | SIMBL 为 GPLv2；mySIMBL 管理器为 MIT，已被 MacForge 接替，公开支持范围为 10.10–10.13。 | 只作旧清单语义参考，不当作现代稳定 SDK 或当前宿主兼容证明。 |

### 开发前是否改安全设置

**现在不改。** 构建、身份与批准/撤销逻辑、拒绝路径及后端接入代码不要求先放宽当前系统。产品规定默认/未知环境不发起加载，当前保持这项约束。

原版 Dock 的加载前提仍待结合具体后端和本机版本验证：[Apple 的运行时保护](https://developer.apple.com/library/archive/documentation/Security/Conceptual/System_Integrity_Protection_Guide/RuntimeProtections/RuntimeProtections.html)、[Frida 的 macOS 授权说明](https://frida.re/docs/examples/macos/)和[库验证文档](https://developer.apple.com/documentation/bundleresources/entitlements/com.apple.security.cs.disable-library-validation)描述了不同控制，不能用辅助功能、root 或静态 flags 任一项推定全部满足。没有证据要求本项目修改启动映像或关闭 Authenticated Root；后者保护的是[系统卷封印](https://support.apple.com/guide/security/signed-system-volume-security-secd698747c9/web)，不是模块批准。

接入后端时保留产品的两个独立门槛；二者都通过只表示准许尝试。首次进程内证明应绑定随机挑战、实际宿主 PID/启动身份和模块代码版本；原生 dylib 要由模块自身给回执，不能用 Frida Agent 的回执代替。脚本卸载、会话断开、原生库卸载和宿主状态恢复也须分别记录；不采用永驻脚本，不宣称旧原生插件可热卸载。

## Frida 实测 · 2026-11-25

本节取代“尚未安装或运行 Frida”的准备状态，但**不把原版 Dock 进程内执行标为通过**。验证工具在 `Verification/Frida/`；独立 Python 环境在被忽略的 `build/frida-verify-venv/`。已安装 Frida **17.27.5**、typing_extensions **4.15.0**，macOS arm64 wheel 与依赖 SHA-256 固定在 requirements 文件中。未安装全局包、后台守护进程或登录项。

### 实际结果

| 条件 | 结果 | 解释范围 |
| --- | --- | --- |
| 自建独立 C 进程，Hardened Runtime + `get-task-allow` | Frida 在 Agent 加载阶段返回 `ProcessNotRespondingError`；脚本加载次数 0。内核日志记录 `CODE SIGNING ... rejecting invalid page`，测试进程 PID 51404 被终止。 | 调试可访问不等于允许执行 Agent 的代码页。不能把它记成普通的模块错误或成功注入。 |
| 同一 C 源码的另一测试程序，另加 `allow-unsigned-executable-memory` | 一次附加、一次脚本加载成功。原生 `getpid()`、Frida PID 均为 **55573**，UID 为 **501**，可执行路径及一次性挑战匹配。卸载后的 RPC 报 `script has been destroyed`，会话断开后同 PID 的心跳从 1 到 2，最后正常退出 0。 | 证明该本机配置下 Frida 能进入未嵌入 SDK 的、明确允许调试与代码内存执行的 arm64 测试进程。未设置 `disable-library-validation`，未改变全局策略；不外推为所有应用或 Dock 均兼容。 |
| 原版 Dock，普通用户的调试工具 | `task_for_pid` 返回 **5 / KERN_FAILURE**，未取得 task port。 | 这是能力查询，不是 Frida 附加或加载尝试。 |
| 原版 Dock，同一用途的工具经系统管理员授权运行，**EUID 0** | 仍返回 **5 / KERN_FAILURE**。Apple 签名与系统路径验证通过，查询前后 Dock 均为 PID **1599**。 | 提升管理员权限不足以消除当前的目标进程访问限制。没有向 Dock 加载 Agent、脚本或原生模块。 |

管理员查询对应的内核日志明确报告：

```text
macOSTaskPolicy: (org.extensionworkbench.TaskPortProbe) may not get the task control port of (Dock) (pid: 1599): (Dock) is hardened, (Dock) doesn't have get-task-allow, (org.extensionworkbench.TaskPortProbe) is a declared debugger(org.extensionworkbench.TaskPortProbe) is not a declared read-only debugger
```

本轮所有测试中 SIP 与 Authenticated Root 保持 **enabled**；没有重签名或改写系统 Dock。成功对照试验的前后预检确认 Dock 的 PID、进程启动时间和 CDHash 未变。原版 Dock 的 Frida 附加次数与脚本加载次数均为 **0**；没有把产品门槛的拒绝伪装成操作系统加载失败。

### 可复核材料

- 负对照：`build/frida-verification/evidence-20261124T200705Z-51330.json`。
- 成功对照及前后预检：`build/frida-verification/evidence-20261124T201022Z-55568.json`。
- 管理员 task port 查询：`build/frida-verification/dock-root-task-port.json`。
- 身份脚本 SHA-256：`25af733aa2f78ed3b4a4809ec70cd739e09befa72838f129d23f45e699fc04a4`。
- 负对照的本机崩溃报告位于 `~/Library/Logs/DiagnosticReports/NonCooperatingHost-2026-11-25-040705.ips`；没有把完整系统诊断报告拷贝进仓库。

### 下一步边界

通用后端已有真实外部执行证据，不需要继续拿协作宿主代替它。原版 Dock 仍停在进程控制权门槛：下一轮须由机主手动启用相应测试环境，再先复测同一有界 task port 查询，成功后才进行获批的无 Hook 身份探针。仍不自动改安全策略，不默认关闭 Authenticated Root、全局库验证或 AMFI。

root 查询失败并不独立证明某一项设置是唯一原因；本轮没有验证关闭 SIP 就足以完成 Dock 的 Agent 加载，也没有验证部分 SIP 配置的最小组合。自建样本也说明加载阶段就可能触发目标被系统终止，实际 Dock 验证必须准备恢复路径，不能承诺一次成功或不会重启。arm64 测试进程通过不代替原版 Dock 的 arm64e 兼容性与槽位验收。

## 原版 Dock 身份诊断与短缓存根因修复 · 2026-12-13

本节记录在机主已放开本机调试限制后的实机验证与代码根因修复。本次不更改系统安全配置、不关闭 Authenticated Root / Kext Signing / Kernel Integrity、不修改 boot-args、不重启 Mac，且不改动 `Native/`、`Sources/` 或并行 Dock 槽位逻辑。`IdentityProbe.js` 保持未修改（SHA-256 `25af733aa2f78ed3b4a4809ec70cd739e09befa72838f129d23f45e699fc04a4`）。

### 现场环境基线

- 系统：macOS **27.2.1**（`26B131`）/ Darwin `27.2.0` / arm64；普通用户 **EUID 501**（无 `sudo`）。
- 安全配置：SIP 为 Custom Configuration（`Debugging / Filesystem / NVRAM / Boot-arg Restrictions: disabled`；`Authenticated Root / Kext Signing / Kernel Integrity / DTrace / BaseSystem: enabled`）；`Authenticated Root status: enabled`；`kern.bootargs=-arm64e_preview_abi`。
- 后端：独立 venv 内固定 Frida **17.27.5**。

### 首次失败根因与修复

1. **长桥 `XDG_CACHE_HOME` 溢出 Frida 固定 256 字节缓冲**：原生桥下首次复跑 `run.py --fixture executable-memory` 以退出码 `1` 失败在 `fixture-attach`（保留证据 `build/frida-verification/evidence-20261213T134938Z-36590.json`），Frida 报 `PermissionDeniedError: oops, frida-helper appears to have crashed ...`。原始崩溃报告 `~/Library/Logs/DiagnosticReports/frida-helper-2026-12-13-214938.ips` 证实为 `EXC_BREAKPOINT / SIGTRAP` 与 `libsystem_c.dylib: detected buffer overflow`（`__chk_fail_overflow <- __strcpy_chk`）。对照固定版 `frida-core`（`075600d9`）`frida-helper-backend-glue.m` 第 352/4309 行，`FridaAgentContext.dylib_path_storage[256]` 以 `strcpy` 拷贝 `details->dylib_path`；继承桥 `XDG_CACHE_HOME` 为 **238 B**，拼接 `/frida/frida-<32hex>/frida-agent.dylib`（63 B）达 **301 B** 越界。未采纳报错中的泛化 boot-args 建议。
   - 修复：新增 `Verification/Frida/frida_cache.py`，在 `run.py` 与 `dock_identity.py` 首次导入 `frida`/解析 GLib 缓存前创建进程独占短缓存 `/tmp/ew-frida-*`（`0700`，退出恢复 `XDG_CACHE_HOME` 并删除目录），实测记录原长缓存与短解压 `.dylib` 实际字节数。
2. **`DockHealthProbe.m` 布尔装箱修复**：`dock_identity.py` 首次运行（保留证据 `build/frida-verification/dock-identity-20261213T141630Z-n4uxac1z/evidence.json`，exit `1`，0 attach）在 `health-before` 阶段因 `DockHealthProbe.m` 将 C 逻辑表达式装箱为 JSON 整数 `1` 而非布尔 `true` 拦截；改为 `@YES`/`@NO` 并重建。
3. **测试隔离**：为 `dock_identity.py` 新增 `--output-dir`，`test_dock_identity.py` 全部写入临时目录并清理此前遗留的两个 `dock-identity-20261213T134916Z-*` 测试目录；所有历史失败证据与 `.ips` 保留。

### 修复后实测结果

| 检查项 | 退出码 | 关键实测结果 | 证据路径 |
| --- | ---: | --- | --- |
| `py_compile` + `test_dock_identity.py` | `0` / `0` | **11/11 OK**（4.449s），含 3 个长桥缓存边界用例（240+ B 继承缓存隔离、真实 Frida 进程枚举不落长目录、异常清理/超长 base 拒绝、临时 `--output-dir` 不脏写 `build/frida-verification/`） | 无脏写 |
| `run.py --fixture executable-memory` | `0` | `completed=true`，fixture PID `70639` 原生回执匹配；unload 后 RPC 拒绝（`script has been destroyed`）；detach 后心跳 1→2，退出 0；继承 `XDG_CACHE_HOME` **238 B**（推算 dylib 301 B）→ 短缓存 `/tmp/ew-frida-8ukryule`（22 B / realpath 30 B）→ 实际解压 `frida-agent.dylib` **85 B**（realpath **93 B** < 256 B），`runtimeCacheRemoved=true` | `build/frida-verification/evidence-20261213T141630Z-70634.json` |
| `dock_identity.py --owner-opt-in --approve-probe-sha256 25af733aa2f78ed3b4a4809ec70cd739e09befa72838f129d23f45e699fc04a4` | `0` | `completed=true`（2.23s）；继承 `XDG_CACHE_HOME` **238 B**（推算 301 B）→ 短缓存 `/tmp/ew-frida-7hagiy11`（22 B / realpath 30 B）→ 实际解压 `frida-agent.dylib` **85 B**（realpath **93 B** < 256 B），`withinFrida256ByteLimit=true`，`runtimeCacheRemoved=true`；普通 501 `TaskPortProbe` `machResult=0` / `portReleaseResult=0`；无 Hook 进程内回执 `protocolVersion=1`、`nativePid=719`、`runtimePid=719`、`nativeUid=501`、`executable=/System/Library/CoreServices/Dock.app/Contents/MacOS/Dock`、`architecture=arm64`、`platform=darwin`、`challenge=fd35cb89f5e7138df7fcbedf10ae1bd5945238b4dcb53666b90ae1602366528a`；`attach=1`、`load=1`、`receipt=1`、`unload=1`、`detach=1`；unload 后 RPC 拒绝（`script has been destroyed`）；`sessionDetached=true`、`workerExitCode=0`、`workerReaped=true`、`cleanupErrors=[]` | `build/frida-verification/dock-identity-20261213T141713Z-66sd_ytg/evidence.json` |

- **前后同一原版 Dock 身份与恢复状态**：附加前后均为 PID **719**、UID **501**、启动时间 `1797168107.375756`、版本 `2571.1.32.402`、CDHash `91d1d61bfde7bc9265248b6277734fdb38852f7e`、Apple 签名锚及 `codeValidityOSStatus=0`（`sameDockProcessThroughout=true`）；`healthBefore` 与 `healthAfter` 均 `axTrusted=true, axError=0, responsive=true`；**未触发应急恢复或 `killall Dock`**（`recovery.attempted=false`）；`securityPolicyUnchanged=true`、`bootargsUnchanged=true`。

### 尚未交付的产品能力

本次结果证明固定版 Frida 17.27.5 可在机主已启用的当前 Mac M5 环境下，以普通用户 501 向原版 Apple Dock 完成无 Hook 进程内执行、校验回执、卸载与干净断开，且不重启 Dock。**本次诊断不是生产加载器**（`productionAdmissionAssessed=false`），以下产品能力仍未交付、须继续挂牌：

1. 生产级两道准入运行时与持久化模块批准/撤销存储（当前仅 CLI 显式诊断参数）。
2. 独立模块协议/SDK 与原生 dylib 模块的进程内回执、生命周期与卸载契约。
3. 宿主启动/重启监听与重新准入机制。
4. 特权代理服务（如后续需跨权限操作）。
5. 原版 Dock 零窗口零槽位 Hook 模块（由并行路线负责，不在本次范围内）。

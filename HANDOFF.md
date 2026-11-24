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

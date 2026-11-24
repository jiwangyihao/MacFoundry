# 非 Dock 插件迁移记录

本次评估的是三段不同的兼容性：目录可读、功能可重做、原二进制可运行。前者不推出后两者。本工程没有装入下面任一旧二进制，也没有修改第三方应用。

## 样本基准

固定 [MacForgeRepo/packages.plist](https://github.com/MacEnhance/MacForgeRepo/blob/8cfc36ce41ac1153f99ceb91a80af03834535a45/repo/packages.plist)，SHA-256：`9bec0f34f8fc2a61481e24a7020977266507d56e6d524133fe1a2ebbc1f2d36e`。按外层 ID 有 67 个条目；本表三项的 `type` 均缺失、`targets` 均包含 `BundleIdentifier=*`。`*` 是旧数据，不是允许在所有进程中运行的授权。

| 原目录 ID / 版本 | 保留的需求 | 迁移判断 |
| --- | --- | --- |
| `net.infinite-labs.Afloat` / `2.5.2` | 对选中的窗口提供管理命令 | 从原版 Afloat 的功能中选择“窗口置顶”作为独立重实现，不是 AfloatX，也没有移植整个 Afloat。自有 AppKit 宿主可以通过 `NSWindow.level` 实现；不需要把旧插件的宿主假设带入新 SDK。 |
| `me.inket.GlobalNoWindowTitle` / `1.0` | 隐藏窗口标题和图标 | “隐藏标题”可作为同一宿主动作接口的第二个需求，用 `NSWindow.titleVisibility` 衡量。仅改变标题不等于支持原插件的文档图标行为。 |
| `com.BenTrask.ScrollbarsOnTheLeft` / `1.0` | 把滚动条放到左侧 | 对本机 AppKit 做了几何探针：380 点宽的自有窗口、标准 `NSScrollView`、legacy 垂直滚动条、LTR 文档。滚动视图从 LTR 改成 RTL 后，垂直条仍为 `x=363, width=17`，内容区域仍为 `x=0, width=363`。这个单属性方案没实现迁移，不把它列为支持。要改变位置需要宿主参与布局，不是导入旧目录就能做到。 |

## 维护者证据与决定

- [经典 Afloat 的公开上游](https://github.com/millenomi/afloat/commit/1bbe7d6d27b75c42b74aa59f20e468366087bb4f)的默认分支提交止于 2011 年；目录所报版本是另一条证据，并不证明该提交等于目录二进制的源码。
- [ScrollbarsOnTheLeft 上游](https://github.com/btrask/ScrollbarsOnTheLeft/commit/e3de4de970b19577eaa5e890c8689ee66e383b1d)的默认分支提交止于 2011 年。GlobalNoWindowTitle 的目录条目只给出作者主页，不能据此确认活跃的项目或承诺。
- 未联系维护者，没有获得重编译、授权迁移或采用新框架的承诺，也没有测得旧作者的迁移工时。这里的重实现不使用旧项目的代码。

**决定：**兼容元数据，验证新宿主动作接口；不承诺二进制兼容。下一次决定扩大 SDK 时，需要真实插件作者或明确宿主需求的证据，不从这三个样本推断整个生态。

## 本机验收

固定目录全部 67 项、76 条目标记录导入后与输入一致；三个样本可按外层 ID 单独选择。两个从零编写的模块共用 `EWWindowActionV1`：在同一个 AppKit 窗口内，`level` 从 0 到 3 再回到 0，`titleVisibility` 从 visible 到 hidden 再回到 visible，先恢复层级不会误恢复标题。未启用、API 不兼容、目标错误时加载尝试均为 0。上述结果验证的是协作宿主里的两个功能，不是旧二进制兼容或第三方进程扩展。

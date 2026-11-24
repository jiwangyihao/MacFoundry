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

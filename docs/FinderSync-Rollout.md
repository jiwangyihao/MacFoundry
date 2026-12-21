# Finder Sync 正式版换装与回滚

适用于已有 `/Applications/MacFoundry.app` 和用户级外置 runtime 的整套换装。以下是获授权的 macOS 发布人员操作方案，不是放行记录。Finder Sync 是可选扩展，独立于后台服务和旧版 FinderSidebar 模块。

## 放行前：隔离验证不是产品发布

- **R179 的 1.7.9 只标识隔离验证件**，不是产品版本、发布标签或升级顺序。不得将隔离 App、runtime、根、偏好或签名带入生产，也不靠抬高版本抢占 PlugInKit 选举。当前仓库产品 `VERSION` 为 `0.7.1`，Manager 短版本 `0.7.1`、构建号 `7`。实际换装以获批发布提交为准：App 与内嵌扩展的 `CFBundleShortVersionString`、`CFBundleVersion` 分别一致，短版本与外置 runtime 的 `VERSION` 一致。相同版本仍须核对来源提交和制品摘要。
- **M13 门禁**：先取得 M13 对对应候选提交的明确通过记录和原始证据：隔离件实际加载路径及签名、选举、目标根生效、真实 Finder 标记与负例、停止及恢复后的状态。记录隔离件与正式候选的差异；代码变化须重新确认覆盖。缺证、仅编译/注册成功、待验或失败均不放行。M13 通过也不等于允许换装；另需负责人确认正式制品、目标用户、启用意愿、生产根、维护窗口和可恢复的旧件。
- 按[正式发布流程](../README.zh-CN.md)核对同一发布的签名 App 和完整 `CLI-SDK`、校验和及发布校验结果。签名构建用明确、唯一有效的 `CODESIGN_IDENTITY` 执行 `make manager-app`，同一证书先签扩展再签宿主；`make verify-manager-app` 只验构建目录。拒绝 unsigned、ad-hoc 和现场补签。下列只读检查对暂存包和最终包各做一次，`APP` 指向当次被验的完整 App：

  ```sh
  python3 Scripts/sign_manager.py --verify --app "$APP"
  codesign -d -r- --verbose=4 "$APP"
  codesign -d -r- --verbose=4 "$APP/Contents/PlugIns/MacFoundryFinderSync.appex"
  ```

  核对 `com.macfoundry.Manager`、`com.macfoundry.Manager.FinderSync`、扩展点 `com.apple.FinderSync`、扩展沙盒及用户选择只读权限。另对照获批证书指纹和两者各自的指定要求；严格验签通过不能代替身份核对。身份变化须单独复核，不绕过系统授权。

## 停用前保全旧件

1. 在目标登录用户会话中记录 App、实际 CLI 及解析后的 runtime 路径、版本、签名、摘要、Manager 和服务运行状态。标准位置如下；若实际命中环境覆盖、内嵌 runtime、Homebrew 或其他安装，停止，按其安装来源另定恢复方案，不能叠装。

   ```sh
   APP=/Applications/MacFoundry.app
   RT="$HOME/.local/share/MacFoundry/runtime"
   CLI="$RT/Scripts/macfoundry"
   "$CLI" finder-sync status --json
   pluginkit -m -A -D -v -i com.macfoundry.Manager.FinderSync
   ```

2. 保存原始输出、所有注册路径/版本/选举、运行实例路径、系统设置开关、工具栏监看状态、`monitoringDisabled`、`configuredRoot`、`effectiveRoot` 和原有收藏。旧版无该命令时用系统设置、PlugInKit 和原配置记录，不能将查询失败当作禁用。**先快照再停用**：`finder-sync disable` 会停止标记、清除自定义根并按 ID 禁用；同 ID 多副本时不得盲切。
3. 在受限、不会被扫描注册的位置归档整个旧 App（含嵌套签名、权限及扩展属性）、整个旧 runtime 和相关链接目标，保留摘要并验证可还原。不要把可发现的旧 `.app` 留在 Applications 旁。另保存 `~/Library/Containers/com.macfoundry.Manager.FinderSync/Data/Library/` 下的 `Application Support/MacFoundry/finder-sync-config.json` 和 `Preferences/com.macfoundry.Manager.FinderSync.plist`，逐项记录原本缺失的文件；JSON 优先于偏好。备份不可读或基线不清就停止。

## 正式换装与启用

1. 先由隔离验证负责人按确切路径撤出冲突的隔离注册并隔离副本，确认无其他同 ID 候选干扰。退出 Manager，暂停使用该 runtime 的任务，按原状态安排服务停启；停用旧扩展并确认旧实例不再使用旧件。无法安全停止则不切换。
2. 在各目标同卷分别暂存完整 App 和同版 `CLI-SDK` 目录内容。检查 `runtime/VERSION`、`runtime/Scripts/macfoundry` 可执行及 `runtime/Runtime/ew_framework` 完整。停用期间分别整目录替换到 `$APP` 和 `$RT`，不覆盖合并；两次替换不是一个原子事务，任一步失败即恢复整对。`make deploy-runtime` 只逐文件更新外置 Python 包，不是整版换装。不得修改签名包内资源、模块、策略、审批或虚拟环境。
3. 复验落盘签名和版本，从正式路径打开 Manager，确认实际选中 `$RT`，无版本拒用。复查 PlugInKit；若系统未发现，可对 `"$APP/Contents/PlugIns/MacFoundryFinderSync.appex"` 使用 `pluginkit -a` 注册，再查全部条目。只在正式路径明确且无竞争副本时继续。
4. 仅在用户同意启用时，在系统设置开启 **MacFoundry Modules** 或用正式 CLI。默认根为真实用户的 `~/.local/share/MacFoundry/modules`；**二选一**：
   - 默认根：先 `"$CLI" finder-sync default-root`，再 `"$CLI" finder-sync enable`。直接 `enable` 可能沿用旧根。
   - 自定义根：确认 `PROD_ROOT` 是用户指定的现有绝对目录，末段为 `modules`（忽略大小写），执行 `"$CLI" finder-sync enable --root "$PROD_ROOT"`。已启用时可用 **Choose Modules Folder…** 或 `finder-sync set-root --root "$PROD_ROOT"`；`set-root` 不改变选举。不得以隔离夹具代替生产根。

   未授权启用则保持关闭；原为停止标记时保留该选择。根只决定 Finder 监看范围，不迁移文件、不授权模块。

## 验收、失败恢复与清理

- 重查上述两条状态命令。要求 `pluginkitExitCode=0`，启用时 `use` 条目和实际加载实例均来自正式内嵌路径，`monitoringDisabled=false`，`effectiveRoot` 与工具栏 **Monitoring** 都指向批准根。`enabled` 是任一条目被选中，PID、通知成功或 CLI 返回零均不能单独证明生效。打开真实 Finder 目录，核对 `<根>/<模块>/module.json` 橙色、`config.json` 蓝色，普通文件、根外及更深层无误标；重新打开 Manager 和 Finder 窗口后复查。没有样本则记录未验，不改生产文件凑样本。关闭分支确认无活动标记。收藏需用户手动添加，侧栏只支持单色模板，不要求系统收藏变色。
- **任一步失败**：停止推进，保留失败输出、路径和现场；即使启用命令报错也要检查配置是否已写入。退出新 Manager、停用新扩展并停下相关任务；只对确认属于本次的新注册路径执行 `pluginkit -r`，移走失败件。还原原路径下成对的旧 App、完整 runtime 和链接，按旧件基线复核签名、版本和摘要。不要用服务的 `macfoundry rollback` 代替文件恢复。
- 在无写入者时按快照还原两份配置及原缺失状态，按原路径重新登记旧扩展（原无扩展则不登记），恢复原选举和监看状态。原禁用不要为恢复根而启用；原启用但停止标记的，恢复选举后用 `finder-sync stop-marking`；原监看自定义根的按记录重选。恢复原先运行的 Manager 和服务，复查 CLI 来源、注册路径、开关、根及 Finder 行为与基线一致。恢复未确认则保持故障件停用，保留备份并上报，不循环重签或清空容器。
- **验后清理**：正式验收签收后才按清单撤销本次临时注册、移走残余暂存副本、卸载发布镜像，复查无隔离/旧路径抢占、正式根和开关未变。仅清理本次创建的临时项，不删用户收藏、模块或整个偏好目录。留存前后证据和回滚包至约定回滚期结束，获准后再销毁旧件；失败或未验时不得提前清理恢复材料。

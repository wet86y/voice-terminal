# 桌面开发与分发

开发和用户日常运行同一正式程序；分发入口是独立安装器。架构、目录、重装与迁移规则见[统一正式程序与分发安装器](unified-product-installer.md)，成品与验收记录见[当前交付](../releases/current-release.md)。

本地正式入口为 `.local/VoiceTerminal.exe`（正式程序），安装器为 `.local/releases/installer/VoiceTerminalSetup.exe`（分发安装程序）。组件路径读取工作区 `portable.json`（第二版布局配置），均使用系统 WebView2（网页运行引擎）。`.local/VoiceTerminalUIDemo.exe`（前端演示入口）继续使用独立缓存。在项目根目录运行：

```powershell
npm run desktop:start        # 与双击同一正式入口，读取已发布静态本体
npm run dev                  # 显式源码调试，沿用正式环境与用户数据
npm run dev:ui               # 构建演示宿主，只启动界面服务
npm run desktop:build        # 构建到缓存，不换入正式本体
npm run desktop:prepare      # 按内容准备统一程序包，不安装
npm run desktop:publish      # 准备程序包并事务换入本机正式本体
npm run desktop:dist         # 准备程序包并构建独立分发安装器
npm run desktop:deliver      # 本机更新与安装器共用一份程序包
npm run github:release:local # 同包本机更新并公开发行
.\.local\Verify-Package.ps1  # 原生固定本体摘要校验，无后端环境也可执行
```

常规入口会按输入与产物内容复用有效阶段；组合交付使用单一命令，避免重复组包和安装。完整步骤及精确复用参数见[开发、构建与同包交付流程](../development/desktop-pipeline.md)。

### 项目本地 Rust 工具链

桌面原生构建使用项目本地的 Rustup（Rust 工具链管理器）和 Cargo（Rust 包管理与构建工具），位置为 `.local/tools/rust/`。`scripts/build-desktop.ps1`（桌面构建脚本）会直接调用 `.local/tools/rust/cargo/bin/cargo.exe`，并将 `CARGO_HOME`（Cargo 主目录）和 `RUSTUP_HOME`（Rustup 工具链状态目录）指向同一项目目录，因此不要求把 Cargo 永久加入系统 `PATH`（命令搜索路径）。优先使用上方的 `npm run desktop:build`（桌面构建命令），它会配置好这些路径。

在未配置环境的 PowerShell（命令行）中直接运行 `cargo` 可能出现“找不到命令”；只调用项目里的 `cargo.exe`、却未设置项目的 `RUSTUP_HOME`，也可能因读取到用户级空工具链目录而报“未选择默认工具链”。这不代表项目本地工具链缺失。需要手动运行 Cargo 命令时，在项目根目录先为当前 PowerShell 配置项目路径：

```powershell
$env:CARGO_HOME = (Resolve-Path '.local/tools/rust/cargo').Path
$env:RUSTUP_HOME = (Resolve-Path '.local/tools/rust/rustup').Path
$env:Path = (Resolve-Path '.local/tools/rust/cargo/bin').Path + [IO.Path]::PathSeparator + $env:Path
cargo --version
```

这些环境变量只影响当前 PowerShell 进程；不需要修改全局环境变量或重新下载已存在的项目工具链。

发布前退出工作区业务实例。本体发布与安装器重装均保留用户数据、编号、模型、运行环境及其登记。组件维护在正式程序内执行；“应用更新”页面读取官方发行清单，按固定大小与摘要校验安装器后进入同一工作区安装事务。备份白名单和完整环境导出工具见[本地目录与覆盖发布](local-layout.md)。

修改源码后，仅构建缓存不会更新 `.local/app`（日常启动的已发布本体）。只更新本机使用 `npm run desktop:publish`（本机覆盖发布），核对 `app/release.json`（本体清单）与 `package-info.json`（程序包记录）；明确需要分发安装器时再选择对应交付入口，并核对 `delivery.json`（安装器交付记录）与同一程序包的构建编号和摘要。当前交付状态以[当前交付](../releases/current-release.md)及这些实际清单为准。

启动门槛按组件必要性和当前选择的语音后端判断：语音服务必需依赖必须就绪；可选模型、AnifLive 本地语音依赖及 GPU（图形处理器）依赖不会阻塞无关功能。当前选择在线语音时需配置对应接口密钥；选择本地语音时需使指定 AnifLive 模型和隔离运行依赖就绪。所选目标不可用时保持用户选择并提示处理，不自动切换到其他后端。组件更新采用候选校验、暂停服务、目录切换及失败恢复。详见[组件更新说明](model-resource-updates.md)。

普通启动只轻量核对必要入口、登记、当前所选资源及未完成事务，不遍历全部运行环境、模型或 DSH（代理执行宿主）目录，也不计算它们的完整 SHA-256（文件摘要）。启动页显示当前阶段并共用进度条；安装、导入、更新及主动完整性维护继续验证完整内容。故障检查与修复交接见[兼容性组件](../architecture/compatibility-component.md)。

桌面窗口负责单实例、托盘、加载状态、受管子进程及退出预算。关闭正式产品主窗口进入悬浮模式；产品菜单或托盘中的退出操作会停止全部所属组件。演示只启动前端，不能启动语音服务、代理业务或麦克风。真实开发与正式程序共用业务端口和数据，启动前先退出另一个业务实例。

悬浮窗复用工作台的语音状态、动效组件和唯一语音控制器，不根据字幕推断业务状态。当前悬浮球、吸附布局、字幕与图文卡片的操作及测试台入口见[本地目录与悬浮窗开发](local-layout.md)，图文格式和回执见[本机悬浮图文协议](../architecture/websocket-protocol.md#本机悬浮图文)。具体尺寸及排版由正式页和演示共用的[悬浮窗资产](../../apps/frontend/src/interface/floating/)与原生布局实现维护，不在本页重复旧版数值。

悬浮球和图文窗口使用各自受限的原生权限，只有主工作台持有业务控制器；正式程序构建闭包不收集演示页。

正式程序通过已构建界面运行；源码开发由受管前端服务提供热更新。网页资源、启动凭据和管理操作绑定本实例；普通浏览器访问服务地址只显示桌面入口说明。服务默认使用回环地址。

启动检查超时、工作进程首条日志、声纹应用层就绪握手的自动回归及成品验收入口见[独立应用生命周期验收](../testing/operations-and-quality.md#独立应用生命周期验收)。

组件协议、模型选择和业务功能保持现有边界。组件级与现场运行检查见[桌面现场验收](../testing/desktop-acceptance.md)，启动调度见[运行资源管理](runtime-resource-management.md)，正式入口和生命周期见[应用生命周期](application-lifecycle.md)。目录、更新和数据规则见[本地目录与覆盖发布](local-layout.md)。

## 关于页的更新与历史日志

在“设置 → 关于”的应用更新卡片中，“检查更新”读取正式发行清单，继续由原有流程下载、校验和安装程序本体。“更新日志”打开版本列表，按版本号的数字顺序倒序显示摘要；点击版本行可展开或收起完整内容。历史记录来自当前程序随附的版本文档，离线也可查看；检查更新取得的新版本说明会合并到对应版本，查看日志本身不发起下载安装。“GitHub主页”打开官方项目仓库。

应用更新卡片中的四个操作按钮使用一致的字号、高度、内边距、圆角和间距，宽度随文字自然变化，上下两组靠右对齐。完整性操作进行时继续显示当前阶段、下载量和错误；空闲时不显示持续的完整性维护说明。

程序内的“本次更新”和历史详情共用 `ReleaseNotes.vue`（发行说明排版组件），将标题、条目和正文按文本展示，不执行发行内容中的 HTML（网页标记）。历史文档与 GitHub（代码托管平台）发行共用 `docs/releases/v版本号.md`（版本说明），填写范围见[更新日志填写规范](../development/release-notes.md)。这些版本文档属于前端构建输入，内容变化会使前端重新构建；`current-release.md`（内部交付记录）的变化不会触发该重建。

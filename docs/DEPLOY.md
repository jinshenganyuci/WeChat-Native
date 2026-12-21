# 构建与部署说明

## 手机端基线

当前源码中，Hook、守护进程和独立面板均为 0.10.0，电源模块为 0.2.0-m2，开机模块为 0.5.0。适配目标为一加 13、PJZ110、微信 8.0.81 / 3240、64 位应用分身。首次部署涉及设备身份、LSPosed 作用域、独立服务账户和密钥配置。现有手机日常使用只需[手机配对](pairing-080.md)。

升级到 0.10.0 时保留已有配对、账本及授权。先更新守护进程，再更新独立面板和分身 Hook，重启分身微信。手机上的主动外发开关需要新版面板和守护进程。原生群 @ 还需要新版 Hook，并核对 [`room_mention/send` 能力](../protocol/README.md#原生单人群提及)。Hermes 端需要集成 0.10.0 插件及配套 WebUI 的镜像。请分别核对实际安装版本，源码更新不会自动替换现有服务。

0.9.0 起，手机的原生「正在输入」能力由守护进程和 Hook 握手协商。屏幕点亮、原始消息过久或微信关闭输入提示时，单次请求也可能无法显示。沿用 0.8.3 起的提交前失败报告协商。旧守护进程未声明支持时，Hook 保守地保留待确认状态。

### 主动投递到好友和群

默认只允许主动发给管理员本人和文件传输助手。需要向其他好友或群投递时，先核对当前配对、微信账号、管理员及独立投递密钥，再分别授权。

1. 登录 Hermes WebUI，在主智能体 `default` 的「连接 → 消息平台 → WeChat Native → 微信主动投递」打开「允许主动投递到好友和群」，点击「确认开启好友和群投递」。
2. 在手机「Hermes 配对 → 主动外发授权」点击「开启主动外发」，核对连接后选「授权当前配对」。若提示原授权无效，请先核实切换的账号和配对，再移除原授权并重新开启。
3. 打开 Hermes 桌面端或 WebUI 的主智能体会话。仅检查通讯录时可说「查一下微信群『日报群』，只查不发」。**明确要求发送给唯一收件人时会直接发出。** 不要用真实收件人试发。详见[主动发送说明](features.md#主动发送确认和例行任务)和[定时推送](features.md#定时推送)。

WebUI 显示「此设置由服务环境固定」时，检查服务是否显式设置了 `WN_DELIVERY_SCOPE`。环境变量存在时仅 `confirmed` 允许向好友和群外发。这个兼容值表示投递范围，管理员在 Hermes 中直接发送无需逐条确认。`owner_only` 或其他值都限制为本人和文件传输助手。部分旧 Compose 覆盖文件会自动填入 `owner_only`。改由 WebUI 管理时，应移除环境中的固定值并重建服务，重新核对当前管理员和绑定的设置。

手机面板只管理当前配对的主动外发授权，不扩大普通回复权限。旧版独立授权 `delivery.external` 仍单独有效，面板会提示其状态。需要停用外发时核对两端设置及旧版授权，暂停或改投受影响的例行任务。已开始发送的消息仍可能送达。

### 管理员原群回复

管理员原群回复权限自守护进程 0.8.4 支持。仅开放管理员在原群的回复时，按以下步骤配置。

1. 在 Hermes 设置 `WN_LIVE_SCOPE=authorized` 并重建主容器。核对当前管理员和人员授权列表，保持 WebUI 和手机的主动外发开关关闭。环境已固定为 `WN_DELIVERY_SCOPE=owner_only` 时可保留。
2. 核实手机上已绑定管理员的 `favorites.owner`。经授权后，在守护进程私有数据目录将这个文件的内容独立复制为 `reply.owner-room`，使用相同的服务账户属主、属组和 `0600` 权限。不要创建链接或将文件内容带出手机。保持 `delivery.external` 关闭。
3. 核对微信网关在线、手机 Hook 就绪。请管理员使用微信原生提及发起新消息，核对原群的实际回复。已拒绝的消息不会自动补发。

守护进程在接收动作、准备发送和发放许可时重新核验授权。移除 `reply.owner-room` 可关闭这条授权。管理员绑定变化后，旧文件对新绑定无效。已有的外部投递开关独立生效，启用它会扩大可发送范围。

### 构建环境

在 Linux x86-64 源码根目录运行。工具链包含 Python 3、Go、C 编译器、JDK 21、Android SDK 35、Build Tools 35.0.0 和 NDK 27.3.13750724。设置 `JAVA_HOME` 和 `ANDROID_HOME`。Go 模块声明 1.21，验证环境使用 Go 1.26。视频回归用到带 libx264 和 AAC 的 FFmpeg。

仓库包含 Gradle 8.9 Wrapper，首次构建需可用的 Gradle、Google、Maven Central 和 Xposed 仓库或相应缓存。预配置构建机自动复用现有缓存。设置 `HERMES_GRADLE_OFFLINE=1` 可只用缓存，设置为 `0` 允许解析依赖。

```bash
python3 -B protocol/check_contract.py
python3 -B -m unittest discover -s tools
(cd daemon && go mod verify && go vet -tags sqlite_omit_load_extension ./... && go test -race -tags sqlite_omit_load_extension ./...)
(cd android && ./gradlew :app:testDebugUnitTest :panel:testDebugUnitTest :power:testDebugUnitTest)
```

### 现有手机目标的构建顺序

以下命令只生成 Android 目标的本地产物。调试 APK 的签名由构建机提供，更新已安装的模块需要原签名。签名密钥和设备身份不随代码分发。

```bash
tools/build-m2.sh prepare
tools/build-m2.sh daemon
tools/build-m2.sh clone
tools/build-m2.sh panel
```

| 步骤 | 产物及作用 |
| --- | --- |
| prepare | `build/m2/supervisor` 和 `build/native/arm64-v8a/libmobileprobe.so`，后者供 Hook 打包 |
| daemon | `build/m2/m2d`，包含控制台静态文件 |
| clone | `android/app/build/outputs/apk/debug/app-debug.apk`，核对包内探针 |
| panel | `android/panel/build/outputs/apk/debug/panel-debug.apk`，普通桌面独立入口 |

电源模块独立构建。默认使用 `(cd android && ./gradlew :power:testDebugUnitTest :power:assembleDebug)`。历史 `tools/build-m2.sh power` 会显式编入设备级深睡选项，可能影响整机夜间联网，应先复核固件与作用域。

### 设备与启动边界

- Hook 仅用于已核实的分身微信。安装前核对设备、微信签名和构建号、分身应用 UID、模块签名及作用域。独立面板位于普通桌面，面板没有微信 Hook。修改 `hermesPairingUser` 不能自动适配另一台设备或主微信。
- [C 监护](../tools/m2-supervisor.c)负责降权和进程恢复。[守护进程](../daemon/cmd/m2d/)检查工作目录、身份、安装 ID、IPC 密钥、TLS 证书及权限。首次安装须在目标设备上单独配置这些信息。[原型诊断说明](ipc-m1.md)仅适用于早期 M1 探针。
- [KernelSU 模板](../tools/ksu-hermes/)只负责在系统启动且分身解锁后拉起已部署的监护。核实设备并在本地设置 `HERMES_DEVICE_SERIAL` 后，使用 `python3 tools/package-ksu.py` 生成专属的 `build/m2/ksu-hermes.zip`。模板保留机型、序列号、微信 UID 和监护摘要校验。摘要不符时先审查二进制与构建环境。生成包包含本机标识，应留在私有环境。
- 首次接入前根据[配对说明](pairing-080.md)在手机私有数据目录配置 `network.json` 并核实面板身份。账号变更后重新授权。未知回执只查询，不通过清库、重建绑定或换键来重发。

## Hermes 插件

[插件源码](../extensions/wechat-native/) 只跟随 Hermes 官方最新稳定版。每轮在 Docker-Hermes 解析一次上游正式发布和 Desktop 镜像摘要，把同一个带版本和摘要的引用传给所有检查。在 Debian 隔离环境拉取该引用后，使用同一轮解析得到的环境变量执行验证。

	test -n "$DESKTOP" && bash extensions/wechat-native/scripts/check.sh "$DESKTOP"

测试只使用断网容器、模拟模型和模拟手机。任何跳过都不能作为发布依据。上游 Webapp、定时、会话或项目文件发生变化时停止集成，审查修改点并更新本仓库的兼容层后重新验证。保留已有用户数据和证书的迁移检查。

部署时使用包含目标插件版本的 [Docker-Hermes](https://github.com/jinshenganyuci/Docker-Hermes) 镜像。支持源码锁的构建在 Docker-Hermes 更新 wechat-native.lock.json，校验提交与插件目录后构建，详见[插件分层与升级说明](../extensions/wechat-native/LAYERS.md)。扩展的 Compose 覆盖文件依赖宿主项目根目录的 `compose.yaml`。只复制 Python 文件无法同时接入 WebUI、消息平台管理和例行任务。

管理员本人登录 Hermes 桌面端或 WebUI 后，可在 `default` 会话中使用 `wechat_send` 或内置 MCP，两者均随插件注册。需要从可信客户端[提交 MCP 草稿](features.md#通过-mcp-提交草稿)时，才为该 stdio 服务进程设置 `WN_MCP_ENABLED=1`。服务需要使用已配对的主档案和同一私有账本。附件使用 Hermes 可读取的本地绝对路径。请勿把主档案、投递密钥或私有目录交给外部客户端。

[工作状态提示](features.md#工作状态提示)随 WeChat Native 0.9.0 插件与配套 WebUI 提供。升级内置版镜像后，在主智能体的 WeChat Native 配置页核对是否有「工作状态提示」。旧版手机可用已有的文字和引用能力。使用原生「正在输入」还需升级分身 Hook 与守护进程。

升级前备份数据、工作区和插件私有目录，记录镜像摘要。需要回滚时先暂停消息平台，按 [Docker-Hermes 部署说明](https://github.com/jinshenganyuci/Docker-Hermes/blob/15224022bd1b6a01f5886dd8ab021241a7337caa/docs/DEPLOY.md) 切换已验证镜像，核对账号、游标和待查回执后恢复。不要启动第二个消费者读取同一账号的历史事件。

## 诊断资料

`tools/m2-*` 和 `tools/m5-*` 保留早期验证用途。诊断脚本要求支持 TLS 1.3 的 Python，按需安装 cryptography、Pillow 或 Playwright 及 Chromium。它们依赖独立实验凭据，不能替代日常 App 配对。部分命令会写入设备或实际发送消息，只在单独授权的测试环境使用。

| 环境变量 | 适用场景 |
| --- | --- |
| `HERMES_PHONE_IP` | 诊断用 IPv4 地址，默认 API 和控制台端口分别为 38443、38444 |
| `HERMES_PHONE_ALT_IP` | 可选的实验服务器证书第二个 IPv4 地址 |
| `HERMES_ADB_TRANSPORT`、`HERMES_DEVICE_SERIAL` | 核对 ADB 传输目标与设备硬件身份 |
| `HERMES_ADB_PORT` | 早期黑屏测试的无线调试端口 |
| `HERMES_TEST_CONTACT` | 浏览器诊断中可唯一匹配的测试联系人，仅用于搜索与导出脱敏检查 |
| `ADB` | 可选的 ADB 可执行文件位置 |

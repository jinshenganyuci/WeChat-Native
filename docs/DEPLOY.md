# 构建与部署说明

## 手机端基线

当前源码中，Hook、守护进程和独立面板均为 0.16.0，电源模块为 0.2.0-m2，开机模块为 0.5.0。适配目标为一加 13、PJZ110、微信 8.0.81 / 3240、64 位应用分身。首次部署涉及设备身份、LSPosed 作用域、独立服务账户和密钥配置。现有手机日常使用只需[手机配对](pairing-080.md)。

### 从手机 0.15.0 升级

确认无在途动作，停止守护进程并备份原 APK、守护进程与完整私有数据目录。保留原权限和配对，覆盖安装同签名独立面板和用户 999 的 Hook，替换守护进程并启动。只重启分身微信。核对服务、Hook、管理员、原有授权和 `friend_requests/read`、`friend_requests/send`。手机账本首次启动从版本 7 升至 8。若回退手机，须在停机后同时恢复对应的旧数据备份。仅回滚 Hermes 插件无需回退手机。

### 旧版升级至 0.15.0 的顺序

1. 核对没有待发送或待查动作，备份 Hermes 持久化数据和镜像摘要。手机守护进程停机后备份原版可执行文件、APK 和完整私有数据目录，保持原有属主和权限。**0.15.0 首次启动会把手机账本升级到 SQLite 用户版本 7**。旧守护进程不能直接使用新账本。
2. 保留配对、账本与授权，将手机守护进程、独立配对面板和分身 Hook 一并升级到 0.15.0，只重启分身微信。核对服务与 Hook 就绪、配对未变、原有权限有效，且 `/v1/capabilities` 已声明 `room_grants/receive`。群引用取件由手机逐条标记，仍需核验当前引用和原件。
3. 按[插件更新说明](../extensions/wechat-native/UPDATES.md)部署内置 0.15.0 的 Docker-Hermes 新镜像。这次更新包括 WebUI 和宿主适配，不能从 0.14.x 仅热更 Python。原管理员和好友授权保留，不会自动开放群。启用多智能体托管后，在主档案的微信管理页[逐群授权](../extensions/wechat-native/GROUPS.md)。

| 操作 | 旧手机 | 0.15.0 手机与新版插件 |
| --- | --- | --- |
| 按群授权 | 未提供全群接入 | 当前群成员无需个人白名单。管理员在该群同样只走群档案，附件仅能随本次回复发回原群 |
| 同群引用图片、GIF、文件或视频 | 0.13.0 依赖此前已接收且仍可访问的原始事件 | 有效授权人原生 @ 机器人并引用同群更早的入站附件时，手机核验后可取此前未单独入账的原件 |
| 群内追问与正式回复 | 0.14.0 开始支持管理员引用同群机器人发言免 @ | 只有当前消息原生 @ 机器人或管理员本人引用同群机器人的消息时才触发。正式回复首段文字默认引用当前提问 |
| 管理员在微信群里原生 @ 后给好友、其他群发消息或在原群 @ 成员 | 0.12.0 支持原群普通回复和经 Hermes 调度的投递 | `owner_room_direct/send` 核对管理员群来源及签名，主动外发按当前配对生效 |
| 管理员微信收藏 | 0.12.0 仅支持本人私聊 | `favorites_owner/read` 与 `favorites_owner/send` 支持已验证的管理员入口 |
| 普通回复、入站附件、语音转写和原生引用 | 0.13.0 之前仅验证最近 1 小时的入站来源 | 当前授权持续有效时，来源窗口最长 7 天。实际取件还取决于原件与缓存 |
| 桌面端或网页端先发文件再补文字，发给多个目标，任务动态选择不同好友或群 | 0.10.0 已支持逐个独立的文字和文件动作 | 沿用原协议 |
| 即时 @ 多名成员并附正文 | 0.10.0 的 `room_mention/send` 可逐人发一条真实提醒 | 沿用 0.12.0 的 `room_mention_batch/send` 支持同条多人和无正文提及 |
| 定时任务原生 @ | 0.10.0 不支持 | 沿用 0.12.0 的 `room_mention_cron/send` 允许本人创建的任务原生提及群成员 |
| 管理员本人从微信私聊直接发给好友和群 | 0.10.0 要求第二条私聊凭据 | 沿用 0.12.0 的 `owner_dm_direct/send` 核对管理员原始私聊事件及签名后直接执行 |

[原生群提及](../protocol/README.md#原生群提及)依赖手机守护进程和 Hook 协商。只更新配对面板或只升级 Hermes 镜像不能使旧版 Hook 具备新能力。各入口仍执行外发范围和账号绑定检查。

0.9.0 起，手机的原生「正在输入」能力由守护进程和 Hook 握手协商。屏幕点亮、原始消息过久或微信关闭输入提示时，单次请求也可能无法显示。沿用 0.8.3 起的提交前失败报告协商。旧守护进程未声明支持时，Hook 保守地保留待确认状态。

### 主动投递到好友和群

先核对手机微信账号、当前 Hermes 配对、管理员和投递密钥。插件在有效配对没有既有策略时默认允许本人向好友和群投递。原先明确关闭的设置仍生效，手机独立管理实际的外发授权。升级前已有手机授权、想继续只发给本人的实例，可将 `WN_DELIVERY_SCOPE` 显式设为 `owner_only`。

1. 手机「Hermes 配对 → 主动外发授权」显示已开启时沿用现有设置。首次授权时点「开启主动外发」，核对连接后选「授权当前配对」。若提示原授权无效，先核实账号和配对，再移除原授权并重新开启。
2. 登录 Hermes WebUI 的 `default` 主智能体，在「连接 → 消息平台 → WeChat Native → 微信主动投递」查看或切换「允许主动投递到好友和群」。关闭后，主动投递范围限于本人和文件传输助手。
3. 在默认智能体中可以先查通讯录或群成员。查询不会发消息。发送工具直接执行，不弹出确认单。详见[主动发送](features.md#主动发送)和[定时推送](features.md#定时推送)。

WebUI 显示「此设置由服务环境固定」时，检查服务是否显式设置了 `WN_DELIVERY_SCOPE`。环境变量存在时仅 `confirmed` 允许向好友和群外发。这个兼容值表示投递范围，管理员在 Hermes 中直接发送无需逐条确认。`owner_only` 或其他值都限制为本人和文件传输助手。部分旧 Compose 覆盖文件会自动填入 `owner_only`。改由 WebUI 管理时，应移除环境中的固定值并重建服务，重新核对当前管理员和绑定的设置。

手机面板按当前配对管理主动外发。从 0.13.0 起，开启后也允许已核实的管理员本人在原群收到普通回复，无需另设 `reply.owner-room`。普通成员和其他好友的权限不变。旧版独立授权 `delivery.external` 仍单独有效，面板会提示其状态。需要停用外发时核对两端设置及旧版授权，暂停或改投受影响的例行任务。已开始发送的消息仍可能送达。

### 管理员原群回复

以下管理员能力只适用于未启用群专属档案的群。已开启当前配对主动外发的 0.13.0 及更新版本手机可直接使用管理员原群回复。若希望关闭主动外发，只允许回复本人所在的原群，可以沿用 0.8.4 起提供的独立授权。已授权的群智能体凭本群有效入站事件回复，无需开通主动外发。

1. 核对当前管理员和人员授权列表，保持 WebUI 和手机的主动外发开关关闭。环境已固定为 `WN_DELIVERY_SCOPE=owner_only` 时可保留。从 0.13.0 起，插件默认接受本人群会话，`WN_LIVE_SCOPE=authorized` 只在需要开放已授权好友来信时启用。
2. 核实手机上已绑定管理员的 `favorites.owner`。经授权后，在守护进程私有数据目录将这个文件的内容独立复制为 `reply.owner-room`，使用相同的服务账户属主、属组和 `0600` 权限。不要创建链接或将文件内容带出手机。保持 `delivery.external` 关闭。
3. 核对微信网关在线、手机 Hook 就绪。请管理员使用微信原生提及发起新消息，核对原群的实际回复。已拒绝的消息不会自动补发。

守护进程在接收动作、准备发送和发放许可时重新核验授权。移除 `reply.owner-room` 可关闭这项独立授权。管理员绑定变化后，旧文件对新绑定无效。已开启的当前配对主动外发或旧版外发授权仍可允许原群回复。

管理员本人在群里原生 @ 机器人或引用机器人在同群的发言时，可[创建定时任务](features.md#定时推送)。即时原群普通文字和附件沿用原群回复通道。发送给其他聊天、在群里原生 @ 成员、任务到期推送均经主动投递通道发送，按当前配对的[主动外发授权](#主动投递到好友和群)执行。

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

部署时使用包含目标插件版本的 [Docker-Hermes](https://github.com/jinshenganyuci/Docker-Hermes) 镜像。支持源码锁的构建在 Docker-Hermes 更新 wechat-native.lock.json，校验提交与插件目录后构建，详见[插件分层与升级说明](../extensions/wechat-native/LAYERS.md)。支持[独立插件更新](../extensions/wechat-native/UPDATES.md)的镜像可在微信插件面板检查兼容版本。涉及 WebUI 或调度适配变更时，以面板的镜像升级提示为准。扩展的 Compose 覆盖文件依赖宿主项目根目录的 `compose.yaml`。只复制 Python 文件无法同时接入 WebUI、消息平台管理和例行任务。

本人在默认智能体和后台任务内使用 `wechat_send` 或内置 MCP，不需要生成独立凭据。本人另有独立客户端时，参考[标准 MCP 接入](../extensions/wechat-native/README.md#独立标准-mcp-客户端)，仅给专用 stdio 进程传入 `WN_MCP_OWNER_TOKEN`。该进程随主档案使用已配对的私有账本和媒体策略。勿把私钥、手机投递密钥或主档案复制给客户端。仅打开旧版 `WN_MCP_ENABLED` 无法获得新版权限。

[工作状态提示](features.md#工作状态提示)随 WeChat Native 0.9.0 插件与配套 WebUI 提供。升级内置版镜像后，在主智能体的 WeChat Native 配置页核对是否有「工作状态提示」。旧版手机可用已有的文字和引用能力。使用原生「正在输入」还需升级分身 Hook 与守护进程。

升级前备份数据、工作区和插件私有目录，记录镜像摘要。回退到 0.14.x 前，用新版 WebUI 撤销全部群授权并确认手机同步成功、无未完成发送。再暂停消息平台，按 [Docker-Hermes 部署说明](https://github.com/jinshenganyuci/Docker-Hermes/blob/15224022bd1b6a01f5886dd8ab021241a7337caa/docs/DEPLOY.md) 切换已验证镜像，核对账号、游标和待查回执后恢复。若同时回退手机，需停服并恢复对应版本与升级前的完整冷备，先保全新增数据并处理回执差异。不要启动第二个消费者读取同一账号的历史事件。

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

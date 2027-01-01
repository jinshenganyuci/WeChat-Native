# WeChat Native

把原生微信接入 Hermes 的个人助手通道。手机保留微信登录态并执行原生收发，Hermes 继续管理模型、工具、记忆、会话和例行任务。两端通过局域网直连，手机服务使用 SQLite 持久化事件、任务和回执。

**当前源码版本**为 [Hermes 插件](extensions/wechat-native/) `0.18.2`，手机 Hook、守护进程和独立配对面板 `0.16.0`，协议 `1.0.0-draft.15`。手机端适配一加 13 的分身用户 `999`、微信 `8.0.81 / 3240`。Hook 会检查微信进程、用户、版本和签名。普通桌面的独立配对面板没有微信 Hook。单开微信和其他固件仍需重新适配。

[群智能体与资源服务](extensions/wechat-native/GROUPS.md) · [使用与权限](docs/features.md) · [手机配对](docs/pairing-080.md) · [构建与部署](docs/DEPLOY.md) · [接口协议](protocol/README.md) · [架构评审稿](docs/baseline/wechat-mobile-architecture-8081.md)

## 使用

已部署手机服务和配套 Hermes 的情况下，在桌面打开 **Hermes 配对**，核对账号，复制局域网地址并生成一次性 Token。进入 Hermes WebUI 的 **连接 → 消息平台 → WeChat Native**，输入地址和 Token，点击 **连接微信**，从通讯录核对管理员，再启用平台。Token 五分钟有效。配对完成后使用双向 TLS。

- 支持文字、原生图片、GIF、视频、文件、引用和微信语音转文字。发送前确认媒体格式不兼容时保留原文件。微信已经接手的动作只补查回执，避免重复发送。
- **在群里引用文件**。已授权的发件人可以用微信引用群成员的图片、GIF、文件或视频并原生 @ 机器人，让 Hermes 读取原件。即使机器人之前没收到这份附件，也能在手机核实原件后取回。管理员本人引用机器人在同群发出的消息时可直接追问。群里正式回复的第一段文字默认引用当前提问。[查看引用方式](docs/features.md#群内引用)
- 群聊逐条判断。只有获授权的人在当前消息里原生 @ 机器人，或管理员本人长按引用机器人在同一群发过的消息，才会触发。刚刚 @ 过机器人，接下来与群友的普通聊天也不会交给 Hermes。在主智能体和本人授权的工具中也可以查找和添加[微信收藏](docs/features.md#媒体语音与收藏)。群内的回复全群可见。好友按人授权，使用独立智能体。
- [工作状态提示](docs/features.md#工作状态提示)在 WebUI 显示当前任务。私聊支持短暂的原生「正在输入」，长任务可发文字提示。群聊默认等 10 秒后引用原消息提示一次。

## 在大群开放专属智能体

在「连接 → 消息平台 → WeChat Native → 群智能体」选择目标群，自动创建或绑定独立档案。群里任何人都可原生 @ 机器人提问，无需加好友。**管理员在该群提问、引用机器人时也只使用群档案**，私聊本人仍走 `default`。群成员的会话彼此隔离，直接列在以群名显示的智能体下。

新档案没有已批准的 MCP。可以逐群开放 Telegram 频道搜索、夸克或 UC 分享、AList 访客只读和 X 视频转 GIF。下载后的文件只随本次回复发回原群，群智能体没有本地文件工具或微信主动外发权限。[设置步骤、管理命令与接入示例](extensions/wechat-native/GROUPS.md)

## 主动发送与定时任务

本人登录 Hermes 后使用 `default` 主智能体，也可从已登记管理员的微信私聊、未开群智能体的群内原生 @ 或对机器人同群消息的引用发起。[当前配对允许外发](docs/DEPLOY.md#主动投递到好友和群)时，Hermes 理解上下文，微信插件执行结构化操作，无需确认码。微信好友、其他群成员、独立智能体和受委派的子任务不会因此获得代发权限。

- **接着上文操作**。先让 Hermes 从网盘取文件，再说“发给刚才那个群”。可以一次发给多位好友和多个群，也可以先发文件再补文字，或在同条消息里原生 @ 多位群成员。[查看用法与回执](docs/features.md#主动发送)。
- **在群里直接安排**。管理员本人在未启用群专属档案的群里原生 @ 机器人，可以让它立即向指定好友或群发消息，也可以说“十分钟后把新版排期发到本群”。需要纠正文件名时，再次原生 @ 机器人或引用它的答复。Hermes 负责调度，手机执行微信动作。
- **按条件推送**。[一次性和周期任务](docs/features.md#定时推送)可把报告发给多个微信目标，也能按 Telegram 更新内容决定发给谁、附什么文件、@ 哪些成员。后台无需保持网页登录。
- **直接调用工具**。Hermes 内置微信工具和 MCP。本人使用的[独立标准 MCP 客户端](docs/features.md#独立-mcp-客户端)也能查询、发送和创建任务。

**内置 0.18.0 的镜像可直接热升级至 0.18.2。** [好友申请私聊提醒与审批](extensions/wechat-native/UPDATES.md#好友申请)需要手机 0.16.0，保留原配对。群内搜索、网页提取、画图及识图仍可使用。 更早的镜像请先更新至适配 Hermes 1.1.2 的版本，沿用手机 0.15.0 和现有配对不变。新版支持直接绑定主档案已有的群资源服务，群友原生 @ 后发送 `/new` 或 `/reset` 只重置自己的会话。撤销群授权会删除对应专属档案与历史会话，详见[群操作说明](extensions/wechat-native/GROUPS.md)。

**从 0.14.x 升至 0.15.0 需要更新 Docker-Hermes 镜像。** 本版增加 WebUI 与宿主适配，先[升级手机](docs/DEPLOY.md#手机端基线)，再部署内置 0.15.0 的镜像。群授权默认留空。详见[更新与回退说明](extensions/wechat-native/UPDATES.md)。

## 目录

| 路径 | 作用 |
| --- | --- |
| [android/app](android/app/) | LSPosed 薄 Hook、微信版本适配、收发及回执核验 |
| [android/panel](android/panel/) | 独立桌面配对面板，复用 App 的配对界面与本机通信代码 |
| [android/power](android/power/) | 可选的 ColorOS 电源适配模块 |
| [daemon](daemon/) | Go 守护进程、认证 IPC、账本、媒体传输、配对、HTTPS/SSE 和内嵌控制台 |
| [tools](tools/) | 构建脚本、C 监护、KernelSU 开机模块模板与诊断工具 |
| [protocol](protocol/) | OpenAPI、示例和离线契约检查 |
| [extensions/wechat-native](extensions/wechat-native/) | Hermes 原生 Gateway 插件、管理界面、例行任务适配、打包脚本与测试 |

## 版本对应

配套插件的完整源码维护在本项目的 [extensions/wechat-native](extensions/wechat-native/)，供 [Docker-Hermes](https://github.com/jinshenganyuci/Docker-Hermes) 集成。镜像按微信插件的完整提交号和清单校验源码，构建与发布由 Docker-Hermes 维护。详见[分层与升级说明](extensions/wechat-native/LAYERS.md)。请确认所用镜像已集成需要的版本。更换镜像或回滚前请查阅[部署说明](docs/DEPLOY.md)。

构建不需要真实微信账号、个人证书、配对令牌或聊天数据。上述内容、设备专属模块包、调试输出和历史联调资料均不入库。有关上游授权请参阅 [Hermes 上游声明](LICENSE.upstream)和[电源模块声明](android/power/src/main/assets/NOTICE.txt)。

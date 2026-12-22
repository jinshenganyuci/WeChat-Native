# WeChat Native

把原生微信接入 Hermes 的个人助手通道。手机保留微信登录态并执行原生收发，Hermes 继续管理模型、工具、记忆、会话和例行任务。两端通过局域网直连，手机服务使用 SQLite 持久化事件、任务和回执。

**当前源码版本**为 [Hermes 插件](extensions/wechat-native/) `0.12.1`，手机 Hook、守护进程和独立配对面板 `0.12.0`，协议 `1.0.0-draft.12`。手机端适配一加 13 的分身用户 `999`、微信 `8.0.81 / 3240`。Hook 会检查微信进程、用户、版本和签名。普通桌面的独立配对面板没有微信 Hook。单开微信和其他固件仍需重新适配。

[使用与权限](docs/features.md) · [手机配对](docs/pairing-080.md) · [构建与部署](docs/DEPLOY.md) · [接口协议](protocol/README.md) · [架构评审稿](docs/baseline/wechat-mobile-architecture-8081.md)

## 使用

已部署手机服务和配套 Hermes 的情况下，在桌面打开 **Hermes 配对**，核对账号，复制局域网地址并生成一次性 Token。进入 Hermes WebUI 的 **连接 → 消息平台 → WeChat Native**，输入地址和 Token，点击 **连接微信**，从通讯录核对管理员，再启用平台。Token 五分钟有效。配对完成后使用双向 TLS。

- 支持文字、原生图片、GIF、视频、文件、引用和微信语音转文字。发送前确认媒体格式不兼容时保留原文件。微信已经接手的动作只补查回执，避免重复发送。
- 管理员可在微信私聊中查找和添加收藏。好友授权按人管理，使用独立智能体。管理员可[单独启用原群回复](docs/DEPLOY.md#管理员原群回复)，仅在群内真实 @ 机器人时触发，无需开放主动外发。
- [工作状态提示](docs/features.md#工作状态提示)在 WebUI 显示当前任务。私聊支持短暂的原生「正在输入」，长任务可发文字提示。群聊默认等 10 秒后引用原消息提示一次。

## 主动发送与定时任务

在本人登录的 Hermes 桌面端或 WebUI 使用 `default` 主智能体，也可从管理员本人微信私聊发起。[当前配对允许外发](docs/DEPLOY.md#主动投递到好友和群)时，Hermes 理解上下文，微信插件执行结构化操作，无需确认码。微信好友、其他群成员、独立智能体和受委派的子任务不会因此获得代发权限。

- **接着上文操作**。先让 Hermes 从网盘取文件，再说“发给刚才那个群”。可以一次发给多位好友和多个群，也可以先发文件再补文字，或在同条消息里原生 @ 多位群成员。[查看用法与回执](docs/features.md#主动发送)。
- **直接在群里定时**。管理员本人在微信原生 @ 机器人，可以说“十分钟后把新版排期发到本群”，也可以在后续对话里纠正文件名。Hermes 创建任务，到期将文件投递到原群。已装 `0.12.0` 的手机可继续使用，Hermes 镜像需集成 `0.12.1` 插件。
- **按条件推送**。[一次性和周期任务](docs/features.md#定时推送)可把报告发给多个微信目标，也能按 Telegram 更新内容决定发给谁、附什么文件、@ 哪些成员。后台无需保持网页登录。
- **直接调用工具**。Hermes 内置微信工具和 MCP。本人使用的[独立标准 MCP 客户端](docs/features.md#独立-mcp-客户端)也能查询、发送和创建任务。

旧版手机端 `0.10.0` 可逐人发送带正文的即时原生提醒。同条多人 @、只 @ 不附正文、定时 @ 和管理员微信私聊直接外发需要[升级手机端](docs/DEPLOY.md#手机端基线)。Hermes 端需使用集成新版插件的镜像。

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

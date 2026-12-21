# WeChat Native

把原生微信接入 Hermes 的个人助手通道。手机保留微信登录态并执行原生收发，Hermes 继续管理模型、工具、记忆、会话和例行任务。两端通过局域网直连，手机服务使用 SQLite 持久化事件、任务和回执。

**当前源码版本**为手机 Hook `0.9.0`、守护进程 `0.9.0`、协议 `1.0.0-draft.10` 和 [Hermes 配套插件 `0.9.0`](extensions/wechat-native/)。手机端适配一加 13 的分身用户 `999`、微信 `8.0.81 / 3240`。Hook 会检查微信进程、用户、版本和签名。普通桌面的独立配对面板没有微信 Hook。单开微信和其他固件仍需重新适配。

[使用与权限](docs/features.md) · [手机配对](docs/pairing-080.md) · [构建与部署](docs/DEPLOY.md) · [接口协议](protocol/README.md) · [架构评审稿](docs/baseline/wechat-mobile-architecture-8081.md)

## 使用

已部署手机服务和配套 Hermes 的情况下，在桌面打开 **Hermes 配对**，核对账号，复制局域网地址并生成一次性 Token。进入 Hermes WebUI 的 **连接 → 消息平台 → WeChat Native**，输入地址和 Token，点击 **连接微信**，从通讯录核对管理员，再启用平台。Token 五分钟有效。配对完成后使用双向 TLS。

- 支持文字、原生图片、GIF、视频、文件、引用和微信语音转文字。发送前确认媒体格式不兼容时保留原文件。微信已经接手的动作只补查回执，避免重复发送。
- 管理员可在微信私聊中查找和添加收藏。好友授权按人管理，使用独立智能体。管理员可[单独启用原群回复](docs/DEPLOY.md#管理员原群回复)，仅在群内真实 @ 机器人时触发，主动外发权限保持关闭。
- [工作状态提示](docs/features.md#工作状态提示)在 WebUI 显示当前任务。私聊支持短暂的原生「正在输入」，长任务可发文字提示。群聊默认等 10 秒后引用原消息提示一次。
- 管理员给其他好友或群代发时，先核对确认单中的名称、ID、正文和附件，在原会话另发确认指令。例行任务按创建时确认的目标投递。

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

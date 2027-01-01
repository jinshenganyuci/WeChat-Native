# 发布镜像回归

在一次性 Debian amd64 编译环境的空目录执行。需要 Docker Compose、本地默认 Docker 上下文、Python 3.11+ 和 PyYAML、OpenSSL、Node、Chromium、nsenter 与 playwright-core 1.57.0。使用 Docker-Hermes 的本地 Git 对象读取发布版部署模板，保持原仓库不变。脚本需要进入本次容器网络命名空间的权限，网络段 10.233.115.0/24 和测试端口须空闲。请勿在生产机器运行。

```bash
testdir=/path/to/WeChat-Native/extensions/wechat-native/tests/live_release
export WN_PUBLIC_FIXTURE=1
export NODE_PATH=/path/to/playwright/node_modules
bash "$testdir/prepare.sh" /path/to/Docker-Hermes "$(docker image inspect --format '{{.Id}}' "$TEST_IMAGE")"
bash "$testdir/run.sh"
```

- 将环境变量 TEST_IMAGE 指向按锁文件打包的 Docker-Hermes v1.1.2-full-r3、集成宿主适配与插件 0.18.3 的本地 amd64 镜像。测试校验不可变镜像 ID、上游发行修订、实际内置版本和网关版本。使用原始初始化、登录、安装器、配置迁移和真实 Chromium，不禁用后台安装。主档案可能联网下载 Hermes 默认插件。
- 微信协议对端、模型和五项资源服务均采用合成数据。使用本机生成的独立凭据与 CA 验证 TG、夸克、UC、视频转 GIF 和 AList 匿名访客，检查真实 MCP 请求、工具结果与附件。测试在两种权限状态下回放 DeepSeek 裸工具标记，不调用真实模型。核对群与好友的原生会话重置、主档案工具保留、浏览器零手填授权、匿名附件、重启和两种撤权入口。首次确认后再检查销毁前后的数据库、配置和文件。0.18.0 至 0.18.2 的旧镜像检查 0.18.3 时应返回 image_required。同一宿主兼容版本内另测热更新时，设置 WN_TEST_BUILTIN 为镜像内置版本、WN_TEST_UPGRADE 为目标签名版本并提供对应的更新源，执行升级、回滚和再次升级。
- 验证两类建档均在十秒内完成，等待至少九十秒，检查中文显示名称、默认插件、会话归属和模型输入。在浏览器改 SOUL、模型、视觉、语音，添加并放行 AList。测试成员隔离、引用、附件、重启、撤权和重新授权。断言只在模型收到消息且测试微信对端拿到预期回执后通过。
- 成功时移除本次容器和网络。失败保留隔离现场，任务目录的 `tmp/name` 记录容器和网络名，`logs` 保存测试日志与侧边栏截图。排查后确认标签 `wn.live` 和所属关系再回收。勿归档登录材料、证书私钥或完整数据目录。

启用 WN_PUBLIC_FIXTURE=1 时，测试脚本只在一次性容器的独立网络命名空间中建立 TLS 测试站，检查搜索、网页、画图、引用图片识别和按群关闭视觉。服务使用合成凭据，校验返回图片的群、消息、类型、数量和暂存清理。请勿使用宿主网络模式。

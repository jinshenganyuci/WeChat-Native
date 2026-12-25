# 发布镜像回归

在一次性 Debian amd64 编译环境的空目录执行。需要 Docker Compose、本地默认 Docker 上下文、Python 3.11+ 和 PyYAML、OpenSSL、Node、Chromium、nsenter 与 playwright-core 1.57.0。使用 Docker-Hermes 的本地 Git 对象读取发布版部署模板，保持原仓库不变。脚本需要进入本次容器网络命名空间的权限，网络段 10.233.115.0/24 和测试端口须空闲。请勿在生产机器运行。

```bash
testdir=/path/to/WeChat-Native/extensions/wechat-native/tests/live_release
export NODE_PATH=/path/to/playwright/node_modules
bash "$testdir/prepare.sh" /path/to/Docker-Hermes
bash "$testdir/run.sh"
```

- 使用固定摘要的 v1.0.8 和内置微信插件 0.15.0，运行原始初始化、账号登录、网关、安装器、配置迁移和真实浏览器。未修改镜像中的代码，未关闭后台安装。主档案会联网下载 Hermes 默认插件。
- 仅测试微信协议对端、模型响应与匿名 AList 使用合成输入。绑定和 TLS 证书临时生成，不提供真实凭据。浏览器点击检查、安装、回滚、再次安装。默认通过 GitHub 获取主分支的官方签名包，预期版本为 0.15.1。发布前验收可在外层隔离环境为三个版本下载地址提供待发的相同签名清单和归档，仍需经过镜像原始下载、验签、预检和切换。版本变化后需明确更新基线和预期版本。
- 验证两类建档均在十秒内完成，等待至少九十秒，检查中文显示名称、默认插件、会话归属和模型输入。在浏览器改 SOUL、模型、视觉、语音，添加并放行 AList。测试成员隔离、引用、附件、重启、撤权和重新授权。断言只在模型收到消息且测试微信对端拿到预期回执后通过。
- 成功时移除本次容器和网络。失败保留隔离现场，任务目录的 `tmp/name` 记录容器和网络名，`logs` 保存测试日志与侧边栏截图。排查后确认标签 `wn.live` 和所属关系再回收。勿归档登录材料、证书私钥或完整数据目录。

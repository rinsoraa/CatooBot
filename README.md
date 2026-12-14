# CatooBot 罐头

CatooBot 是一个面向 QQ 的虚拟角色运行时。它用人设、长期记忆、关系和虚拟生活状态组织对话，通过 NapCat 和 OneBot 11 接收消息，通过 OpenAI 兼容接口调用模型。QQ 上用自然语言聊天，配置和管理在 WebUI 里完成。

本仓库提供 **Core、WebUI 和测试源码**，不附带 Windows 安装包、QQ 或 NapCat 程序，也不包含实际账号配置和运行数据。

## 能做什么

- **聊天与消息**：管理私聊和群聊，按会话查看记录；群聊消息显示可用的成员昵称。
- **模型配置**：在桌面界面的「模型」页添加 OpenAI 兼容供应商和模型，绑定聊天与图像理解用途，并测试连通性。语义检索使用单独的 embedding 配置。
- **角色与记忆**：配置人设、关系和长期记忆，查看角色在虚拟生活沙盒里的状态。图片理解和表情包功能取决于对应的模型和配置。

## 从源码运行

准备 Python **3.12 或更新版本**、`uv`，以及用于构建前端的 Node.js **22**。如需接入 QQ，请另外准备 NapCat 和一个可用的 OpenAI 兼容模型服务。

1. **获取源码并安装依赖：**

   ```bash
   git clone https://github.com/rinsoraa/CatooBot.git
   cd CatooBot
   uv sync --frozen
   ```

2. **准备配置。** 将 [`.env.example`](.env.example) 复制为 `.env`，填写模型 API Key、`CATOOBOT_WEB_PASSWORD` 和 `CATOOBOT_ONEBOT_ACCESS_TOKEN`。将 [`config/config.example.yaml`](config/config.example.yaml) 复制为 `config/config.yaml`，按需调整设置，并确认 `web.enabled: true`。不要提交本机的 `.env`、覆盖配置或数据。
3. **构建传统 WebUI：**

   ```bash
   cd webui
   npm ci --no-audit --no-fund
   npm run build
   cd ..
   ```

4. **启动 Core：**

   ```bash
   uv run --frozen python run.py
   ```

   默认后台是 [http://127.0.0.1:8500](http://127.0.0.1:8500)，默认管理员用户名是 `admin`。若配置了自定义端口或用户名，以本机配置为准。

### 桌面界面

如需聊天、消息与模型配置界面，在仓库根目录构建 `webui_app`，再随同 Core 打开 [http://127.0.0.1:8500/app/](http://127.0.0.1:8500/app/)。

```bash
cd webui_app
npm ci --no-audit --no-fund
npm run typecheck
npm run build
cd ..
```

这一步构建的是前端资源，不会生成 Windows 安装程序。前端源码修改后，需要重新运行对应目录里的构建命令。

### 连接 NapCat

在 NapCat 的网络配置中新建 **WebSocket 客户端**。同机部署时，地址用 `ws://127.0.0.1:8080/onebot/v11/ws`；Token 与 CatooBot 的 `CATOOBOT_ONEBOT_ACCESS_TOKEN` 保持一致。由 **NapCat 主动连接 CatooBot**，不是让 CatooBot 连接 NapCat 的管理页面。

### 容器运行

[Dockerfile](Dockerfile) 会构建传统 WebUI；默认镜像不构建 `webui_app`。先准备 `.env` 与配置文件，在容器内将 `onebot.host` 和 `web.host` 设为 `0.0.0.0`，再执行 `docker compose up -d --build`。如两端都在宿主机本地使用，请把 [Compose 配置](docker-compose.yml)中的端口映射绑定到 `127.0.0.1`，不要把管理后台直接暴露到公网。

## 开发与测试

| 路径 | 内容 |
| --- | --- |
| [`app/`](app/) | Core、OneBot 适配、角色与记忆、模型路由和 Web API |
| [`plugins/chat/`](plugins/chat/) | QQ 聊天插件 |
| [`webui/`](webui/) / [`webui_app/`](webui_app/) | 传统 WebUI / 桌面界面前端 |
| [`tests/`](tests/) | Python 回归和集成测试 |

运行 Python 静态检查前，用 `uv sync --frozen --extra dev` 安装开发依赖。完整测试和前端构建命令以 [GitHub Actions 工作流](.github/workflows/ci.yml) 为准。常规回归不需要登录真实 QQ 或调用付费模型。

## 许可与隐私

- 代码使用 [Apache-2.0](LICENSE)，角色素材的授权范围见 [NOTICE](NOTICE)。
- 部署数据由使用方管理。启用模型和视觉服务后，相关文本或图片可能发送给所配置的服务商；具体说明见 [EULA.md](EULA.md)。
- 更新前请备份本地配置与数据。运行中的 SQLite 使用 WAL 时，不要只复制主数据库文件作为备份。

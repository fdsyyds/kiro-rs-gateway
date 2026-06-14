<div align="center">

# 👻 Kiro Gateway

**Kiro API(Amazon Q Developer / AWS CodeWhisperer)代理网关**

同时兼容 **OpenAI** 和 **Anthropic** 接口,自带 Web 管理后台,所有账号/用户/密钥/日志/设置统一存于 SQLite。

[![License: AGPL v3](https://img.shields.io/badge/License-AGPL%20v3-blue.svg)](https://www.gnu.org/licenses/agpl-3.0)
[![Python 3.10+](https://img.shields.io/badge/python-3.10+-blue.svg)](https://www.python.org/downloads/)
[![FastAPI](https://img.shields.io/badge/FastAPI-0.100+-green.svg)](https://fastapi.tiangolo.com/)

*把 Kiro 里的 Claude 等模型接入 Claude Code、Cursor、Cline、Roo Code、Kilo Code、OpenCode、Continue、Obsidian、OpenAI SDK、LangChain 等任意 OpenAI / Anthropic 兼容工具。*

[特性](#-特性) • [支持的模型](#-支持的模型) • [快速开始](#-快速开始) • [首次使用](#-首次使用) • [客户端接入](#-客户端接入) • [部署文档](docs/DEPLOYMENT.md)

</div>

---

## 📌 这是什么

Kiro Gateway 把 Kiro / CodeWhisperer 后端封装成标准的 OpenAI 和 Anthropic API,让你能用任意兼容客户端调用 Kiro 里的模型。

与早期版本最大的不同:**凭证不再写在 `.env` 里**。现在有一个完整的 Web 管理后台(`/admin`),账号、代理用户、API 密钥、请求日志、运行设置全部存在单个 SQLite 文件 `admin.db` 中。部署一个全新实例不需要任何预置凭证——启动后进后台一步步导入即可。

---

## ✨ 特性

| 特性 | 说明 |
|------|------|
| 🖥️ **Web 管理后台** | `/admin` 图形界面管理账号、用户、密钥、日志、设置 |
| 🗄️ **统一 SQLite 存储** | 所有持久化状态只在一个 `admin.db` 文件里 |
| 🔌 **OpenAI 兼容 API** | `/v1/chat/completions`、`/v1/models` |
| 🔌 **Anthropic 兼容 API** | 原生 `/v1/messages` 端点 |
| 👥 **多用户 + 密钥管理** | 为不同客户端发放独立 API 密钥 |
| 🔀 **多账号智能故障转移** | 账号不可用时自动切换(单账号也能正常工作) |
| 🌐 **VPN / 代理支持** | HTTP / SOCKS5,适配国内及受限网络 |
| 🧠 **扩展思考(Reasoning)** | 通过标签注入模拟 extended thinking |
| 👁️ **视觉支持** | 可发送图片给模型 |
| 🔍 **Web 搜索** | 模型可联网检索实时信息 |
| 🛠️ **工具调用** | 支持 function calling |
| 📡 **流式响应** | 完整 SSE 流式支持 |
| 🔄 **自动重试** | 对 403 / 429 / 5xx 自动重试 |
| 🔐 **智能 Token 管理** | 过期前自动刷新 |

---

## 🤖 支持的模型

> ⚠️ 实际可用模型取决于你 Kiro 账号的等级(免费 / 付费)。网关提供的是你的 IDE / CLI 在当前订阅下能用的模型。**准确列表请调用 `GET /v1/models` 或在后台查看。**

下面是免费档常见的模型:

- 🚀 **Claude Sonnet 4.5** — 性能均衡,适合编码、写作和通用任务
- ⚡ **Claude Haiku 4.5** — 极速,适合快速响应、简单任务和聊天
- 📦 **Claude Sonnet 4** — 上一代,依然可靠
- 📦 **Claude 3.7 Sonnet** — 旧版,向后兼容
- 💤 **GLM-5** — 开源 MoE(744B/40B 激活),复杂系统工程与长程 agentic 任务
- 🐋 **DeepSeek-V3.2** — 开源 MoE(685B/37B 激活),编码、推理、通用任务均衡
- 🧩 **MiniMax M2.5 / M2.1** — 开源 MoE(230B/10B 激活),复杂任务与多步工作流
- 🤖 **Qwen3-Coder-Next** — 开源 MoE(80B/3B 激活),编码专精

> 💡 **智能模型名解析:** 无论写 `claude-sonnet-4-5`、`claude-sonnet-4.5` 还是带版本的 `claude-sonnet-4-5-20250929`,网关都会自动归一化。

---

## 🏗️ 架构概览

```
客户端 (Claude Code / Cursor / SDK ...)
      │  Bearer / x-api-key
      ▼
┌─────────────────────────────────────────┐
│  Kiro Gateway (FastAPI, 容器内 :8000)     │
│                                           │
│  /v1/chat/completions  OpenAI 兼容         │
│  /v1/messages          Anthropic 兼容      │
│  /admin                Web 管理后台 (SPA)   │
│  /admin/api/*          后台 API            │
│                                           │
│  ┌─────────────────────────────────────┐  │
│  │ admin.db (SQLite)                   │  │
│  │ 账号 / 用户 / 密钥 / 日志 / 设置      │  │
│  └─────────────────────────────────────┘  │
└─────────────────────────────────────────┘
      │  刷新 token / 转发请求
      ▼
   Kiro / AWS CodeWhisperer (us-east-1)
```

---

## 🚀 快速开始

> 完整、详细的部署说明见 **[部署文档 docs/DEPLOYMENT.md](docs/DEPLOYMENT.md)**。下面是最短路径。

### Docker Compose(推荐)

```bash
git clone git@gitee.com:ssscdx/kiro-gateway-admin.git
cd kiro-gateway-admin

cp .env.example .env        # 按需编辑,国内服务器记得配 VPN_PROXY_URL

docker compose up -d --build
docker compose logs -f      # 看到 "Application ready" 即成功
```

默认监听 `0.0.0.0:43217`,**开箱即外网可访问**(想限制为仅本机,在 `.env` 设 `KG_HOST_BIND=127.0.0.1`)。验证:

```bash
curl http://127.0.0.1:43217/health
```

> ⚠️ 既然默认对公网开放,**首次登录后请立刻把 `admin/admin` 改掉**(见[首次使用](#-首次使用)),这是唯一防线。

### 源码运行

```bash
git clone git@gitee.com:ssscdx/kiro-gateway-admin.git
cd kiro-gateway-admin

python -m venv .venv && source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -r requirements.txt

cp .env.example .env
python main.py              # 默认 0.0.0.0:8000,可加 --port 9000
```

---

## 🔑 首次使用

新部署是一个**空库**,跟着下面四步走:

1. 打开 `http://<地址>:43217/admin`,用默认凭证 **`admin / admin`** 登录。
2. **系统会强制你修改密码** —— 改成一个强密码并保存(改密前无法访问任何功能性接口)。
3. 进入「用户管理」,创建一个**代理用户**并生成 **API 密钥**,这就是客户端调用 `/v1/*` 时用的 key。
4. 进入「账号管理」,导入至少一个 Kiro 账号(支持 Builder ID 登录、IAM SSO、SSO Bearer Token、kiro-cli 本地导入、原始凭证粘贴等)。

> ⚠️ **务必完成第 2 步改密码。** 默认 `admin/admin` 是公开在代码里的,后台一旦暴露公网且未改密码,任何人都能接管。改密后默认凭证立即失效。

---

## 🔗 客户端接入

假设网关地址 `http://your-host:43217`,后台生成的密钥为 `sk-xxxx`。

### OpenAI 兼容

```bash
curl http://your-host:43217/v1/chat/completions \
  -H "Authorization: Bearer sk-xxxx" \
  -H "Content-Type: application/json" \
  -d '{
    "model": "claude-sonnet-4-5",
    "messages": [{"role": "user", "content": "你好"}],
    "stream": true
  }'
```

<details>
<summary>🐍 Python OpenAI SDK</summary>

```python
from openai import OpenAI

client = OpenAI(
    base_url="http://your-host:43217/v1",
    api_key="sk-xxxx",
)

resp = client.chat.completions.create(
    model="claude-sonnet-4-5",
    messages=[{"role": "user", "content": "你好"}],
    stream=True,
)
for chunk in resp:
    if chunk.choices[0].delta.content:
        print(chunk.choices[0].delta.content, end="")
```

</details>

<details>
<summary>🦜 LangChain</summary>

```python
from langchain_openai import ChatOpenAI

llm = ChatOpenAI(
    base_url="http://your-host:43217/v1",
    api_key="sk-xxxx",
    model="claude-sonnet-4-5",
)
print(llm.invoke("你好").content)
```

</details>

### Anthropic 兼容

```bash
curl http://your-host:43217/v1/messages \
  -H "x-api-key: sk-xxxx" \
  -H "anthropic-version: 2023-06-01" \
  -H "Content-Type: application/json" \
  -d '{
    "model": "claude-sonnet-4-5",
    "max_tokens": 1024,
    "messages": [{"role": "user", "content": "你好"}]
  }'
```

<details>
<summary>🐍 Python Anthropic SDK</summary>

```python
import anthropic

client = anthropic.Anthropic(
    api_key="sk-xxxx",
    base_url="http://your-host:43217",
)
resp = client.messages.create(
    model="claude-sonnet-4-5",
    max_tokens=1024,
    messages=[{"role": "user", "content": "你好"}],
)
print(resp.content[0].text)
```

</details>

> Anthropic 端点同时接受 `x-api-key` 和 `Authorization: Bearer`。

---

## ⚙️ 配置

所有配置项见 [`.env.example`](.env.example),常用的几项:

| 变量 | 默认 | 说明 |
|------|------|------|
| `PROXY_API_KEY` | `my-super-secret-password-123` | 初始兜底密钥;正式用法是后台建密钥,后台值会接管 |
| `KG_HOST_BIND` | `0.0.0.0` | (仅 Compose)宿主机绑定网卡,默认对公网开放;设 `127.0.0.1` 限制为仅本机 |
| `KG_HOST_PORT` | `43217` | (仅 Compose)宿主机端口 |
| `ADMIN_DB_PATH` | `/app/data/admin.db` | SQLite 数据库路径 |
| `VPN_PROXY_URL` | 空 | 访问 AWS 的代理,支持 `http://` 和 `socks5://` |
| `LOG_LEVEL` | `INFO` | 日志级别,排障设 `DEBUG` |
| `DEBUG_MODE` | `off` | `off` / `errors` / `all`,开启后把请求体写到 `debug_logs/` |

> 💡 旧版的 `REFRESH_TOKEN` / `KIRO_CREDS_FILE` / `KIRO_CLI_DB_FILE` 已被忽略,账号请在后台管理。

---

## 🌐 VPN / 代理支持

Kiro 走 AWS CodeWhisperer 接口,**国内直连会被墙**。在 `.env` 配置代理即可让网关通过它访问 AWS:

```ini
VPN_PROXY_URL=http://127.0.0.1:7890           # HTTP
VPN_PROXY_URL=socks5://127.0.0.1:1080         # SOCKS5
VPN_PROXY_URL=http://user:pass@proxy:8080     # 带认证
```

支持 HTTP / HTTPS / SOCKS5,认证信息可内嵌在 URL 里。海外服务器通常无需配置。

---

## 📡 API 端点

| 端点 | 方法 | 说明 | 鉴权 |
|------|------|------|------|
| `/` 、`/health` | GET | 健康检查 | 无 |
| `/v1/models` | GET | 模型列表 | `Authorization: Bearer` |
| `/v1/chat/completions` | POST | OpenAI 对话 | `Authorization: Bearer` |
| `/v1/messages` | POST | Anthropic 对话 | `x-api-key` 或 `Bearer` |
| `/admin` | GET | 管理后台页面 | 登录会话 |
| `/admin/api/*` | — | 后台 API | 登录会话 |
| `/docs` | GET | 接口文档 | 无 |

---

## 🔧 故障排查

| 现象 | 处理 |
|------|------|
| `/v1/*` 一直 401 | 还没在后台建代理用户 + 密钥,或密钥填错 |
| 连不上 / 超时 | 网络被墙,配置 `VPN_PROXY_URL` 后重启 |
| 后台点啥都提示改密码 / 403 | 强制改密机制,先完成改密 |
| 第一个请求很慢 | 正常,token 懒加载,首请求要刷新 + 拉模型列表 |
| 重建容器后数据没了 | 检查 `data/` 是否正确挂载,数据全在 `data/admin.db` |

更多排查见 [部署文档](docs/DEPLOYMENT.md#12-常见问题排查)。开启调试日志:`.env` 设 `DEBUG_MODE=errors`,日志落在 `debug_logs/`。

---

## 📜 许可证

本项目采用 **GNU Affero General Public License v3.0 (AGPL-3.0)**。

- ✅ 可自由使用、修改、分发,也可用于商业用途
- ⚠️ 分发软件时**必须公开源码**
- ⚠️ **网络使用即分发** —— 在服务器上运行修改版并对外提供服务时,必须向使用者提供源码
- ⚠️ 衍生作品必须以相同许可证发布

完整条款见 [LICENSE](LICENSE)。

## 🙏 致谢

本项目在 [kiro-gateway](https://github.com/jwadow/kiro-gateway)(作者 [@jwadow](https://github.com/jwadow),AGPL-3.0)基础上二次开发,新增了 Web 管理后台、SQLite 统一存储、多用户密钥管理等功能。感谢原作者的工作。

## ⚠️ 免责声明

本项目与 Amazon Web Services (AWS)、Anthropic、Kiro IDE 无任何关联,亦未获其认可或赞助。请自行承担使用风险,并遵守相关 API 的服务条款。

<div align="center">

**[⬆ 回到顶部](#-kiro-gateway)**

</div>

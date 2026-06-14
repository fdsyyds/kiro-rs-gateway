# Kiro Gateway 部署文档

> 本文档面向自托管部署。Kiro Gateway 把 Kiro / CodeWhisperer 后端封装成
> **OpenAI 兼容**(`/v1/chat/completions`、`/v1/models`)和
> **Anthropic 兼容**(`/v1/messages`)的 API,并自带一个 Web 管理后台(`/admin`)。
> 所有账号、用户、密钥、日志、设置都存在单个 SQLite 文件 `admin.db` 里。

---

## 目录

1. [架构与端口一览](#1-架构与端口一览)
2. [前置要求](#2-前置要求)
3. [方式 A:Docker Compose 部署(推荐)](#3-方式-adocker-compose-部署推荐)
4. [方式 B:源码 / 裸机部署](#4-方式-b源码--裸机部署)
5. [首次启动与安全加固(必读)](#5-首次启动与安全加固必读)
6. [添加 Kiro 账号](#6-添加-kiro-账号)
7. [客户端接入](#7-客户端接入)
8. [环境变量参考](#8-环境变量参考)
9. [数据持久化与备份](#9-数据持久化与备份)
10. [运维:健康检查、日志、升级](#10-运维健康检查日志升级)
11. [安全注意事项](#11-安全注意事项)
12. [常见问题排查](#12-常见问题排查)

---

## 1. 架构与端口一览

服务是一个 FastAPI 应用,容器内监听 `8000`。对外暴露的路由:

| 路由 | 用途 | 鉴权 |
| --- | --- | --- |
| `GET /` 、`GET /health` | 健康检查 | 无 |
| `GET /v1/models` | OpenAI 兼容:模型列表 | `Authorization: Bearer <key>` |
| `POST /v1/chat/completions` | OpenAI 兼容:对话 | `Authorization: Bearer <key>` |
| `POST /v1/messages` | Anthropic 兼容:对话 | `x-api-key: <key>` 或 `Authorization: Bearer <key>` |
| `GET /admin` | 管理后台(SPA 页面) | 登录会话(Cookie) |
| `/admin/api/*` | 管理后台 API | 登录会话(Cookie) |
| `GET /docs` | FastAPI 自动生成的接口文档 | 无 |

**关键事实:**
- 客户端访问 `/v1/*` 用的密钥,是你在管理后台「用户管理」里创建的(代理用户 → API 密钥)。
- Kiro 账号(上游凭证)也全部在管理后台里添加和管理,**不再需要写进 `.env`**。
- 首次部署是一个空库:**没有任何 Kiro 账号、没有任何代理用户**。在你创建第一个代理用户和密钥之前,所有 `/v1/*` 请求都会返回 `401`。

---

## 2. 前置要求

**Docker 方式(推荐):**
- Docker 20.10+ 和 Docker Compose v2

**源码方式:**
- Python 3.10+
- pip

**网络(重要):**
Kiro 走的是 AWS CodeWhisperer 接口,**国内网络直连会被墙**。如果部署在国内服务器,需要准备一个可用的 HTTP / SOCKS5 代理,通过 `VPN_PROXY_URL` 配置(详见[第 8 节](#8-环境变量参考))。部署在海外服务器则通常无需代理。

---

## 3. 方式 A:Docker Compose 部署(推荐)

### 3.1 拉取代码

```bash
git clone git@gitee.com:ssscdx/kiro-gateway-admin.git
cd kiro-gateway-admin
```

> GitHub 私有镜像:`git@github.com:sxiaoF/kiro-gateway-admin.git`(需协作者权限)。

### 3.2 准备 `.env`

```bash
cp .env.example .env
```

最少需要关注这几项(其余保持默认即可):

```ini
# 可选的初始兜底密钥;正式用法是去后台「用户管理」创建密钥
PROXY_API_KEY="改成一串你自己的随机字符串"

# 国内服务器必填:让网关通过代理访问 AWS
# VPN_PROXY_URL="http://127.0.0.1:7890"
# VPN_PROXY_URL="socks5://127.0.0.1:1080"
```

### 3.3 监听地址和端口(默认对外网开放)

`docker-compose.yml` 默认把容器的 `8000` 映射到宿主机的 **`0.0.0.0:43217`** —— **开箱即外网可访问**,clone 下来直接 `docker compose up` 就能从公网连上,无需改任何配置。

> ⚠️ 正因为默认对公网开放,**首次登录后必须立刻把 `admin/admin` 改掉**(见[第 5 节](#5-首次启动与安全加固必读))。这是公网部署的唯一防线。生产环境强烈建议再加一层 Nginx/Caddy 反代 + HTTPS。

如果只想本机访问(例如先在本地试跑),在 `.env` 里加:

```ini
# 只监听回环,外网无法访问
KG_HOST_BIND=127.0.0.1
# 自定义宿主机端口(可选)
KG_HOST_PORT=43217
```

### 3.4 启动

```bash
docker compose up -d --build
```

查看状态和日志:

```bash
docker compose ps
docker compose logs -f
```

看到 `Application ready. Admin panel: /admin` 即启动成功。

### 3.5 验证

```bash
curl http://127.0.0.1:43217/health
# {"status":"healthy","timestamp":"...","version":"..."}
```

然后浏览器打开 `http://<服务器地址>:43217/admin`,进入[第 5 节](#5-首次启动与安全加固必读)。

---

## 4. 方式 B:源码 / 裸机部署

适合本地开发或不想用 Docker 的场景。

```bash
git clone git@gitee.com:ssscdx/kiro-gateway-admin.git
cd kiro-gateway-admin

# 建议用虚拟环境
python -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate

pip install -r requirements.txt

cp .env.example .env             # 按需编辑

# 启动(默认 0.0.0.0:8000)
python main.py

# 或指定端口 / 仅本机
python main.py --host 127.0.0.1 --port 9000
```

配置优先级:**命令行参数 > 环境变量 > 默认值(`0.0.0.0:8000`)**。

生产环境建议用进程管理器(systemd / supervisor / pm2)托管 `python main.py`,并配 Nginx 反向代理 + HTTPS。数据库默认落在项目目录下的 `admin.db`,可用 `ADMIN_DB_PATH` 改路径。

---

## 5. 首次启动与安全加固(必读)

首次启动时,系统会自动创建一个默认管理员账号:

```
用户名:admin
密码:  admin
```

这个默认账号带有「强制改密」标志,**登录后必须先改密码,否则无法访问任何功能性接口**(添加账号、建用户、改设置等敏感端点都会拦截 `must_change_password=1` 的会话)。

**首次登录流程:**

1. 打开 `/admin`,用 `admin / admin` 登录。
2. 系统会要求你立即修改密码 —— 设置一个强密码并保存。
3. 进入「用户管理」,创建一个**代理用户**,并为其生成一个 **API 密钥**。这个密钥就是客户端调用 `/v1/*` 时用的 key。
4. 进入「账号管理」,添加至少一个 Kiro 账号(见[第 6 节](#6-添加-kiro-账号))。

> ⚠️ **务必完成第 2 步改密码**。默认 `admin/admin` 是公开在代码里的,如果你的后台暴露在公网且没改密码,任何人都能登录并接管你的网关。改密后默认凭证立即失效。

---

## 6. 添加 Kiro 账号

在后台「账号管理」里,支持多种导入方式(具体以页面为准):

- **Builder ID 登录**:走 AWS Builder ID 授权流程。
- **IAM Identity Center (SSO) 登录**:填 start URL + region,完成回调。
- **SSO Bearer Token 导入**:粘贴已有的 bearer token。
- **kiro-cli 本地导入**:从本机 kiro-cli 的 SQLite 库导入。
- **原始凭证导入**:直接粘贴 refresh token / 凭证 JSON。

添加多个账号时,网关会按优先级 + 权重做智能故障转移(单账号也能正常工作)。账号超额是可接受的(按量付费场景),不会因为 `usage > limit` 就自动禁用。

> 账号的 token 是**懒加载**的:冷启动时不会预刷新,第一个打到该账号的请求才会触发 token 刷新 + 拉取模型列表。所以第一次请求可能略慢。

---

## 7. 客户端接入

假设你的网关地址是 `http://your-host:43217`,API 密钥是后台生成的 `sk-xxxx`。

### OpenAI 兼容

```bash
curl http://your-host:43217/v1/chat/completions \
  -H "Authorization: Bearer sk-xxxx" \
  -H "Content-Type: application/json" \
  -d '{
    "model": "claude-haiku-4.5",
    "messages": [{"role": "user", "content": "你好"}]
  }'
```

各类 OpenAI 客户端 / SDK,把 `base_url` 指向 `http://your-host:43217/v1`,`api_key` 填你的密钥即可。

### Anthropic 兼容

```bash
curl http://your-host:43217/v1/messages \
  -H "x-api-key: sk-xxxx" \
  -H "Content-Type: application/json" \
  -d '{
    "model": "claude-haiku-4.5",
    "max_tokens": 1024,
    "messages": [{"role": "user", "content": "你好"}]
  }'
```

> Anthropic 端点同时接受 `x-api-key` 和 `Authorization: Bearer`,方便对接不同客户端。
> 可用模型列表见 `GET /v1/models`,或后台页面。

---

## 8. 环境变量参考

完整列表见 `.env.example`,这里列出部署最常用的。**注意:`.env` 里的 Kiro 凭证类变量(`REFRESH_TOKEN` / `KIRO_CREDS_FILE` / `KIRO_CLI_DB_FILE`)已被忽略,账号请在后台管理。**

| 变量 | 默认值 | 说明 |
| --- | --- | --- |
| `PROXY_API_KEY` | `my-super-secret-password-123` | 客户端访问的初始兜底密钥;正式用法是在后台创建用户密钥,后台值会接管 |
| `SERVER_HOST` | `0.0.0.0` | 容器内监听地址(Docker 下保持默认) |
| `SERVER_PORT` | `8000` | 容器内监听端口(Docker 下保持默认) |
| `KG_HOST_BIND` | `0.0.0.0` | **仅 Compose**:宿主机绑定网卡。默认对公网开放;设 `127.0.0.1` 限制为仅本机 |
| `KG_HOST_PORT` | `43217` | **仅 Compose**:宿主机端口 |
| `ADMIN_DB_PATH` | `/app/data/admin.db`(容器)| SQLite 数据库路径 |
| `ADMIN_LOG_RETENTION_DAYS` | `7` | 请求日志保留天数,定时自动清理 |
| `VPN_PROXY_URL` | 空 | 访问 AWS 的代理,支持 `http://` 和 `socks5://`,可带账号密码 |
| `LOG_LEVEL` | `INFO` | 日志级别,排障时设 `DEBUG` |
| `DEBUG_MODE` | `off` | `off` / `errors` / `all`,开启后把请求体写到 `debug_logs/` |
| `WEB_SEARCH_ENABLED` | `true` | 是否自动注入 web_search 工具 |
| `FAKE_REASONING` | `true` | 通过标签注入模拟「扩展思考」 |
| `FIRST_TOKEN_TIMEOUT` | `15` | 首 token 超时秒数,超时则重试 |
| `STREAMING_READ_TIMEOUT` | `300` | 流式响应分块间最大等待秒数 |

---

## 9. 数据持久化与备份

**全部持久化状态只在一个文件:`admin.db`**(账号、会话、代理用户、密钥、请求日志、设置都在里面)。

- **Docker**:已通过 `./data:/app/data` 挂载到宿主机的 `data/` 目录,容器重建不丢数据。
- **源码**:默认在项目根目录 `admin.db`,可用 `ADMIN_DB_PATH` 改位置。

**备份**(停机或低峰期执行):

```bash
# Docker
cp data/admin.db data/admin.db.bak.$(date +%Y%m%d)

# 源码
cp admin.db admin.db.bak.$(date +%Y%m%d)
```

> ⚠️ `admin.db`、`credentials.json`、`state.json`、`data/`、`.env` 都在 `.gitignore` 里,**永远不要提交到 Git**(里面有你的凭证和密钥)。仓库里只有 `.example` 模板。

---

## 10. 运维:健康检查、日志、升级

**健康检查:**

```bash
curl http://127.0.0.1:43217/health
```

Docker 容器内置 HEALTHCHECK,`docker compose ps` 可看到 `healthy` 状态。

**日志:**

```bash
docker compose logs -f          # Docker
# 源码方式直接看进程 stdout / 重定向的日志文件
```

排障时把 `LOG_LEVEL=DEBUG`,需要看请求体时 `DEBUG_MODE=errors`(只记失败请求)或 `all`。

**升级:**

```bash
git pull
docker compose up -d --build    # Docker:重新构建并滚动重启
# 源码:pip install -r requirements.txt 后重启进程
```

数据库不受升级影响(挂载在 `data/`)。建议升级前先备份 `admin.db`。

---

## 11. 安全注意事项

1. **首次登录立刻改掉 `admin/admin`**。默认凭证公开在代码里,不改密码 = 后台裸奔。
2. **默认对公网开放(`0.0.0.0`)**。这是为了开箱即用,但意味着服务一启动就裸暴露在公网上,唯一防线是后台密码和 API key。生产环境强烈建议在前面加 Nginx/Caddy 反代 + HTTPS;若暂时只在本地试跑,可在 `.env` 设 `KG_HOST_BIND=127.0.0.1` 限制为仅本机。
3. **代理密钥要够随机**。`/v1/*` 全靠这个 key 拦截,别用示例里的默认值。
4. **保护好 `admin.db` 和 `.env`**。里面是你所有 Kiro 凭证和密钥,不要进 Git、不要随便拷贝外发。
5. CORS 当前对所有来源开放(`allow_origins=["*"]`),如果你的部署对安全要求高,可在 `main.py` 里收紧。

---

## 12. 常见问题排查

**Q:客户端调用 `/v1/*` 一直返回 401。**
A:你还没在后台创建代理用户 + 密钥,或者密钥填错。去「用户管理」建一个,用生成的 key 调用。

**Q:请求一直超时 / 连不上 AWS。**
A:大概率是网络被墙。配置 `VPN_PROXY_URL` 指向一个可用代理后重启。

**Q:后台登录后点什么都提示需要改密码 / 403。**
A:这是强制改密机制。先完成密码修改,之后所有功能才会解锁。

**Q:第一个请求特别慢。**
A:正常。账号 token 懒加载,首个请求要刷新 token + 拉模型列表,之后会走缓存。

**Q:重建容器后数据没了。**
A:检查 `data/` 目录是否正确挂载(`docker-compose.yml` 的 `volumes`)。数据全在 `data/admin.db`。

**Q:端口 43217 被占用 / 想换端口。**
A:在 `.env` 设 `KG_HOST_PORT=你想要的端口`,然后 `docker compose up -d`。

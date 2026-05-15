# 用户与 API Key 管理 · 设计文档

- 日期：2026-05-16
- 作者：与 Claude 共同设计
- 状态：设计已定稿，待实施

---

## 1. 目标

为 Kiro Gateway 增加多用户与 API Key 管理能力，使每个调用方拥有独立的 key，
并能在管理后台按用户聚合查看请求量、token 用量。

非目标：
- 不做请求体内容审计（用现有 `DEBUG_MODE` 即可）
- 不做用户自助门户，仅 admin 后台单方管理
- 不做按用户配额限流（后续如有需要再扩展）

---

## 2. 关键设计决策

| 决策 | 选择 | 理由 |
|---|---|---|
| 用户与 key 关系 | 一对多（DB 层），一期 UI 限制 1 个 | 表结构一开始就支持扩展，避免日后大改 |
| Key 存储 | 明文 | 自托管小工具，admin 本来就有 DB 全权限；不 hash 才能给用户复制 key |
| Key 格式 | `kg-` + `secrets.token_urlsafe(24)` | 前缀方便识别；URL safe 兼容各种 header |
| `PROXY_API_KEY` env | 完全废弃，无迁移 | 干净；首次启动若 users 空则提示去 admin 建账号 |
| 元数据查询 | 内存 dict，禁止 SQL JOIN | request_logs 是热路径；账号/用户数量小，全装内存 O(1) 查找 |
| 热路径校验 | 仅判 key，不关心用户是否存在 | 用户禁用/删除时同步从 cache 移除即可，热路径无需关心元数据层 |

---

## 3. 数据模型

### 新增表

```sql
CREATE TABLE proxy_users (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    name        TEXT    NOT NULL UNIQUE,
    notes       TEXT,
    enabled     INTEGER NOT NULL DEFAULT 1,
    created_at  INTEGER NOT NULL,
    updated_at  INTEGER NOT NULL
);

CREATE TABLE proxy_api_keys (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id      INTEGER NOT NULL,
    api_key      TEXT    NOT NULL UNIQUE,
    label        TEXT,
    enabled      INTEGER NOT NULL DEFAULT 1,
    last_used_at INTEGER,
    created_at   INTEGER NOT NULL,
    FOREIGN KEY (user_id) REFERENCES proxy_users(id) ON DELETE CASCADE
);

CREATE INDEX idx_proxy_api_keys_user ON proxy_api_keys(user_id);
```

### 现有表改动

```sql
ALTER TABLE request_logs ADD COLUMN user_id INTEGER;
CREATE INDEX idx_request_logs_user ON request_logs(user_id);
```

历史日志 `user_id` 保持 NULL，前端按"未知"显示。

---

## 4. 内存缓存设计

新文件 `kiro/admin/keys_cache.py`：

```python
# 仅装"启用且其用户也启用"的 key
_key_to_user: Dict[str, dict] = {}
# 例：{"kg-xxx": {"user_id": 1, "key_id": 5, "user_name": "老王"}}
```

**关键不变量**：cache 里出现的 key，一定是有效可用的。请求时只做 dict 查找，
不需要再判用户是否存在/启用——这些状态在 cache 构建时已经过滤掉。

### 接口

```python
async def reload() -> None:
    """全量重载 cache，admin 写操作后调用。"""

def lookup(api_key: str) -> Optional[dict]:
    """O(1) 查找；命中返回 dict，未命中返回 None。"""

def list_users() -> List[dict]:
    """筛选器下拉用，从 cache 拿用户列表，不查 DB。"""

def mark_used(key_id: int) -> None:
    """记录最近使用时间到内存 dirty dict，由后台任务刷盘。"""
```

### 失效策略

- 启动时 `reload()` 一次
- 每个 admin 写入路径（建/改/删 user 或 key、启用状态切换）事务提交后立即 `reload()`
- 不靠 TTL，避免"刚禁用的 key 还能用 N 秒"的窗口

### `last_used_at` 写入

热路径只更新内存 dirty dict，后台任务每 60 秒批量 flush 一次。
worker 退出时强制 flush。误差最多 60s，对业务无感。

### 顺手修复：`account_meta_cache`

新文件 `kiro/admin/account_meta_cache.py`，结构同上：

```python
_account_meta: Dict[str, dict] = {}  # account_id → {"email", "alias"}
```

回退之前 `stats.py` 中的 SQL JOIN，改用此 cache 在 Python 层补字段。
（这是 P3 阶段顺手还的债。）

---

## 5. 热路径校验

### 现有入口

`kiro/routes_anthropic.py`、`kiro/routes_openai.py` 现在都校验 `PROXY_API_KEY`。
统一替换为：

```python
async def verify_proxy_key(authorization: str = Header(...)) -> dict:
    token = _extract_bearer(authorization)
    if not token:
        raise HTTPException(401, {"error": "missing api key"})
    user = keys_cache.lookup(token)
    if not user:
        raise HTTPException(401, {"error": "invalid api key"})
    keys_cache.mark_used(user["key_id"])
    return user  # 挂到 request.state.user，后续日志写入用
```

错误信息统一不区分 invalid / disabled / 不存在，避免侧信道泄露。

### 日志写入

`request_logs` 写入处增加 `user_id` 字段，从 `request.state.user["user_id"]` 取。

---

## 6. Admin API

```
GET    /admin/api/users
POST   /admin/api/users                  body: {name, notes}
GET    /admin/api/users/{id}             含 keys 列表与统计
PUT    /admin/api/users/{id}             body: {name, notes, enabled}
DELETE /admin/api/users/{id}             级联删 keys；request_logs 保留但 user_id 置 NULL

POST   /admin/api/users/{id}/keys        body: {label}；服务端生成 key
PUT    /admin/api/keys/{id}              body: {label, enabled}
DELETE /admin/api/keys/{id}
POST   /admin/api/keys/{id}/regenerate   原子操作：生成新值，旧值立即失效

GET    /admin/api/users/{id}/stats       仿 account_stats 结构
```

每次写操作完成后调 `keys_cache.reload()`。

---

## 7. UI

### 侧边栏新增"用户"菜单

**用户列表**（一行一用户）：

| 列 | 说明 |
|---|---|
| 用户名 | 点击进详情 |
| 备注 | |
| API Key | `kg-abc...xyz` 复制按钮 + hover 显示完整 |
| 状态 | 启用/禁用开关 |
| 今日请求 | 从 cache 聚合 |
| 总 Tokens | |
| 最后使用 | 相对时间 |
| 操作 | 编辑 / 重置 key / 删除 |

**新建用户**弹窗：仅"用户名 + 备注"，提交后服务端返回新生成的 key，
弹窗显示并提示"立即复制保存"。

**重置 key** 用 `el-message-box` 强提示："旧 key 将立即失效，所有客户端需更换"。

### 用户详情页

复用现有账号详情页布局：
- 顶部 4 卡：今日 / 本月 / 平均延迟 / 总 tokens
- 折线图：近 7 天日请求趋势
- 饼图：模型分布
- 列表：该用户最近 50 条请求

### 请求日志页加强

- 在"账号"列后插入"用户"列（显示用户名，无匹配显示空）
- 筛选器加"用户"下拉框（来源 `keys_cache.list_users()`）

### 设置页清理

移除 `proxy_api_key` 字段（含 `settings_cache` 内对应逻辑）。

---

## 8. 启动行为（无迁移）

```
lifespan startup:
    keys_cache.reload()
    if proxy_users 表为空:
        log.warn("未配置任何用户，所有 /v1/* 请求将返回 401。请登录 /admin 创建用户。")
```

env 里的 `PROXY_API_KEY` 不再被任何代码读取（保留只是为了不破坏现有 `.env` 文件）。

---

## 9. 错误处理

| 场景 | HTTP | 响应 |
|---|---|---|
| 无 Authorization header | 401 | `{"error":"missing api key"}` |
| Key 不在 cache（不存在/禁用/用户禁用） | 401 | `{"error":"invalid api key"}` |
| Admin 删除 user | 级联删 keys；`request_logs.user_id` 置 NULL；cache reload | — |
| Admin 删除 key | DB 删；cache reload | — |
| 重复用户名 | 400 | `{"error":"name already exists"}` |
| 重复 key（极小概率冲突） | 重试生成最多 3 次 | — |

---

## 10. 测试范围

必测：
1. `keys_cache.reload()`：初始 load / 增删改后 load 内容正确
2. `lookup()`：命中 / 未命中 / 启用切换后命中变化
3. 用户禁用 → 其所有 key 立即从 cache 消失
4. `last_used_at` flush：60s 批量、shutdown 强制
5. Admin API 全量鉴权（必须 admin session）
6. `request_logs.user_id` 写入正确性
7. 启动时 users 空 → warn log + 所有 `/v1/*` 401

不测：
- UI 交互（手测）
- SQLite 性能（数据量级小）

---

## 11. 分期实施

### P1 · 核心（最小可用）

- DB schema 改动 + 自动迁移
- `keys_cache` 模块 + 启动加载
- 校验集成（`/v1/*`）
- 最小 Admin API（users/keys CRUD + regenerate）
- 启动 warn 提示

完成后系统功能层面已可用，靠 admin API 直接操作即可。

### P2 · UI

- 用户列表页（含新建/编辑/删除/重置 key）
- 请求日志页加用户列与筛选
- 设置页移除 `proxy_api_key`

### P3 · 增强 + 还债

- 用户详情统计页
- `account_meta_cache` 重构 `stats.py`（回退 JOIN）
- `last_used_at` 后台 flush 任务

---

## 12. 风险与权衡

| 风险 | 缓解 |
|---|---|
| Key 明文存储被 DB 文件泄露 | admin.db 文件权限控制；备份加密自理 |
| 客户端切 key 期间断流 | UI 重置 key 强提示；用户自行选择时机 |
| cache 与 DB 不一致 | 所有写路径强制 reload；cache 失败不影响 DB |
| 历史 `request_logs.user_id` 为 NULL | 前端"未知"展示；接受 |

---

## 13. 未来可扩展点（不在本期）

- per-user 配额与限流
- per-user 请求体审计（独立表 + TTL）
- 一个用户多个 key 的 UI 完全放开
- key hash 化（schema 加 `api_key_hash` 列即可，不破坏现有结构）
- IP 白名单

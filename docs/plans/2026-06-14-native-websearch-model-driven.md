# Native web_search 模型驱动 + 搜后思考 实现计划

> **For Claude:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task.

**Goal:** 让 Anthropic 原生 web_search（Path A）不再"抠 query 然后甩原始搜索结果"，改为「模型自己决定搜什么 → 执行搜索 → 把结果喂回模型 → 模型带着思考写出综合答案」。

**Architecture:** 在 `mcp_tools.py` 内新增一个**自包含的编排函数** `handle_native_web_search_anthropic`。它做两次 Kiro 调用：第一次（非流式 collect）让模型决定是否搜索及 query；若模型发起 web_search，则执行 MCP，把 `tool_use`+`tool_result(搜索结果)` 拼回对话、并**移除 web_search 工具**（防止二次搜索），第二次调用 Kiro 并把模型的 thinking+答案流式转给客户端。**完全不修改** failover 主循环和 `stream_kiro_to_anthropic` 解析器。

**Tech Stack:** Python / FastAPI / Pydantic / pytest + pytest-asyncio。

---

## 范围与取舍（先读）

- **只改 Anthropic Path A**。OpenAI 的原生 web_search 路径、以及 Path B（`WEB_SEARCH_ENABLED` 自动注入）保持现状，留作后续单独处理。
- **不修改 `stream_kiro_to_anthropic`**（解析器）。代价：v1 在**流式**输出里**不再单独渲染** `server_tool_use` / `web_search_tool_result` 这两个原生"来源块"——因为要把它们作为前缀块插到流里、又不和解析器自带的 `message_start`/索引冲突，必须给解析器加 offset 参数，而这违背"不碰解析器"的约束。客户端会看到一个正常的「thinking + 综合答案」响应（模型在内部已使用搜索结果，答案里会内联引用来源）。这直接解决用户的核心抱怨（"搜完没思考、只甩一堆文本"）。来源块 UI 作为未来增强。
- **单次搜索上限**：第二次调用前从工具列表移除 web_search，模型无法在同一请求内反复搜索。跨请求（客户端下一轮）仍可再次搜索。
- **不接入 account_manager 统计**：与现有 Path A 行为一致（Path A 提前 return，本就不走 failover 的 token 统计）。Kiro 侧仍按量计费，仅管理面板不计这部分。

## 关键数据流

```
client /v1/messages (tools 含 type=web_search_*)
  -> 路由 Path A 检测到 -> handle_native_web_search_anthropic(request, request_data, account)
      1. 把原生 web_search 工具转成普通函数工具(其余工具保留)
      2. 第一次 Kiro 调用 (collect_anthropic_response) -> 拿到完整 assistant 消息 dict
      3. 在 dict 里找 name==web_search 的 tool_use:
         - 没有 -> 透传第一次结果 (stream: 由 dict 合成 SSE; 非stream: 直接返回 dict)
         - 有   -> 取 query -> call_kiro_mcp_api(query) -> summary 文本
                   构造第二次 request_data:
                     messages + assistant[{tool_use web_search}] + user[{tool_result summary}]
                     tools 移除 web_search
                   第二次 Kiro 调用:
                     - stream: 直接 yield from stream_kiro_to_anthropic (真实流式 thinking+答案)
                     - 非stream: 返回 collect_anthropic_response 的 dict
```

---

## Task 1: 工具转换助手 `convert_native_web_search_to_function_tool`

**Files:**
- Modify: `kiro/mcp_tools.py`
- Test: `tests/unit/test_mcp_tools.py`

把 `tools` 里 `type` 以 `web_search` 开头（或 name=="web_search" 且带 type）的原生工具，替换为标准的 `web_search` 函数工具（`type=None` + `input_schema`），其余工具原样保留。返回 `(new_tools, had_native)`。

**Step 1: 写失败测试**

```python
class TestConvertNativeWebSearchTool:
    def test_converts_native_tool_to_function_tool(self):
        from kiro.mcp_tools import convert_native_web_search_to_function_tool
        from kiro.models_anthropic import AnthropicTool
        tools = [AnthropicTool(type="web_search_20250305", name="web_search", max_uses=5)]
        new_tools, had_native = convert_native_web_search_to_function_tool(tools)
        assert had_native is True
        assert len(new_tools) == 1
        t = new_tools[0]
        assert t.type is None
        assert t.name == "web_search"
        assert t.input_schema is not None
        assert "query" in t.input_schema["properties"]

    def test_keeps_other_tools_untouched(self):
        from kiro.mcp_tools import convert_native_web_search_to_function_tool
        from kiro.models_anthropic import AnthropicTool
        other = AnthropicTool(name="read_file", input_schema={"type":"object","properties":{}})
        ws = AnthropicTool(type="web_search_20250305", name="web_search")
        new_tools, had_native = convert_native_web_search_to_function_tool([other, ws])
        assert had_native is True
        names = [t.name for t in new_tools]
        assert "read_file" in names and "web_search" in names
        rf = next(t for t in new_tools if t.name == "read_file")
        assert rf.input_schema == {"type":"object","properties":{}}

    def test_no_native_returns_false(self):
        from kiro.mcp_tools import convert_native_web_search_to_function_tool
        from kiro.models_anthropic import AnthropicTool
        other = AnthropicTool(name="read_file", input_schema={"type":"object","properties":{}})
        new_tools, had_native = convert_native_web_search_to_function_tool([other])
        assert had_native is False
        assert len(new_tools) == 1
```

**Step 2: 跑测试确认失败** — `pytest tests/unit/test_mcp_tools.py::TestConvertNativeWebSearchTool -v` → ImportError。

**Step 3: 实现**

```python
def convert_native_web_search_to_function_tool(tools):
    """Replace Anthropic native web_search tool(s) with a plain function tool.

    Returns (new_tools, had_native).
    """
    from kiro.models_anthropic import AnthropicTool
    if not tools:
        return tools, False
    had_native = False
    new_tools = []
    for tool in tools:
        ttype = getattr(tool, "type", None)
        tname = getattr(tool, "name", "")
        is_native_ws = (ttype is not None and str(ttype).startswith("web_search")) \
            or (tname == "web_search" and ttype is not None)
        if is_native_ws:
            had_native = True
            new_tools.append(AnthropicTool(
                name="web_search",
                description="Search the web for current information. Use when you need up-to-date data from the internet.",
                input_schema={
                    "type": "object",
                    "properties": {"query": {"type": "string", "description": "Search query"}},
                    "required": ["query"],
                },
            ))
        else:
            new_tools.append(tool)
    return new_tools, had_native
```

**Step 4: 跑测试确认通过。**

**Step 5: Commit** — `feat(websearch): add native web_search -> function tool converter`

---

## Task 2: 提取 web_search 调用助手 `extract_web_search_tooluse`

**Files:** Modify `kiro/mcp_tools.py`; Test `tests/unit/test_mcp_tools.py`

从 `collect_anthropic_response` 返回的 message dict 里找出 `type=="tool_use" and name=="web_search"` 的块，返回 `(tool_use_id, query)`，否则 `None`。

**Step 1: 失败测试**

```python
class TestExtractWebSearchTooluse:
    def test_finds_web_search_call(self):
        from kiro.mcp_tools import extract_web_search_tooluse
        msg = {"content": [
            {"type": "thinking", "thinking": "need to search"},
            {"type": "tool_use", "id": "srvtoolu_x", "name": "web_search", "input": {"query": "weather tokyo"}},
        ]}
        assert extract_web_search_tooluse(msg) == ("srvtoolu_x", "weather tokyo")

    def test_returns_none_when_no_web_search(self):
        from kiro.mcp_tools import extract_web_search_tooluse
        msg = {"content": [{"type": "text", "text": "hi"}]}
        assert extract_web_search_tooluse(msg) is None

    def test_ignores_other_tools(self):
        from kiro.mcp_tools import extract_web_search_tooluse
        msg = {"content": [{"type": "tool_use", "id": "t1", "name": "read_file", "input": {"path": "a"}}]}
        assert extract_web_search_tooluse(msg) is None

    def test_empty_query_returns_none(self):
        from kiro.mcp_tools import extract_web_search_tooluse
        msg = {"content": [{"type": "tool_use", "id": "t", "name": "web_search", "input": {}}]}
        assert extract_web_search_tooluse(msg) is None
```

**Step 3: 实现**

```python
def extract_web_search_tooluse(message_dict):
    """Return (tool_use_id, query) for the first web_search tool_use, else None."""
    content = message_dict.get("content") if isinstance(message_dict, dict) else None
    if not isinstance(content, list):
        return None
    for block in content:
        if not isinstance(block, dict):
            continue
        if block.get("type") == "tool_use" and block.get("name") == "web_search":
            query = (block.get("input") or {}).get("query", "")
            if isinstance(query, str) and query.strip():
                return block.get("id", ""), query.strip()
    return None
```

**Step 4-5:** 跑通过；commit `feat(websearch): add web_search tool_use extractor`

---

## Task 3: 第二轮请求构造助手 `build_second_turn_request`

**Files:** Modify `kiro/mcp_tools.py`; Test `tests/unit/test_mcp_tools.py`

基于原 `request_data`，追加 `assistant{tool_use web_search}` + `user{tool_result summary}` 两条消息，并从 tools 中移除 web_search。返回新的 `AnthropicMessagesRequest`（用 `model_copy`）。

**Step 1: 失败测试**

```python
class TestBuildSecondTurnRequest:
    def _base_request(self):
        from kiro.models_anthropic import AnthropicMessagesRequest, AnthropicMessage, AnthropicTool
        return AnthropicMessagesRequest(
            model="claude-sonnet-4.5",
            messages=[AnthropicMessage(role="user", content="今天东京天气?")],
            tools=[AnthropicTool(name="web_search", description="x",
                                 input_schema={"type":"object","properties":{"query":{"type":"string"}},"required":["query"]})],
            stream=True,
        )

    def test_appends_tooluse_and_toolresult(self):
        from kiro.mcp_tools import build_second_turn_request
        rd = self._base_request()
        out = build_second_turn_request(rd, "srvtoolu_x", "tokyo weather", "<web_search>...results...</web_search>")
        assert len(out.messages) == 3
        assert out.messages[1].role == "assistant"
        assert out.messages[2].role == "user"
        # assistant has the web_search tool_use
        a_blocks = out.messages[1].content
        assert any(b.get("type") == "tool_use" and b.get("name") == "web_search" for b in a_blocks)
        # user has tool_result referencing same id
        u_blocks = out.messages[2].content
        assert any(b.get("type") == "tool_result" and b.get("tool_use_id") == "srvtoolu_x" for b in u_blocks)

    def test_drops_web_search_tool(self):
        from kiro.mcp_tools import build_second_turn_request
        rd = self._base_request()
        out = build_second_turn_request(rd, "id", "q", "summary")
        names = [t.name for t in (out.tools or [])]
        assert "web_search" not in names

    def test_original_request_not_mutated(self):
        from kiro.mcp_tools import build_second_turn_request
        rd = self._base_request()
        _ = build_second_turn_request(rd, "id", "q", "summary")
        assert len(rd.messages) == 1
        assert any(t.name == "web_search" for t in rd.tools)
```

**Step 3: 实现**

```python
def build_second_turn_request(request_data, tool_use_id, query, summary_text):
    """Append tool_use + tool_result turns and drop web_search from tools."""
    from kiro.models_anthropic import AnthropicMessage
    assistant_msg = AnthropicMessage(role="assistant", content=[
        {"type": "tool_use", "id": tool_use_id, "name": "web_search", "input": {"query": query}},
    ])
    user_msg = AnthropicMessage(role="user", content=[
        {"type": "tool_result", "tool_use_id": tool_use_id, "content": summary_text},
    ])
    new_messages = list(request_data.messages) + [assistant_msg, user_msg]
    new_tools = None
    if request_data.tools:
        new_tools = [t for t in request_data.tools if getattr(t, "name", "") != "web_search"]
        if not new_tools:
            new_tools = None
    return request_data.model_copy(update={"messages": new_messages, "tools": new_tools})
```

**Step 4: 验证 anthropic_to_kiro 能接受第二轮请求（读 + 测）**

- 读 `kiro/converters_core.py` 约 1450-1490 行，确认「有 toolResults 但 tools 为空 → 转文本」的回退逻辑存在（避免 Kiro 拒绝）。
- 加一条集成式单测：

```python
    def test_anthropic_to_kiro_accepts_second_turn(self):
        from kiro.mcp_tools import build_second_turn_request
        from kiro.converters_anthropic import anthropic_to_kiro
        rd = self._base_request()
        out = build_second_turn_request(rd, "id", "q", "SEARCH_SUMMARY_TEXT")
        payload = anthropic_to_kiro(out, "conv-id", "")
        assert "conversationState" in payload
        # 搜索摘要文本应进入历史(或当前消息/toolResults)
        blob = json.dumps(payload, ensure_ascii=False)
        assert "SEARCH_SUMMARY_TEXT" in blob
```

若该测试失败（Kiro 拒绝 toolResults 无 tools），改为第二轮**保留** web_search 工具定义但通过其它机制防止再次搜索；以测试结果为准，不臆测。

**Step 5: Commit** — `feat(websearch): build second-turn request with tool_result`

---

## Task 4: dict→SSE 合成助手 `emit_message_dict_as_sse`（透传场景用）

**Files:** Modify `kiro/mcp_tools.py`; Test `tests/unit/test_mcp_tools.py`

把一个完整的 Anthropic message dict 合成为 SSE 事件序列（message_start → 每个块 start/delta/stop → message_delta → message_stop）。text/thinking 文本按 ~100 字符分块成 delta；tool_use 用 input_json_delta。

**Step 1: 失败测试**（收集所有 yield，断言含 message_start / 文本 delta / message_stop）

```python
class TestEmitMessageDictAsSse:
    @pytest.mark.asyncio
    async def test_emits_text_message(self):
        from kiro.mcp_tools import emit_message_dict_as_sse
        msg = {"id":"msg_1","model":"m","content":[{"type":"text","text":"hello world"}],
               "usage":{"input_tokens":3,"output_tokens":2}}
        events = [e async for e in emit_message_dict_as_sse(msg, "m")]
        blob = "".join(events)
        assert "message_start" in blob
        assert "text_delta" in blob and "hello" in blob
        assert "message_stop" in blob

    @pytest.mark.asyncio
    async def test_emits_thinking_and_tooluse(self):
        from kiro.mcp_tools import emit_message_dict_as_sse
        msg = {"id":"m","model":"m","content":[
            {"type":"thinking","thinking":"hmm","signature":"sig"},
            {"type":"tool_use","id":"t","name":"read_file","input":{"path":"a"}},
        ],"usage":{"input_tokens":1,"output_tokens":1}}
        blob = "".join([e async for e in emit_message_dict_as_sse(msg, "m")])
        assert "thinking_delta" in blob
        assert "input_json_delta" in blob and "read_file" in blob
```

**Step 3: 实现**（复用 `from kiro.streaming_anthropic import format_sse_event`；逐块发事件；text/thinking 按 chunk_size=100 切；tool_use 发 input_json_delta；末尾 message_delta(stop_reason 依据有无 tool_use)+message_stop）。

**Step 4-5:** 跑通过；commit `feat(websearch): add message-dict to SSE synthesizer`

---

## Task 5: Kiro 调用封装 `_kiro_collect` / `_kiro_stream`

**Files:** Modify `kiro/mcp_tools.py`; Test `tests/unit/test_mcp_tools.py`

把"建 payload→建 KiroHttpClient→request_with_retry→collect/stream→close"封装成两个内部函数，便于编排与测试（测试只 patch 这两个）。镜像 `routes_anthropic.py` legacy 分支（763-820、962-991 行）的做法。

```python
async def _kiro_collect(request, account, request_data) -> dict:
    from kiro.converters_anthropic import anthropic_to_kiro
    from kiro.http_client import KiroHttpClient
    from kiro.utils import generate_conversation_id
    from kiro.auth import AuthType
    from kiro.config import VPN_PROXY_URL
    from kiro.admin.settings_cache import resolve_proxy_url
    from kiro.streaming_anthropic import collect_anthropic_response

    auth_manager = account.auth_manager
    conv = generate_conversation_id()
    profile_arn = auth_manager.profile_arn if (auth_manager.auth_type == AuthType.KIRO_DESKTOP and auth_manager.profile_arn) else ""
    payload = anthropic_to_kiro(request_data, conv, profile_arn)
    url = f"{auth_manager.api_host}/generateAssistantResponse"
    proxy_url = resolve_proxy_url(account.config.get("proxy_url",""), VPN_PROXY_URL) or None
    http_client = KiroHttpClient(auth_manager, shared_client=request.app.state.http_client, proxy_url=proxy_url)
    try:
        resp = await http_client.request_with_retry("POST", url, payload, stream=True)
        if resp.status_code != 200:
            try: await resp.aclose()
            except Exception: pass
            raise RuntimeError(f"Kiro returned {resp.status_code}")
        msgs = [m.model_dump() for m in request_data.messages]
        tools = [t.model_dump() for t in request_data.tools] if request_data.tools else None
        return await collect_anthropic_response(resp, request_data.model, account.model_cache, auth_manager,
                                                request_messages=msgs, request_tools=tools, request_system=request_data.system)
    finally:
        await http_client.close()


async def _kiro_stream(request, account, request_data):
    # 同上构建, 但 yield from stream_kiro_to_anthropic, 在 finally 里 close
    ...
```

**测试**：patch `kiro.mcp_tools.KiroHttpClient` 返回 mock（`request_with_retry` 返回 status 200 mock response），patch `collect_anthropic_response` 返回固定 dict；断言 `_kiro_collect` 返回该 dict、且 `http_client.close()` 被调用。`_kiro_stream` 类似，断言透传 chunk 且 close 被调用。

**Commit** — `feat(websearch): wrap kiro collect/stream calls`

---

## Task 6: 编排函数 `handle_native_web_search_anthropic`

**Files:** Modify `kiro/mcp_tools.py`; Test `tests/unit/test_mcp_tools.py`

```python
async def handle_native_web_search_anthropic(request, request_data, account):
    from fastapi.responses import JSONResponse, StreamingResponse
    # 1. 转工具
    new_tools, _ = convert_native_web_search_to_function_tool(request_data.tools)
    first_rd = request_data.model_copy(update={"tools": new_tools, "stream": False})
    # 2. 第一次调用 (collect)
    try:
        first = await _kiro_collect(request, account, first_rd)
    except Exception as e:
        return JSONResponse(status_code=502, content={"type":"error","error":{"type":"api_error","message":f"web_search first call failed: {e}"}})
    found = extract_web_search_tooluse(first)
    # 3a. 模型未搜索 -> 透传
    if not found:
        if request_data.stream:
            async def gen():
                async for ev in emit_message_dict_as_sse(first, request_data.model):
                    yield ev
            return StreamingResponse(gen(), media_type="text/event-stream",
                                     headers={"Cache-Control":"no-cache","Connection":"keep-alive"})
        return JSONResponse(content=first)
    # 3b. 执行搜索
    tool_use_id, query = found
    logger.info(f"WebSearch (Path A model-driven) query: {query}")
    _mcp_id, results = await call_kiro_mcp_api(query, account.auth_manager)
    if results is None:
        return JSONResponse(status_code=502, content={"type":"error","error":{"type":"api_error","message":"Web search failed."}})
    summary = generate_search_summary(query, results)
    second_rd = build_second_turn_request(
        request_data.model_copy(update={"tools": new_tools}), tool_use_id, query, summary)
    # 4. 第二次调用
    if request_data.stream:
        async def gen2():
            async for ev in _kiro_stream(request, account, second_rd.model_copy(update={"stream": True})):
                yield ev
        return StreamingResponse(gen2(), media_type="text/event-stream",
                                 headers={"Cache-Control":"no-cache","Connection":"keep-alive"})
    second = await _kiro_collect(request, account, second_rd.model_copy(update={"stream": False}))
    return JSONResponse(content=second)
```

**测试**（patch `_kiro_collect`/`_kiro_stream`/`call_kiro_mcp_api`）：

- `test_passthrough_no_search_nonstream`: 第一次返回纯 text dict（stream=False）→ 返回该 JSON，`call_kiro_mcp_api` 未被调用。
- `test_search_flow_nonstream`: 第一次返回含 web_search tool_use 的 dict；mock MCP 返回结果；`_kiro_collect` 第二次返回 thinking+text dict → 最终 JSON 含 thinking 与 text；断言 `call_kiro_mcp_api` 收到正确 query；断言第二次请求的 tools 不含 web_search。
- `test_search_flow_stream`: stream=True，断言返回 StreamingResponse 且其内容来自 `_kiro_stream`（mock 成 yield 固定事件）。
- `test_mcp_failure_returns_502`。

**Commit** — `feat(websearch): model-driven native web_search orchestrator`

---

## Task 7: 路由接线（Anthropic Path A 改指向新函数）

**Files:** Modify `kiro/routes_anthropic.py:60, 306-328`; Test `tests/unit/test_routes_anthropic.py`

- 顶部 import 增加 `handle_native_web_search_anthropic`。
- Path A 分支里把
  `return await handle_native_web_search(request, request_data, auth_manager, api_format="anthropic")`
  改为
  `return await handle_native_web_search_anthropic(request, request_data, account)`
  （`account` 在该分支已取得）。
- 保留旧 `handle_native_web_search`（OpenAI 仍可能用），不动。

**测试**：在 `test_routes_anthropic.py` 加一条——patch `kiro.routes_anthropic.handle_native_web_search_anthropic` 为 AsyncMock 返回一个 JSONResponse，发一个带 `tools=[{"type":"web_search_20250305","name":"web_search"}]` 的 `/v1/messages` 请求，断言该 mock 被调用（即 Path A 正确路由到新函数）。

**Commit** — `feat(websearch): route native Path A to model-driven handler`

---

## Task 8: 全量测试 + 手动验证记录

**Step 1:** `pytest tests/unit/test_mcp_tools.py tests/unit/test_routes_anthropic.py -v` 全绿。

**Step 2:** `pytest -q`（全量回归）确认无破坏。

**Step 3:** 手动验证说明（写入本计划备注，不创建额外文件）：
真实验证需用带原生 web_search 的客户端（如 Claude Code）对网关发起一次需要联网的提问，确认：
(a) 响应里出现 thinking；
(b) 答案是对搜索结果的综合，而非原始标题/URL 列表；
(c) 不需要联网的提问（如纯计算）仍能正常直接回答（透传路径）。
若无法用真实客户端联网验证，明确说明"代码与单测通过，但未做端到端真机验证"。

**Step 4:** 清理任何临时文件。

**Commit** — `test(websearch): full suite green for model-driven Path A`

---

## 注意事项 / 已知限制（务必在最终汇报里说明）

1. **流式响应不含原生来源块**（server_tool_use / web_search_tool_result）——为遵守"不碰解析器"约束的取舍；非流式响应同样以 thinking+text 为主。核心抱怨（搜后思考）已解决。
2. **单请求单次搜索**。
3. **Path A 不计入 account_manager 统计**（沿用现状）。
4. OpenAI 原生 web_search 与 Path B 未改，待后续。

---

## 验证状态（2026-06-14 执行完成）

- **新增单测全绿**：`tests/unit/test_mcp_tools.py` 新增 20 个 + `tests/unit/test_routes_anthropic.py` 新增 1 个路由测试，全部通过。
- **全量回归无新增失败**：`pytest tests/unit` 改动前后均为 51 failed / passed 1616→1637（+21 即新增测试）。两份失败清单 `diff` 完全一致 → 51 个失败是**改动前就存在的破损测试**（test_main_lifespan / test_thinking_parser / test_streaming_* / test_routes_openai / TestAnthropicHTTPClientSelection 等，均与 web_search 无关），本次改动既未引入新失败、也未意外修复旧失败。
- **承重假设已坐实**：`converters_core.py:1457-1462` 明确「toolResults 但无 tools → strip_all_tool_content() 转文本」，故第二轮移除 web_search 工具后，搜索摘要仍以文本形式喂给模型，Kiro 必然接受（`test_anthropic_to_kiro_accepts_second_turn` 已验证 marker 进入 payload）。
- **未做端到端真机验证**：本环境无法用真实带原生 web_search 的客户端（如 Claude Code）对网关发起联网请求，故 (a) 响应含 thinking、(b) 答案为综合而非原始列表、(c) 无需联网时透传直答 —— 这三点**仅由单测覆盖，未经真实客户端 e2e 验证**。上线前建议人工跑一次真实联网提问确认。

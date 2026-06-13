# -*- coding: utf-8 -*-

"""
Tests for MCP Tools Support (WebSearch).

Tests cover:
- ID generation
- MCP API calls
- Search summary generation
- Query extraction from messages
- Native web_search handler (Path A)
- SSE emulation (Anthropic and OpenAI formats)
"""

import json
import pytest
from unittest.mock import AsyncMock, Mock, patch, MagicMock
from datetime import datetime

from kiro.mcp_tools import (
    generate_random_id,
    call_kiro_mcp_api,
    generate_search_summary,
    extract_query_from_messages,
    handle_native_web_search,
    generate_anthropic_web_search_sse,
    generate_openai_web_search_sse
)


# ==================================================================================================
# Tests for ID Generation
# ==================================================================================================

class TestIDGeneration:
    """Tests for random ID generation."""
    
    def test_generate_random_id_length(self):
        """
        What it does: Verifies ID generation with exact length.
        Purpose: Ensure generate_random_id returns correct length.
        """
        print("Setup: Generating IDs of different lengths...")
        
        print("Action: Generate ID of length 22...")
        id_22 = generate_random_id(22)
        print(f"Comparing length: Expected 22, Got {len(id_22)}")
        assert len(id_22) == 22
        
        print("Action: Generate ID of length 8...")
        id_8 = generate_random_id(8)
        print(f"Comparing length: Expected 8, Got {len(id_8)}")
        assert len(id_8) == 8
        
        print("Action: Generate ID of length 100...")
        id_100 = generate_random_id(100)
        print(f"Comparing length: Expected 100, Got {len(id_100)}")
        assert len(id_100) == 100
    
    def test_generate_random_id_alphanumeric(self):
        """
        What it does: Verifies ID contains only alphanumeric characters.
        Purpose: Ensure no special characters in generated IDs.
        """
        print("Setup: Generating large ID to test character set...")
        
        print("Action: Generate ID of length 1000...")
        random_id = generate_random_id(1000)
        
        print(f"Checking if alphanumeric: {random_id[:50]}...")
        assert random_id.isalnum()
    
    def test_generate_random_id_uniqueness(self):
        """
        What it does: Verifies IDs are unique (probabilistically).
        Purpose: Ensure randomness works correctly.
        """
        print("Setup: Generating multiple IDs...")
        
        print("Action: Generate 100 IDs of length 22...")
        ids = [generate_random_id(22) for _ in range(100)]
        
        print(f"Comparing uniqueness: Generated {len(ids)} IDs, unique: {len(set(ids))}")
        assert len(set(ids)) == len(ids)  # All should be unique


# ==================================================================================================
# Tests for MCP API Call
# ==================================================================================================

class TestCallKiroMCPAPI:
    """Tests for MCP API calls."""
    
    @pytest.mark.asyncio
    async def test_mcp_api_success(self, mock_auth_manager):
        """
        What it does: Verifies successful MCP API call and result parsing.
        Purpose: Ensure MCP API integration works correctly.
        """
        print("Setup: Mocking successful MCP API response...")
        query = "Python tutorials"
        
        # Mock MCP response (CRITICAL: result.content[0].text is JSON STRING)
        mock_response_data = {
            "id": "web_search_tooluse_abc123_1234567890_xyz",
            "jsonrpc": "2.0",
            "result": {
                "content": [{
                    "type": "text",
                    "text": json.dumps({
                        "results": [
                            {
                                "title": "Python Tutorial",
                                "url": "https://python.org",
                                "snippet": "Learn Python programming",
                                "publishedDate": 1700000000000
                            }
                        ],
                        "totalResults": 1,
                        "query": "Python tutorials"
                    })
                }],
                "isError": False
            }
        }
        
        # Mock httpx.AsyncClient - CRITICAL: json() must be async
        mock_response = Mock()
        mock_response.status_code = 200
        mock_response.json = Mock(return_value=mock_response_data)
        
        mock_post = AsyncMock(return_value=mock_response)
        mock_client = AsyncMock()
        mock_client.__aenter__.return_value.post = mock_post
        
        print("Action: Calling call_kiro_mcp_api...")
        with patch("kiro.mcp_tools.httpx.AsyncClient", return_value=mock_client):
            tool_use_id, results = await call_kiro_mcp_api(query, mock_auth_manager)
        
        print(f"Comparing tool_use_id: Got '{tool_use_id}'")
        assert tool_use_id is not None
        assert tool_use_id.startswith("srvtoolu_")
        
        print(f"Comparing results: Got {results}")
        assert results is not None
        assert results["totalResults"] == 1
        assert results["results"][0]["title"] == "Python Tutorial"
        assert results["results"][0]["url"] == "https://python.org"
    
    @pytest.mark.asyncio
    async def test_mcp_api_error_response(self, mock_auth_manager):
        """
        What it does: Verifies handling of MCP API error response.
        Purpose: Ensure errors are handled gracefully.
        """
        print("Setup: Mocking MCP API error response...")
        query = "test"
        
        # Mock error response
        mock_response_data = {
            "id": "web_search_tooluse_abc123_1234567890_xyz",
            "jsonrpc": "2.0",
            "error": {"code": -32600, "message": "Invalid request"}
        }
        
        mock_response = Mock()
        mock_response.status_code = 200
        mock_response.json = Mock(return_value=mock_response_data)
        
        mock_post = AsyncMock(return_value=mock_response)
        mock_client = AsyncMock()
        mock_client.__aenter__.return_value.post = mock_post
        
        print("Action: Calling call_kiro_mcp_api...")
        with patch("kiro.mcp_tools.httpx.AsyncClient", return_value=mock_client):
            tool_use_id, results = await call_kiro_mcp_api(query, mock_auth_manager)
        
        print(f"Comparing result: Expected (None, None), Got ({tool_use_id}, {results})")
        assert tool_use_id is None
        assert results is None
    
    @pytest.mark.asyncio
    async def test_mcp_api_http_error(self, mock_auth_manager):
        """
        What it does: Verifies handling of HTTP errors from MCP API.
        Purpose: Ensure non-200 status codes are handled.
        """
        print("Setup: Mocking HTTP 500 error...")
        query = "test"
        
        mock_response = Mock()
        mock_response.status_code = 500
        
        mock_post = AsyncMock(return_value=mock_response)
        mock_client = AsyncMock()
        mock_client.__aenter__.return_value.post = mock_post
        
        print("Action: Calling call_kiro_mcp_api...")
        with patch("kiro.mcp_tools.httpx.AsyncClient", return_value=mock_client):
            tool_use_id, results = await call_kiro_mcp_api(query, mock_auth_manager)
        
        print(f"Comparing result: Expected (None, None), Got ({tool_use_id}, {results})")
        assert tool_use_id is None
        assert results is None
    
    @pytest.mark.asyncio
    async def test_mcp_api_timeout(self, mock_auth_manager):
        """
        What it does: Verifies handling of MCP API timeout.
        Purpose: Ensure timeouts are handled gracefully.
        """
        print("Setup: Mocking timeout exception...")
        query = "test"
        
        import httpx
        
        mock_post = AsyncMock(side_effect=httpx.TimeoutException("Timeout"))
        mock_client = AsyncMock()
        mock_client.__aenter__.return_value.post = mock_post
        
        print("Action: Calling call_kiro_mcp_api...")
        with patch("kiro.mcp_tools.httpx.AsyncClient", return_value=mock_client):
            tool_use_id, results = await call_kiro_mcp_api(query, mock_auth_manager)
        
        print(f"Comparing result: Expected (None, None), Got ({tool_use_id}, {results})")
        assert tool_use_id is None
        assert results is None
    
    @pytest.mark.asyncio
    async def test_mcp_api_json_decode_error(self, mock_auth_manager):
        """
        What it does: Verifies handling of malformed JSON in MCP response.
        Purpose: Ensure JSON parsing errors are handled.
        """
        print("Setup: Mocking malformed JSON response...")
        query = "test"
        
        mock_response = Mock()
        mock_response.status_code = 200
        mock_response.json = Mock(side_effect=json.JSONDecodeError("Invalid JSON", "", 0))
        
        mock_post = AsyncMock(return_value=mock_response)
        mock_client = AsyncMock()
        mock_client.__aenter__.return_value.post = mock_post
        
        print("Action: Calling call_kiro_mcp_api...")
        with patch("kiro.mcp_tools.httpx.AsyncClient", return_value=mock_client):
            tool_use_id, results = await call_kiro_mcp_api(query, mock_auth_manager)
        
        print(f"Comparing result: Expected (None, None), Got ({tool_use_id}, {results})")
        assert tool_use_id is None
        assert results is None


# ==================================================================================================
# Tests for Search Summary Generation
# ==================================================================================================

class TestGenerateSearchSummary:
    """Tests for search summary formatting."""
    
    def test_generate_summary_with_results(self):
        """
        What it does: Verifies summary formatting with results.
        Purpose: Ensure XML tags and proper formatting.
        """
        print("Setup: Creating mock search results...")
        query = "Python"
        results = {
            "results": [
                {
                    "title": "Python.org",
                    "url": "https://python.org",
                    "snippet": "Official Python website with tutorials",
                    "publishedDate": 1700000000000
                },
                {
                    "title": "Python Tutorial",
                    "url": "https://docs.python.org",
                    "snippet": "Complete Python documentation",
                    "publishedDate": None  # No date
                }
            ],
            "totalResults": 2
        }
        
        print("Action: Generating summary...")
        summary = generate_search_summary(query, results)
        
        print(f"Checking XML tags...")
        assert "<web_search>" in summary
        assert "</web_search>" in summary
        
        print(f"Checking query in summary...")
        assert "Python" in summary
        
        print(f"Checking first result...")
        assert "Python.org" in summary
        assert "https://python.org" in summary
        assert "Official Python website with tutorials" in summary
        
        print(f"Checking second result...")
        assert "Python Tutorial" in summary
        assert "https://docs.python.org" in summary
        assert "Complete Python documentation" in summary
    
    def test_generate_summary_no_results(self):
        """
        What it does: Verifies summary with empty results list.
        Purpose: Ensure empty results are handled gracefully.
        """
        print("Setup: Creating empty results...")
        query = "nonexistent"
        results = {"results": [], "totalResults": 0}
        
        print("Action: Generating summary...")
        summary = generate_search_summary(query, results)
        
        print(f"Checking XML tags...")
        assert "<web_search>" in summary
        assert "</web_search>" in summary
        
        print(f"Checking query in summary...")
        assert "nonexistent" in summary
        
        print(f"Summary content: {repr(summary)}")
        # Empty results list produces empty content between tags (no "No results found")
        assert "Search results for" in summary
    
    def test_generate_summary_malformed_results(self):
        """
        What it does: Verifies handling of malformed results.
        Purpose: Ensure graceful handling of invalid data.
        """
        print("Setup: Creating malformed results...")
        query = "test"
        results = {"invalid": "structure"}
        
        print("Action: Generating summary...")
        summary = generate_search_summary(query, results)
        
        print(f"Checking for 'No results found'...")
        assert "No results found" in summary
    
    def test_generate_summary_date_formatting(self):
        """
        What it does: Verifies date formatting from milliseconds timestamp.
        Purpose: Ensure publishedDate is converted correctly.
        """
        print("Setup: Creating result with timestamp...")
        query = "test"
        # 1700000000000 ms = 2023-11-14 22:13:20 UTC
        results = {
            "results": [{
                "title": "Test",
                "url": "https://test.com",
                "snippet": "Test snippet",
                "publishedDate": 1700000000000
            }],
            "totalResults": 1
        }
        
        print("Action: Generating summary...")
        summary = generate_search_summary(query, results)
        
        print(f"Checking date format...")
        # Should contain formatted date like "14 Nov 2023"
        assert "Nov 2023" in summary or "Ноя 2023" in summary  # Depends on locale
    
    def test_generate_summary_full_snippet_no_truncation(self):
        """
        What it does: Verifies snippets are NOT truncated.
        Purpose: Ensure model gets full information.
        """
        print("Setup: Creating result with long snippet...")
        query = "test"
        long_snippet = "A" * 1000  # 1000 characters
        results = {
            "results": [{
                "title": "Test",
                "url": "https://test.com",
                "snippet": long_snippet,
                "publishedDate": None
            }],
            "totalResults": 1
        }
        
        print("Action: Generating summary...")
        summary = generate_search_summary(query, results)
        
        print(f"Checking snippet is NOT truncated...")
        assert long_snippet in summary
        assert len(long_snippet) == 1000  # Full length preserved


# ==================================================================================================
# Tests for Query Extraction
# ==================================================================================================

class TestExtractQueryFromMessages:
    """Tests for query extraction from messages."""
    
    def test_extract_query_anthropic_string_content(self):
        """
        What it does: Extracts query from Anthropic string content.
        Purpose: Ensure simple string messages work.
        """
        print("Setup: Creating Anthropic message with string content...")
        from kiro.models_anthropic import AnthropicMessage
        messages = [AnthropicMessage(role="user", content="Search for Python tutorials")]
        
        print("Action: Extracting query...")
        query = extract_query_from_messages(messages, "anthropic")
        
        print(f"Comparing query: Expected 'Search for Python tutorials', Got '{query}'")
        assert query == "Search for Python tutorials"
    
    def test_extract_query_anthropic_list_content(self):
        """
        What it does: Extracts query from Anthropic list content.
        Purpose: Ensure content blocks work.
        """
        print("Setup: Creating Anthropic message with list content...")
        from kiro.models_anthropic import AnthropicMessage, TextContentBlock
        messages = [AnthropicMessage(
            role="user",
            content=[TextContentBlock(type="text", text="Python tutorials")]
        )]
        
        print("Action: Extracting query...")
        query = extract_query_from_messages(messages, "anthropic")
        
        print(f"Comparing query: Expected 'Python tutorials', Got '{query}'")
        assert query == "Python tutorials"
    
    def test_extract_query_with_prefix(self):
        """
        What it does: Removes 'Perform a web search for the query:' prefix.
        Purpose: Ensure prefix is stripped correctly.
        """
        print("Setup: Creating message with prefix...")
        from kiro.models_anthropic import AnthropicMessage
        messages = [AnthropicMessage(
            role="user",
            content="Perform a web search for the query: Python"
        )]
        
        print("Action: Extracting query...")
        query = extract_query_from_messages(messages, "anthropic")
        
        print(f"Comparing query: Expected 'Python', Got '{query}'")
        assert query == "Python"
    
    def test_extract_query_empty_messages(self):
        """
        What it does: Handles empty messages list.
        Purpose: Ensure None is returned for empty input.
        """
        print("Setup: Creating empty messages list...")
        messages = []
        
        print("Action: Extracting query...")
        query = extract_query_from_messages(messages, "anthropic")
        
        print(f"Comparing query: Expected None, Got {query}")
        assert query is None
    
    def test_extract_query_no_text_content(self):
        """
        What it does: Handles messages without text content.
        Purpose: Ensure None is returned for non-text messages.
        """
        print("Setup: Creating message with image content...")
        from kiro.models_anthropic import AnthropicMessage, ImageContentBlock, Base64ImageSource
        messages = [AnthropicMessage(
            role="user",
            content=[ImageContentBlock(
                type="image",
                source=Base64ImageSource(
                    type="base64",
                    media_type="image/png",
                    data="iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="
                )
            )]
        )]
        
        print("Action: Extracting query...")
        query = extract_query_from_messages(messages, "anthropic")
        
        print(f"Comparing query: Expected None or empty, Got '{query}'")
        assert query is None or query == ""
    
    def test_extract_query_multiple_text_blocks(self):
        """
        What it does: Concatenates multiple text blocks.
        Purpose: Ensure all text is extracted.
        """
        print("Setup: Creating message with multiple text blocks...")
        from kiro.models_anthropic import AnthropicMessage, TextContentBlock
        messages = [AnthropicMessage(
            role="user",
            content=[
                TextContentBlock(type="text", text="Search for "),
                TextContentBlock(type="text", text="Python tutorials")
            ]
        )]
        
        print("Action: Extracting query...")
        query = extract_query_from_messages(messages, "anthropic")
        
        print(f"Comparing query: Expected 'Search for Python tutorials', Got '{query}'")
        assert query == "Search for Python tutorials"


# ==================================================================================================
# Tests for SSE Emulation
# ==================================================================================================

class TestAnthropicSSEEmulation:
    """Tests for Anthropic SSE stream generation."""
    
    @pytest.mark.asyncio
    async def test_generate_anthropic_sse_structure(self):
        """
        What it does: Verifies Anthropic SSE event structure.
        Purpose: Ensure all 11 events are generated correctly.
        """
        print("Setup: Preparing test data...")
        model = "claude-sonnet-4"
        query = "Python"
        tool_use_id = "srvtoolu_test123"
        results = {
            "results": [{"title": "Test", "url": "https://test.com", "snippet": "Test"}],
            "totalResults": 1
        }
        input_tokens = 100
        
        print("Action: Generating SSE stream...")
        events = []
        async for event in generate_anthropic_web_search_sse(model, query, tool_use_id, results, input_tokens):
            events.append(event)
        
        print(f"Comparing event count: Got {len(events)} events")
        assert len(events) >= 11  # At least 11 events (may have more text_delta chunks)
        
        print("Checking event types...")
        event_types = []
        for event in events:
            if "event:" in event:
                event_type = event.split("event:")[1].split("\n")[0].strip()
                event_types.append(event_type)
        
        print(f"Event types: {event_types}")
        assert "message_start" in event_types
        assert "content_block_start" in event_types
        assert "content_block_delta" in event_types
        assert "content_block_stop" in event_types
        assert "message_delta" in event_types
        assert "message_stop" in event_types


class TestOpenAISSEEmulation:
    """Tests for OpenAI SSE stream generation."""
    
    @pytest.mark.asyncio
    async def test_generate_openai_sse_structure(self):
        """
        What it does: Verifies OpenAI SSE event structure.
        Purpose: Ensure OpenAI format is correct.
        """
        print("Setup: Preparing test data...")
        model = "claude-sonnet-4"
        query = "Python"
        tool_use_id = "srvtoolu_test123"
        results = {
            "results": [{"title": "Test", "url": "https://test.com", "snippet": "Test"}],
            "totalResults": 1
        }
        input_tokens = 100
        
        print("Action: Generating SSE stream...")
        chunks = []
        async for chunk in generate_openai_web_search_sse(model, query, tool_use_id, results, input_tokens):
            chunks.append(chunk)
        
        print(f"Comparing chunk count: Got {len(chunks)} chunks")
        assert len(chunks) >= 3  # At least: role, content chunks, finish + [DONE]
        
        print("Checking for [DONE] marker...")
        assert any("[DONE]" in chunk for chunk in chunks)
        
        print("Checking for role delta (flexible matching)...")
        assert any('"role"' in chunk and '"assistant"' in chunk for chunk in chunks)
        
        print("Checking for finish_reason (flexible matching)...")
        assert any('"finish_reason"' in chunk and '"stop"' in chunk for chunk in chunks)
        
        print("Checking for data: prefix...")
        assert any(chunk.startswith("data:") for chunk in chunks)
        
        print("Checking for usage information...")
        assert any('"usage"' in chunk for chunk in chunks)


# ==================================================================================================
# Path A v2: Model-Driven Native WebSearch Helpers
# ==================================================================================================

def _block_field(block, field):
    """Read a field from a content block that may be a dict OR a Pydantic model."""
    if isinstance(block, dict):
        return block.get(field)
    return getattr(block, field, None)


@pytest.fixture
def ws_account(mock_auth_manager):
    """Minimal account stub for Path A v2 tests.

    The shared `mock_account` fixture in conftest is currently broken (its
    Account(...) call uses fields the dataclass no longer accepts), and our
    helpers only need auth_manager / model_cache / config, so we build a small
    self-contained stub instead.
    """
    acct = MagicMock()
    acct.auth_manager = mock_auth_manager
    acct.model_cache = MagicMock()
    acct.config = {}
    return acct


class TestConvertNativeWebSearchTool:
    """Tests for convert_native_web_search_to_function_tool."""

    def test_converts_native_tool_to_function_tool(self):
        """
        What it does: Native server-side web_search tool becomes a plain function tool.
        Purpose: Kiro understands function tools, not Anthropic server-side tools.
        """
        print("Setup: native web_search tool...")
        from kiro.mcp_tools import convert_native_web_search_to_function_tool
        from kiro.models_anthropic import AnthropicTool

        tools = [AnthropicTool(type="web_search_20250305", name="web_search", max_uses=5)]

        print("Action: converting...")
        new_tools, had_native = convert_native_web_search_to_function_tool(tools)

        print(f"had_native={had_native}, count={len(new_tools)}")
        assert had_native is True
        assert len(new_tools) == 1
        t = new_tools[0]
        assert t.type is None
        assert t.name == "web_search"
        assert t.input_schema is not None
        assert "query" in t.input_schema["properties"]

    def test_keeps_other_tools_untouched(self):
        """
        What it does: Non-web_search tools are passed through unchanged.
        Purpose: We must not break other client tools (read_file etc.).
        """
        print("Setup: read_file + native web_search...")
        from kiro.mcp_tools import convert_native_web_search_to_function_tool
        from kiro.models_anthropic import AnthropicTool

        other = AnthropicTool(name="read_file", input_schema={"type": "object", "properties": {}})
        ws = AnthropicTool(type="web_search_20250305", name="web_search")

        new_tools, had_native = convert_native_web_search_to_function_tool([other, ws])

        assert had_native is True
        names = [t.name for t in new_tools]
        assert "read_file" in names and "web_search" in names
        rf = next(t for t in new_tools if t.name == "read_file")
        assert rf.input_schema == {"type": "object", "properties": {}}

    def test_no_native_returns_false(self):
        """
        What it does: Returns had_native=False when there's no native web_search.
        Purpose: Caller can tell whether anything was converted.
        """
        print("Setup: only read_file...")
        from kiro.mcp_tools import convert_native_web_search_to_function_tool
        from kiro.models_anthropic import AnthropicTool

        other = AnthropicTool(name="read_file", input_schema={"type": "object", "properties": {}})
        new_tools, had_native = convert_native_web_search_to_function_tool([other])

        assert had_native is False
        assert len(new_tools) == 1

    def test_none_tools(self):
        """
        What it does: None tools -> (None, False).
        Purpose: Guard against requests with no tools.
        """
        from kiro.mcp_tools import convert_native_web_search_to_function_tool
        new_tools, had_native = convert_native_web_search_to_function_tool(None)
        assert new_tools is None
        assert had_native is False


class TestExtractWebSearchTooluse:
    """Tests for extract_web_search_tooluse."""

    def test_finds_web_search_call(self):
        """
        What it does: Finds the web_search tool_use and returns (id, query).
        Purpose: Detect that the model decided to search.
        """
        print("Setup: message with thinking + web_search tool_use...")
        from kiro.mcp_tools import extract_web_search_tooluse
        msg = {"content": [
            {"type": "thinking", "thinking": "need to search"},
            {"type": "tool_use", "id": "srvtoolu_x", "name": "web_search", "input": {"query": "weather tokyo"}},
        ]}
        assert extract_web_search_tooluse(msg) == ("srvtoolu_x", "weather tokyo")

    def test_returns_none_when_no_web_search(self):
        """
        What it does: Returns None when there's only text.
        Purpose: Passthrough when the model answered directly.
        """
        from kiro.mcp_tools import extract_web_search_tooluse
        msg = {"content": [{"type": "text", "text": "hi"}]}
        assert extract_web_search_tooluse(msg) is None

    def test_ignores_other_tools(self):
        """
        What it does: Other tool_use blocks are ignored.
        Purpose: We only auto-execute web_search, not client tools.
        """
        from kiro.mcp_tools import extract_web_search_tooluse
        msg = {"content": [{"type": "tool_use", "id": "t1", "name": "read_file", "input": {"path": "a"}}]}
        assert extract_web_search_tooluse(msg) is None

    def test_empty_query_returns_none(self):
        """
        What it does: web_search without a usable query -> None.
        Purpose: Don't fire an empty search.
        """
        from kiro.mcp_tools import extract_web_search_tooluse
        msg = {"content": [{"type": "tool_use", "id": "t", "name": "web_search", "input": {}}]}
        assert extract_web_search_tooluse(msg) is None


class TestBuildSecondTurnRequest:
    """Tests for build_second_turn_request."""

    def _base_request(self):
        from kiro.models_anthropic import AnthropicMessagesRequest, AnthropicMessage, AnthropicTool
        return AnthropicMessagesRequest(
            model="claude-sonnet-4.5",
            max_tokens=1024,
            messages=[AnthropicMessage(role="user", content="今天东京天气?")],
            tools=[AnthropicTool(
                name="web_search", description="x",
                input_schema={"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]},
            )],
            stream=True,
        )

    def test_appends_tooluse_and_toolresult(self):
        """
        What it does: Appends assistant(tool_use) + user(tool_result).
        Purpose: Feed search results back to the model for synthesis.
        """
        print("Setup: base request...")
        from kiro.mcp_tools import build_second_turn_request
        rd = self._base_request()

        out = build_second_turn_request(rd, "srvtoolu_x", "tokyo weather", "<web_search>...results...</web_search>")

        assert len(out.messages) == 3
        assert out.messages[1].role == "assistant"
        assert out.messages[2].role == "user"
        a_blocks = out.messages[1].content
        assert any(_block_field(b, "type") == "tool_use" and _block_field(b, "name") == "web_search" for b in a_blocks)
        u_blocks = out.messages[2].content
        assert any(_block_field(b, "type") == "tool_result" and _block_field(b, "tool_use_id") == "srvtoolu_x" for b in u_blocks)

    def test_drops_web_search_tool(self):
        """
        What it does: web_search tool is removed from the second-turn tools.
        Purpose: Prevent the model from searching again within this request.
        """
        from kiro.mcp_tools import build_second_turn_request
        rd = self._base_request()
        out = build_second_turn_request(rd, "id", "q", "summary")
        names = [t.name for t in (out.tools or [])]
        assert "web_search" not in names

    def test_original_request_not_mutated(self):
        """
        What it does: The original request_data is untouched.
        Purpose: Avoid side effects on the caller's object.
        """
        from kiro.mcp_tools import build_second_turn_request
        rd = self._base_request()
        _ = build_second_turn_request(rd, "id", "q", "summary")
        assert len(rd.messages) == 1
        assert any(t.name == "web_search" for t in rd.tools)

    def test_anthropic_to_kiro_accepts_second_turn(self):
        """
        What it does: The second-turn request converts cleanly to a Kiro payload,
                      and the search summary survives into the payload as text.
        Purpose: This is the load-bearing assumption of the whole feature - Kiro
                 must accept tool_result content. When web_search is the only tool
                 and gets removed, strip_all_tool_content() converts the result to text.
        """
        print("Setup: build second-turn request and convert...")
        from kiro.mcp_tools import build_second_turn_request
        from kiro.converters_anthropic import anthropic_to_kiro

        rd = self._base_request()
        out = build_second_turn_request(rd, "id1", "q", "SEARCH_SUMMARY_TEXT_MARKER")

        payload = anthropic_to_kiro(out, "conv-id", "")

        assert "conversationState" in payload
        blob = json.dumps(payload, ensure_ascii=False)
        print(f"Marker present in payload: {'SEARCH_SUMMARY_TEXT_MARKER' in blob}")
        assert "SEARCH_SUMMARY_TEXT_MARKER" in blob


class TestEmitMessageDictAsSse:
    """Tests for emit_message_dict_as_sse (passthrough streaming)."""

    @pytest.mark.asyncio
    async def test_emits_text_message(self):
        """
        What it does: A text-only message dict becomes a valid SSE stream.
        Purpose: Stream the direct answer when the model didn't search.
        """
        from kiro.mcp_tools import emit_message_dict_as_sse
        msg = {"id": "msg_1", "model": "m", "content": [{"type": "text", "text": "hello world"}],
               "usage": {"input_tokens": 3, "output_tokens": 2}}
        events = [e async for e in emit_message_dict_as_sse(msg, "m")]
        blob = "".join(events)
        assert "message_start" in blob
        assert "text_delta" in blob and "hello" in blob
        assert "message_stop" in blob

    @pytest.mark.asyncio
    async def test_emits_thinking_and_tooluse(self):
        """
        What it does: thinking + tool_use blocks are emitted with correct delta types.
        Purpose: Preserve reasoning and non-web_search tool calls during passthrough.
        """
        from kiro.mcp_tools import emit_message_dict_as_sse
        msg = {"id": "m", "model": "m", "content": [
            {"type": "thinking", "thinking": "hmm", "signature": "sig"},
            {"type": "tool_use", "id": "t", "name": "read_file", "input": {"path": "a"}},
        ], "usage": {"input_tokens": 1, "output_tokens": 1}}
        blob = "".join([e async for e in emit_message_dict_as_sse(msg, "m")])
        assert "thinking_delta" in blob
        assert "input_json_delta" in blob and "read_file" in blob


class TestKiroCallWrappers:
    """Tests for _kiro_collect / _kiro_stream plumbing."""

    @pytest.mark.asyncio
    async def test_kiro_collect_returns_dict_and_closes(self, ws_account):
        """
        What it does: _kiro_collect returns collect_anthropic_response's dict and closes the client.
        Purpose: Verify the non-streaming round-trip plumbing.
        """
        from kiro import mcp_tools
        from kiro.models_anthropic import AnthropicMessagesRequest, AnthropicMessage

        rd = AnthropicMessagesRequest(
            model="claude-sonnet-4.5", max_tokens=1024,
            messages=[AnthropicMessage(role="user", content="hi")], stream=False,
        )
        request = MagicMock()
        request.app.state.http_client = MagicMock()

        mock_resp = AsyncMock()
        mock_resp.status_code = 200
        mock_client = MagicMock()
        mock_client.request_with_retry = AsyncMock(return_value=mock_resp)
        mock_client.close = AsyncMock()

        fixed = {"id": "msg_x", "content": [{"type": "text", "text": "hi"}], "usage": {}}

        with patch("kiro.http_client.KiroHttpClient", return_value=mock_client), \
             patch("kiro.converters_anthropic.anthropic_to_kiro", return_value={"dummy": True}), \
             patch("kiro.streaming_anthropic.collect_anthropic_response", new=AsyncMock(return_value=fixed)):
            result = await mcp_tools._kiro_collect(request, ws_account, rd)

        assert result == fixed
        mock_client.close.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_kiro_stream_yields_and_closes(self, ws_account):
        """
        What it does: _kiro_stream yields chunks from stream_kiro_to_anthropic and closes the client.
        Purpose: Verify the streaming round-trip plumbing.
        """
        from kiro import mcp_tools
        from kiro.models_anthropic import AnthropicMessagesRequest, AnthropicMessage

        rd = AnthropicMessagesRequest(
            model="claude-sonnet-4.5", max_tokens=1024,
            messages=[AnthropicMessage(role="user", content="hi")], stream=True,
        )
        request = MagicMock()
        request.app.state.http_client = MagicMock()

        mock_resp = AsyncMock()
        mock_resp.status_code = 200
        mock_client = MagicMock()
        mock_client.request_with_retry = AsyncMock(return_value=mock_resp)
        mock_client.close = AsyncMock()

        async def fake_stream(*args, **kwargs):
            yield "event: a\ndata: 1\n\n"
            yield "event: b\ndata: 2\n\n"

        with patch("kiro.http_client.KiroHttpClient", return_value=mock_client), \
             patch("kiro.converters_anthropic.anthropic_to_kiro", return_value={"dummy": True}), \
             patch("kiro.streaming_anthropic.stream_kiro_to_anthropic", new=fake_stream):
            chunks = [c async for c in mcp_tools._kiro_stream(request, ws_account, rd)]

        assert chunks == ["event: a\ndata: 1\n\n", "event: b\ndata: 2\n\n"]
        mock_client.close.assert_awaited_once()


class TestHandleNativeWebSearchAnthropic:
    """Tests for the model-driven orchestrator (Path A v2)."""

    def _request(self, stream):
        from kiro.models_anthropic import AnthropicMessagesRequest, AnthropicMessage, AnthropicTool
        return AnthropicMessagesRequest(
            model="claude-sonnet-4.5", max_tokens=1024,
            messages=[AnthropicMessage(role="user", content="今天东京天气?")],
            tools=[AnthropicTool(type="web_search_20250305", name="web_search")],
            stream=stream,
        )

    @pytest.mark.asyncio
    async def test_passthrough_no_search_nonstream(self, ws_account):
        """
        What it does: Model answered without searching -> first response returned as JSON, MCP not called.
        Purpose: Don't force a search when the model didn't ask for one.
        """
        from kiro import mcp_tools
        from fastapi.responses import JSONResponse

        rd = self._request(stream=False)
        request = MagicMock()
        first_dict = {"id": "msg_1", "content": [{"type": "text", "text": "4"}],
                      "usage": {}, "stop_reason": "end_turn"}
        mock_mcp = AsyncMock()

        with patch("kiro.mcp_tools._kiro_collect", new=AsyncMock(return_value=first_dict)), \
             patch("kiro.mcp_tools.call_kiro_mcp_api", new=mock_mcp):
            resp = await mcp_tools.handle_native_web_search_anthropic(request, rd, ws_account)

        assert isinstance(resp, JSONResponse)
        assert json.loads(resp.body) == first_dict
        mock_mcp.assert_not_called()

    @pytest.mark.asyncio
    async def test_search_flow_nonstream(self, ws_account):
        """
        What it does: Model searched -> MCP executed -> second collect's synthesized
                      answer (thinking + text) returned; second request drops web_search.
        Purpose: Core behaviour - search results feed back, model reasons and answers.
        """
        from kiro import mcp_tools
        from fastapi.responses import JSONResponse

        rd = self._request(stream=False)
        request = MagicMock()

        first_dict = {"id": "m1", "content": [
            {"type": "thinking", "thinking": "need to search"},
            {"type": "tool_use", "id": "srvtoolu_a", "name": "web_search", "input": {"query": "tokyo weather today"}},
        ], "usage": {}}
        second_dict = {"id": "m2", "content": [
            {"type": "thinking", "thinking": "based on results"},
            {"type": "text", "text": "東京は晴れです"},
        ], "usage": {}, "stop_reason": "end_turn"}
        results = {"results": [{"title": "Weather", "url": "http://x", "snippet": "sunny"}], "totalResults": 1}

        collect_calls = []

        async def fake_collect(request_arg, account_arg, rd_arg):
            collect_calls.append(rd_arg)
            return first_dict if len(collect_calls) == 1 else second_dict

        mock_mcp = AsyncMock(return_value=("srvtoolu_mcp", results))

        with patch("kiro.mcp_tools._kiro_collect", new=fake_collect), \
             patch("kiro.mcp_tools.call_kiro_mcp_api", new=mock_mcp):
            resp = await mcp_tools.handle_native_web_search_anthropic(request, rd, ws_account)

        assert isinstance(resp, JSONResponse)
        assert json.loads(resp.body) == second_dict
        mock_mcp.assert_awaited_once()
        assert mock_mcp.call_args[0][0] == "tokyo weather today"
        second_request = collect_calls[1]
        names = [t.name for t in (second_request.tools or [])]
        assert "web_search" not in names

    @pytest.mark.asyncio
    async def test_search_flow_stream(self, ws_account):
        """
        What it does: Streaming search flow returns a StreamingResponse fed by _kiro_stream.
        Purpose: Real-time thinking + answer streaming after search.
        """
        from kiro import mcp_tools
        from fastapi.responses import StreamingResponse

        rd = self._request(stream=True)
        request = MagicMock()
        first_dict = {"id": "m1", "content": [
            {"type": "tool_use", "id": "srvtoolu_a", "name": "web_search", "input": {"query": "tokyo weather"}},
        ], "usage": {}}
        results = {"results": [{"title": "W", "url": "http://x", "snippet": "sunny"}], "totalResults": 1}

        async def fake_stream(request_arg, account_arg, rd_arg):
            yield 'event: content_block_delta\ndata: {"text":"sunny"}\n\n'

        with patch("kiro.mcp_tools._kiro_collect", new=AsyncMock(return_value=first_dict)), \
             patch("kiro.mcp_tools.call_kiro_mcp_api", new=AsyncMock(return_value=("id", results))), \
             patch("kiro.mcp_tools._kiro_stream", new=fake_stream):
            resp = await mcp_tools.handle_native_web_search_anthropic(request, rd, ws_account)
            assert isinstance(resp, StreamingResponse)
            # Consume the stream INSIDE the patch context: the StreamingResponse
            # generator is lazy and only calls _kiro_stream when iterated.
            chunks = []
            async for chunk in resp.body_iterator:
                chunks.append(chunk if isinstance(chunk, str) else chunk.decode())
        assert "sunny" in "".join(chunks)

    @pytest.mark.asyncio
    async def test_mcp_failure_returns_502(self, ws_account):
        """
        What it does: MCP failure surfaces as a 502 error response.
        Purpose: Fail clearly instead of returning a broken answer.
        """
        from kiro import mcp_tools

        rd = self._request(stream=False)
        request = MagicMock()
        first_dict = {"id": "m1", "content": [
            {"type": "tool_use", "id": "t", "name": "web_search", "input": {"query": "latest news"}},
        ], "usage": {}}

        with patch("kiro.mcp_tools._kiro_collect", new=AsyncMock(return_value=first_dict)), \
             patch("kiro.mcp_tools.call_kiro_mcp_api", new=AsyncMock(return_value=(None, None))):
            resp = await mcp_tools.handle_native_web_search_anthropic(request, rd, ws_account)

        assert resp.status_code == 502

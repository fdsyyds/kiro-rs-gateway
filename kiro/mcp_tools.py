# -*- coding: utf-8 -*-

# Kiro Gateway
# https://github.com/jwadow/kiro-gateway
# Copyright (C) 2025 Jwadow
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE. See the
# GNU Affero General Public License for more details.
#
# You should have received a copy of the GNU Affero General Public License
# along with this program. If not, see <https://www.gnu.org/licenses/>.

"""
MCP Tools Support (WebSearch via Kiro MCP API).

Handles server-side tools that execute on Kiro infrastructure via MCP API.
This module provides:
- MCP API calls for web_search
- SSE response emulation in Anthropic/OpenAI formats
- Path A: Native Anthropic server-side tools (early return)
- Path B: MCP tool emulation (streaming interception)
"""

import json
import time
import uuid
import random
import string
from datetime import datetime
from typing import Dict, Any, Optional, Tuple

import httpx
from fastapi.responses import JSONResponse, StreamingResponse
from loguru import logger

from kiro.tokenizer import count_message_tokens, count_tokens

# Import debug_logger
try:
    from kiro.debug_logger import debug_logger
except ImportError:
    debug_logger = None


# ==================================================================================================
# ID Generation
# ==================================================================================================

def generate_random_id(length: int) -> str:
    """
    Generate random alphanumeric string.
    
    Args:
        length: Length of string to generate
    
    Returns:
        Random string of specified length
    
    Example:
        >>> generate_random_id(22)
        'aBcD1234567890XyZ12345'
    """
    return ''.join(random.choices(string.ascii_letters + string.digits, k=length))


# ==================================================================================================
# MCP API Functions
# ==================================================================================================

async def call_kiro_mcp_api(
    query: str,
    auth_manager
) -> Tuple[Optional[str], Optional[Dict]]:
    """
    Call Kiro MCP API for web_search.
    
    URL: {auth_manager.q_host}/mcp
    Headers: Authorization, x-amzn-codewhisperer-optout, Content-Type
    Timeout: 60 seconds
    
    Args:
        query: Search query
        auth_manager: KiroAuthManager instance
    
    Returns:
        Tuple of (tool_use_id, results_dict) or (None, None) on error
    
    MCP Request Format:
        {
            "id": "web_search_tooluse_{22random}_{timestamp}_{8random}",
            "jsonrpc": "2.0",
            "method": "tools/call",
            "params": {
                "name": "web_search",
                "arguments": {"query": "..."}
            }
        }
    
    MCP Response Format:
        {
            "id": "web_search_tooluse_...",
            "jsonrpc": "2.0",
            "result": {
                "content": [{
                    "type": "text",
                    "text": "{\"results\":[...],\"totalResults\":10,\"query\":\"...\"}"
                }],
                "isError": false
            }
        }
    
    CRITICAL: result.content[0].text is a JSON STRING, not a dict!
    """
    # Generate IDs
    random_22 = generate_random_id(22)
    timestamp = int(time.time() * 1000)
    random_8 = generate_random_id(8)
    request_id = f"web_search_tooluse_{random_22}_{timestamp}_{random_8}"
    tool_use_id = f"srvtoolu_{uuid.uuid4().hex[:32]}"
    
    # Build MCP request
    mcp_request = {
        "id": request_id,
        "jsonrpc": "2.0",
        "method": "tools/call",
        "params": {
            "name": "web_search",
            "arguments": {"query": query}
        }
    }
    
    # Log MCP request
    try:
        mcp_request_json = json.dumps(mcp_request, ensure_ascii=False, indent=2).encode('utf-8')
        if debug_logger:
            debug_logger.log_raw_chunk(b"[MCP REQUEST]\n" + mcp_request_json)
    except Exception as e:
        logger.warning(f"Failed to log MCP request: {e}")
    
    try:
        token = await auth_manager.get_access_token()
        
        # EXACT headers from architecture
        headers = {
            "Authorization": f"Bearer {token}",
            "x-amzn-codewhisperer-optout": "false",
            "Content-Type": "application/json"
        }
        
        mcp_url = f"{auth_manager.q_host}/mcp"
        logger.debug(f"Calling MCP API: {mcp_url}")

        # Route the web-search call through the account proxy too, so it stays
        # consistent with token refresh (auth.py) and forwarding (http_client.py).
        # Honor HTTP(S)_PROXY env vars only when no explicit proxy is set.
        proxy_url = auth_manager.proxy_url
        async with httpx.AsyncClient(
            timeout=60.0,
            proxy=proxy_url,
            trust_env=(proxy_url is None),
        ) as client:
            response = await client.post(mcp_url, json=mcp_request, headers=headers)
            
            if response.status_code != 200:
                logger.error(f"MCP API error: {response.status_code}")
                return None, None
            
            mcp_response = response.json()
            
            # Log MCP response
            try:
                mcp_response_json = json.dumps(mcp_response, ensure_ascii=False, indent=2).encode('utf-8')
                if debug_logger:
                    debug_logger.log_raw_chunk(b"[MCP RESPONSE]\n" + mcp_response_json)
            except Exception as e:
                logger.warning(f"Failed to log MCP response: {e}")
            
            # DEBUG: Log full MCP response to see what we actually got
            # logger.debug(f"MCP API full response: {json.dumps(mcp_response, ensure_ascii=False)}")
            
            if "error" in mcp_response and mcp_response["error"] is not None:
                logger.error(f"MCP API returned error: {mcp_response['error']}")
                return None, None
            
            # Parse results: result.content[0].text is JSON STRING (CRITICAL!)
            result_text = mcp_response.get("result", {}).get("content", [{}])[0].get("text", "{}")
            results = json.loads(result_text)  # Parse JSON string to dict
            
            logger.debug(f"MCP API returned {results.get('totalResults', 0)} results")
            return tool_use_id, results
            
    except httpx.TimeoutException as e:
        logger.error(f"MCP API timeout: {e}")
        return None, None
    except httpx.RequestError as e:
        logger.error(f"MCP API request error: {e}")
        return None, None
    except json.JSONDecodeError as e:
        logger.error(f"MCP API response JSON parse error: {e}")
        return None, None
    except Exception as e:
        logger.error(f"MCP API unexpected exception: {e}", exc_info=True)
        return None, None


def generate_search_summary(query: str, results: Dict) -> str:
    """
    Generate human-readable summary from search results wrapped in XML tags.
    
    Wraps results in <web_search>...</web_search> tags to visually distinguish
    tool output from model's own text. Returns FULL snippets without truncation
    so the model has complete information.
    
    Format per result:
    - Title
    - Published date (converted from milliseconds timestamp)
    - URL
    - Full snippet (no truncation)
    
    Args:
        query: Original search query
        results: Parsed MCP response (dict with "results" key)
    
    Returns:
        Formatted summary text wrapped in XML tags with full snippets
    
    Example:
        '<web_search>\nSearch results for "Python tutorials":\n\n
        1. Title: **Learn Python - Official Tutorial**\n
           Published: 13 Mar 2025 14:23:45\n
           URL: https://python.org/tutorial\n
           [Full snippet text without truncation]\n\n
        </web_search>'
    """
    # Start with opening tag
    summary = f'\n<web_search>\nSearch results for "{query}":\n\n'
    
    if results and "results" in results:
        for i, result in enumerate(results["results"], 1):
            title = result.get("title", "Untitled")
            url = result.get("url", "")
            snippet = result.get("snippet", "")
            published_date_ms = result.get("publishedDate")
            
            # Format: Title
            summary += f"{i}. Title: **{title}**\n"
            
            # Format: Published date (convert from milliseconds timestamp)
            if published_date_ms:
                try:
                    # Convert milliseconds to seconds for datetime
                    dt = datetime.fromtimestamp(published_date_ms / 1000)
                    # Format as "13 Mar 2025 14:23:45"
                    date_str = dt.strftime("%d %b %Y %H:%M:%S")
                    summary += f"   Published: {date_str}\n"
                except (ValueError, OSError):
                    # Invalid timestamp - skip date
                    pass
            
            # Format: URL
            if url:
                summary += f"   URL: {url}\n"
            
            # Format: Snippet (NO truncation - model needs full information)
            if snippet:
                summary += f"   {snippet}\n"
            
            summary += "\n"
    else:
        summary += "No results found.\n"
    
    # Close with closing tag
    summary += "</web_search>\n"
    
    return summary


# ==================================================================================================
# SSE Emulation (Anthropic Format)
# ==================================================================================================

async def generate_anthropic_web_search_sse(
    model: str,
    query: str,
    tool_use_id: str,
    results: Dict,
    input_tokens: int
):
    """
    Generate Anthropic SSE stream for web_search response.
    
    Emulates 11 events (EXACT structure from architecture):
    1. message_start - with usage (input_tokens)
    2. content_block_start - server_tool_use
    3. content_block_delta - input_json_delta (query)
    4. content_block_stop - server_tool_use
    5. content_block_start - web_search_tool_result
    6. content_block_stop - web_search_tool_result
    7. content_block_start - text
    8-N. content_block_delta - text_delta (summary chunks)
    N+1. content_block_stop - text
    N+2. message_delta - stop_reason + output_tokens
    N+3. message_stop
    
    Args:
        model: Model name
        query: Search query
        tool_use_id: Tool use ID
        results: Search results dict
        input_tokens: Input token count
    
    Yields:
        SSE formatted strings
    """
    from kiro.streaming_anthropic import format_sse_event
    
    message_id = f"msg_{uuid.uuid4().hex[:24]}"
    summary = generate_search_summary(query, results)
    
    # Count output tokens WITHOUT Claude correction (MCP API response, not model generation)
    output_tokens = count_tokens(summary, apply_claude_correction=False)
    
    # Event 1: message_start
    yield format_sse_event("message_start", {
        "type": "message_start",
        "message": {
            "id": message_id,
            "type": "message",
            "role": "assistant",
            "model": model,
            "content": [],
            "stop_reason": None,
            "usage": {"input_tokens": input_tokens, "output_tokens": 0}
        }
    })
    
    # Event 2: content_block_start (server_tool_use)
    yield format_sse_event("content_block_start", {
        "type": "content_block_start",
        "index": 0,
        "content_block": {
            "id": tool_use_id,
            "type": "server_tool_use",
            "name": "web_search",
            "input": {}
        }
    })
    
    # Event 3: content_block_delta (input_json_delta)
    yield format_sse_event("content_block_delta", {
        "type": "content_block_delta",
        "index": 0,
        "delta": {
            "type": "input_json_delta",
            "partial_json": json.dumps({"query": query})
        }
    })
    
    # Event 4: content_block_stop (server_tool_use)
    yield format_sse_event("content_block_stop", {
        "type": "content_block_stop",
        "index": 0
    })
    
    # Event 5: content_block_start (web_search_tool_result)
    search_content = []
    for r in results.get("results", []):
        search_content.append({
            "type": "web_search_result",
            "title": r.get("title", ""),
            "url": r.get("url", ""),
            "encrypted_content": r.get("snippet", ""),
            "page_age": None
        })
    
    yield format_sse_event("content_block_start", {
        "type": "content_block_start",
        "index": 1,
        "content_block": {
            "type": "web_search_tool_result",
            "tool_use_id": tool_use_id,
            "content": search_content
        }
    })
    
    # Event 6: content_block_stop (web_search_tool_result)
    yield format_sse_event("content_block_stop", {
        "type": "content_block_stop",
        "index": 1
    })
    
    # Event 7: content_block_start (text)
    yield format_sse_event("content_block_start", {
        "type": "content_block_start",
        "index": 2,
        "content_block": {"type": "text", "text": ""}
    })
    
    # Events 8-N: content_block_delta (text_delta) - stream summary in chunks
    chunk_size = 100
    for i in range(0, len(summary), chunk_size):
        chunk = summary[i:i + chunk_size]
        yield format_sse_event("content_block_delta", {
            "type": "content_block_delta",
            "index": 2,
            "delta": {"type": "text_delta", "text": chunk}
        })
    
    # Event N+1: content_block_stop (text)
    yield format_sse_event("content_block_stop", {
        "type": "content_block_stop",
        "index": 2
    })
    
    # Event N+2: message_delta
    yield format_sse_event("message_delta", {
        "type": "message_delta",
        "delta": {"stop_reason": "end_turn", "stop_sequence": None},
        "usage": {"output_tokens": output_tokens}
    })
    
    # Event N+3: message_stop
    yield format_sse_event("message_stop", {
        "type": "message_stop"
    })


# ==================================================================================================
# SSE Emulation (OpenAI Format)
# ==================================================================================================

async def generate_openai_web_search_sse(
    model: str,
    query: str,
    tool_use_id: str,
    results: Dict,
    input_tokens: int
):
    """
    Generate OpenAI SSE stream for web_search response.
    
    CRITICAL: OpenAI format is COMPLETELY different from Anthropic:
    - data: {...} WITHOUT event: prefix
    - choices[0].delta structure
    - finish_reason instead of stop_reason
    - chat.completion.chunk object type
    
    Emulates server-side execution: returns summary directly as content,
    WITHOUT tool_calls flow (model doesn't call tool, MCP API already executed).
    
    Args:
        model: Model name
        query: Search query
        tool_use_id: Tool use ID (not used in OpenAI format)
        results: Search results dict
        input_tokens: Input token count
    
    Yields:
        SSE formatted strings (OpenAI format)
    
    Example OpenAI SSE:
        data: {"id":"chatcmpl-123","object":"chat.completion.chunk","created":1234567890,"model":"claude-sonnet-4","choices":[{"index":0,"delta":{"role":"assistant"},"finish_reason":null}]}
        
        data: {"id":"chatcmpl-123","object":"chat.completion.chunk","created":1234567890,"model":"claude-sonnet-4","choices":[{"index":0,"delta":{"content":"Here"},"finish_reason":null}]}
        
        data: [DONE]
    """
    from kiro.utils import generate_completion_id
    
    completion_id = generate_completion_id()
    created_time = int(time.time())
    summary = generate_search_summary(query, results)
    
    # Count output tokens WITHOUT Claude correction (MCP API response, not model generation)
    output_tokens = count_tokens(summary, apply_claude_correction=False)
    
    # Chunk 1: role
    chunk = {
        "id": completion_id,
        "object": "chat.completion.chunk",
        "created": created_time,
        "model": model,
        "choices": [{
            "index": 0,
            "delta": {"role": "assistant"},
            "finish_reason": None
        }]
    }
    yield f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n"
    
    # Chunks 2-N: content (stream summary in chunks)
    chunk_size = 100
    for i in range(0, len(summary), chunk_size):
        content_chunk = summary[i:i + chunk_size]
        chunk = {
            "id": completion_id,
            "object": "chat.completion.chunk",
            "created": created_time,
            "model": model,
            "choices": [{
                "index": 0,
                "delta": {"content": content_chunk},
                "finish_reason": None
            }]
        }
        yield f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n"
    
    # Chunk N+1: finish_reason + usage
    chunk = {
        "id": completion_id,
        "object": "chat.completion.chunk",
        "created": created_time,
        "model": model,
        "choices": [{
            "index": 0,
            "delta": {},
            "finish_reason": "stop"
        }],
        "usage": {
            "prompt_tokens": input_tokens,
            "completion_tokens": output_tokens,
            "total_tokens": input_tokens + output_tokens
        }
    }
    yield f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n"
    
    # Final: [DONE]
    yield "data: [DONE]\n\n"


# ==================================================================================================
# Path A: Native Anthropic Handler
# ==================================================================================================

def extract_query_from_messages(messages, api_format: str) -> Optional[str]:
    """
    Extract search query from first user message.
    
    IMPORTANT: messages is a list of Pydantic models, NOT dicts.
    Use hasattr() and getattr() to access fields.
    
    LIMITATION: Extracts query only from the FIRST message (single-turn).
    This is acceptable for web_search use case.
    
    Args:
        messages: List of messages from request (Pydantic models)
        api_format: "anthropic" or "openai"
    
    Returns:
        Search query string or None
    """
    if not messages:
        return None
    
    first_msg = messages[0]
    
    # Extract content (Pydantic model - always use hasattr/getattr)
    content = getattr(first_msg, 'content', None)
    if content is None:
        return None
    
    # Convert to text
    if isinstance(content, str):
        text = content
    elif isinstance(content, list):
        # Extract text from content blocks (могут быть Pydantic модели или dict)
        text_parts = []
        for block in content:
            # Handle both Pydantic models and dicts
            if hasattr(block, 'type') and hasattr(block, 'text'):
                # Pydantic model (TextContentBlock)
                if block.type == "text":
                    text_parts.append(block.text)
            elif isinstance(block, dict) and block.get("type") == "text":
                # Dict format
                text_parts.append(block.get("text", ""))
        text = "".join(text_parts)
    else:
        return None
    
    # Remove prefix if present (some clients add this)
    prefix = "Perform a web search for the query: "
    if text.startswith(prefix):
        query = text[len(prefix):]
    else:
        query = text
    
    return query.strip() if query.strip() else None


async def handle_native_web_search(
    request,
    request_data,
    auth_manager,
    api_format: str = "anthropic"
):
    """
    Handle native Anthropic web_search (Path A).
    
    This function bypasses /generateAssistantResponse entirely.
    Direct MCP API call → SSE emulation → return to client.
    
    Args:
        request: FastAPI Request
        request_data: Validated request (AnthropicMessagesRequest or ChatCompletionRequest)
        auth_manager: KiroAuthManager instance
        api_format: "anthropic" or "openai"
    
    Returns:
        StreamingResponse or JSONResponse
    """
    # Extract query from first user message
    query = extract_query_from_messages(request_data.messages, api_format)
    if not query:
        return JSONResponse(
            status_code=400,
            content={
                "type": "error",
                "error": {
                    "type": "invalid_request_error",
                    "message": "Cannot extract search query from messages"
                }
            }
        )
    
    logger.info(f"WebSearch query (Path A - native): {query}")
    
    # Call MCP API
    tool_use_id, results = await call_kiro_mcp_api(query, auth_manager)
    
    if results is None:
        return JSONResponse(
            status_code=500,
            content={
                "type": "error",
                "error": {
                    "type": "api_error",
                    "message": "Web search failed. Please try again."
                }
            }
        )
    
    # Count tokens WITHOUT Claude correction (MCP API, not model)
    input_tokens = count_message_tokens(
        [msg.model_dump() for msg in request_data.messages],
        apply_claude_correction=False
    )
    
    # Return response based on streaming mode and API format
    if request_data.stream:
        # Streaming mode - generate SSE
        logger.debug(f"Returning streaming web_search response (api_format={api_format})")
        
        if api_format == "openai":
            sse_generator = generate_openai_web_search_sse(
                request_data.model,
                query,
                tool_use_id,
                results,
                input_tokens
            )
        else:  # anthropic
            sse_generator = generate_anthropic_web_search_sse(
                request_data.model,
                query,
                tool_use_id,
                results,
                input_tokens
            )
        
        return StreamingResponse(
            sse_generator,
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "Connection": "keep-alive"}
        )
    else:
        # Non-streaming mode - return full JSON
        logger.debug(f"Returning non-streaming web_search response (api_format={api_format})")
        summary = generate_search_summary(query, results)
        
        # Count output tokens WITHOUT Claude correction (MCP API response)
        output_tokens = count_tokens(summary, apply_claude_correction=False)
        
        if api_format == "openai":
            # OpenAI format: chat.completion
            from kiro.utils import generate_completion_id
            completion_id = generate_completion_id()
            created_time = int(time.time())
            
            full_response = {
                "id": completion_id,
                "object": "chat.completion",
                "created": created_time,
                "model": request_data.model,
                "choices": [{
                    "index": 0,
                    "message": {
                        "role": "assistant",
                        "content": summary
                    },
                    "finish_reason": "stop"
                }],
                "usage": {
                    "prompt_tokens": input_tokens,
                    "completion_tokens": output_tokens,
                    "total_tokens": input_tokens + output_tokens
                }
            }
        else:  # anthropic
            # Anthropic format: message
            message_id = f"msg_{uuid.uuid4().hex[:24]}"
            
            # Build search results content
            search_content = []
            for r in results.get("results", []):
                search_content.append({
                    "type": "web_search_result",
                    "title": r.get("title", ""),
                    "url": r.get("url", ""),
                    "encrypted_content": r.get("snippet", ""),
                    "page_age": None
                })
            
            full_response = {
                "id": message_id,
                "type": "message",
                "role": "assistant",
                "content": [
                    {
                        "type": "server_tool_use",
                        "id": tool_use_id,
                        "name": "web_search",
                        "input": {"query": query}
                    },
                    {
                        "type": "web_search_tool_result",
                        "tool_use_id": tool_use_id,
                        "content": search_content
                    },
                    {
                        "type": "text",
                        "text": summary
                    }
                ],
                "model": request_data.model,
                "stop_reason": "end_turn",
                "stop_sequence": None,
                "usage": {
                    "input_tokens": input_tokens,
                    "output_tokens": output_tokens
                }
            }
        
        return JSONResponse(content=full_response)


# ==================================================================================================
# Path A v2: Model-Driven Native WebSearch (Anthropic)
# ==================================================================================================
#
# The original handle_native_web_search() bypasses the model entirely: it scrapes
# a query from messages[0], calls MCP, and emits the raw result list as a text
# block. The model never runs, so there is no reasoning and no synthesized answer.
#
# This v2 path restores the real Anthropic behaviour: the model decides what to
# search, the results are fed back as a tool_result, and the model's thinking +
# synthesized answer are streamed to the client.


def convert_native_web_search_to_function_tool(tools):
    """Replace Anthropic native web_search tool(s) with a plain function tool.

    Native server-side tools (type="web_search_20250305") are not understood by
    Kiro, but a normal function tool named "web_search" is. We swap them so the
    model can decide to call web_search like any other tool.

    Args:
        tools: List of AnthropicTool (or None)

    Returns:
        Tuple of (new_tools, had_native)
    """
    from kiro.models_anthropic import AnthropicTool

    if not tools:
        return tools, False

    had_native = False
    new_tools = []
    for tool in tools:
        ttype = getattr(tool, "type", None)
        tname = getattr(tool, "name", "")
        is_native_ws = (
            (ttype is not None and str(ttype).startswith("web_search"))
            or (tname == "web_search" and ttype is not None)
        )
        if is_native_ws:
            had_native = True
            new_tools.append(AnthropicTool(
                name="web_search",
                description="Search the web for current information. Use when you need up-to-date data from the internet.",
                input_schema={
                    "type": "object",
                    "properties": {
                        "query": {"type": "string", "description": "Search query"}
                    },
                    "required": ["query"],
                },
            ))
        else:
            new_tools.append(tool)

    return new_tools, had_native


def extract_web_search_tooluse(message_dict):
    """Return (tool_use_id, query) for the first web_search tool_use, else None.

    Args:
        message_dict: Anthropic message dict (as produced by
            collect_anthropic_response), with a "content" list of blocks.

    Returns:
        (tool_use_id, query) tuple, or None when there is no usable web_search call.
    """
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


def build_second_turn_request(request_data, tool_use_id, query, summary_text):
    """Build the second-turn request feeding search results back to the model.

    Appends an assistant message carrying the web_search tool_use and a user
    message carrying the tool_result (the search summary), then removes the
    web_search tool so the model cannot search again within this request.

    The original request_data is NOT mutated (uses model_copy).

    Args:
        request_data: Original AnthropicMessagesRequest
        tool_use_id: ID linking tool_use and tool_result
        query: The query the model chose
        summary_text: Formatted search results to feed back

    Returns:
        A new AnthropicMessagesRequest for the second round-trip.
    """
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


async def emit_message_dict_as_sse(message_dict, model):
    """Synthesize an Anthropic SSE event sequence from a full message dict.

    Used for the passthrough case (model chose not to search): we already have
    the complete assistant message from a non-streaming collect, so we replay it
    as a stream for clients that requested streaming.

    Args:
        message_dict: Anthropic message dict with "content" list of blocks.
        model: Model name to include in message_start.

    Yields:
        SSE formatted strings.
    """
    from kiro.streaming_anthropic import format_sse_event

    message_id = message_dict.get("id") or f"msg_{uuid.uuid4().hex[:24]}"
    content_blocks = message_dict.get("content") or []
    usage = message_dict.get("usage") or {}
    input_tokens = usage.get("input_tokens", 0)
    output_tokens = usage.get("output_tokens", 0)
    stop_reason = message_dict.get("stop_reason") or "end_turn"

    yield format_sse_event("message_start", {
        "type": "message_start",
        "message": {
            "id": message_id,
            "type": "message",
            "role": "assistant",
            "model": model,
            "content": [],
            "stop_reason": None,
            "stop_sequence": None,
            "usage": {"input_tokens": input_tokens, "output_tokens": 0},
        },
    })

    chunk_size = 100
    for index, block in enumerate(content_blocks):
        btype = block.get("type")

        if btype == "thinking":
            thinking_text = block.get("thinking", "") or ""
            yield format_sse_event("content_block_start", {
                "type": "content_block_start",
                "index": index,
                "content_block": {
                    "type": "thinking",
                    "thinking": "",
                    "signature": block.get("signature", ""),
                },
            })
            for i in range(0, len(thinking_text), chunk_size):
                yield format_sse_event("content_block_delta", {
                    "type": "content_block_delta",
                    "index": index,
                    "delta": {"type": "thinking_delta", "thinking": thinking_text[i:i + chunk_size]},
                })
            yield format_sse_event("content_block_stop", {"type": "content_block_stop", "index": index})

        elif btype == "text":
            text = block.get("text", "") or ""
            yield format_sse_event("content_block_start", {
                "type": "content_block_start",
                "index": index,
                "content_block": {"type": "text", "text": ""},
            })
            for i in range(0, len(text), chunk_size):
                yield format_sse_event("content_block_delta", {
                    "type": "content_block_delta",
                    "index": index,
                    "delta": {"type": "text_delta", "text": text[i:i + chunk_size]},
                })
            yield format_sse_event("content_block_stop", {"type": "content_block_stop", "index": index})

        elif btype == "tool_use":
            yield format_sse_event("content_block_start", {
                "type": "content_block_start",
                "index": index,
                "content_block": {
                    "type": "tool_use",
                    "id": block.get("id", ""),
                    "name": block.get("name", ""),
                    "input": {},
                },
            })
            yield format_sse_event("content_block_delta", {
                "type": "content_block_delta",
                "index": index,
                "delta": {
                    "type": "input_json_delta",
                    "partial_json": json.dumps(block.get("input", {}), ensure_ascii=False),
                },
            })
            yield format_sse_event("content_block_stop", {"type": "content_block_stop", "index": index})

    yield format_sse_event("message_delta", {
        "type": "message_delta",
        "delta": {"stop_reason": stop_reason, "stop_sequence": None},
        "usage": {"output_tokens": output_tokens},
    })
    yield format_sse_event("message_stop", {"type": "message_stop"})


def _tokenizer_inputs(request_data):
    """Serialize messages/tools/system for token estimation."""
    msgs = [m.model_dump() for m in request_data.messages]
    tools = [t.model_dump() for t in request_data.tools] if request_data.tools else None
    if isinstance(request_data.system, list):
        system = [b.model_dump() if hasattr(b, "model_dump") else b for b in request_data.system]
    else:
        system = request_data.system
    return msgs, tools, system


async def _kiro_collect(request, account, request_data):
    """One non-streaming Kiro round-trip; returns an Anthropic message dict."""
    from kiro.http_client import KiroHttpClient
    from kiro.converters_anthropic import anthropic_to_kiro
    from kiro.utils import generate_conversation_id
    from kiro.auth import AuthType
    from kiro.config import VPN_PROXY_URL
    from kiro.admin.settings_cache import resolve_proxy_url
    from kiro.streaming_anthropic import collect_anthropic_response

    auth_manager = account.auth_manager
    conv = generate_conversation_id()
    profile_arn = ""
    if auth_manager.auth_type == AuthType.KIRO_DESKTOP and auth_manager.profile_arn:
        profile_arn = auth_manager.profile_arn
    payload = anthropic_to_kiro(request_data, conv, profile_arn)
    url = f"{auth_manager.api_host}/generateAssistantResponse"
    proxy_url = resolve_proxy_url(account.config.get("proxy_url", ""), VPN_PROXY_URL) or None
    http_client = KiroHttpClient(
        auth_manager,
        shared_client=request.app.state.http_client,
        proxy_url=proxy_url,
    )
    try:
        resp = await http_client.request_with_retry("POST", url, payload, stream=True)
        if resp.status_code != 200:
            try:
                await resp.aclose()
            except Exception:
                pass
            raise RuntimeError(f"Kiro returned status {resp.status_code}")
        msgs, tools, system = _tokenizer_inputs(request_data)
        return await collect_anthropic_response(
            resp, request_data.model, account.model_cache, auth_manager,
            request_messages=msgs, request_tools=tools, request_system=system,
        )
    finally:
        await http_client.close()


async def _kiro_stream(request, account, request_data):
    """One streaming Kiro round-trip; yields Anthropic SSE strings."""
    from kiro.http_client import KiroHttpClient
    from kiro.converters_anthropic import anthropic_to_kiro
    from kiro.utils import generate_conversation_id
    from kiro.auth import AuthType
    from kiro.config import VPN_PROXY_URL
    from kiro.admin.settings_cache import resolve_proxy_url
    from kiro.streaming_anthropic import stream_kiro_to_anthropic

    auth_manager = account.auth_manager
    conv = generate_conversation_id()
    profile_arn = ""
    if auth_manager.auth_type == AuthType.KIRO_DESKTOP and auth_manager.profile_arn:
        profile_arn = auth_manager.profile_arn
    payload = anthropic_to_kiro(request_data, conv, profile_arn)
    url = f"{auth_manager.api_host}/generateAssistantResponse"
    proxy_url = resolve_proxy_url(account.config.get("proxy_url", ""), VPN_PROXY_URL) or None
    http_client = KiroHttpClient(
        auth_manager,
        shared_client=request.app.state.http_client,
        proxy_url=proxy_url,
    )
    try:
        resp = await http_client.request_with_retry("POST", url, payload, stream=True)
        if resp.status_code != 200:
            try:
                await resp.aclose()
            except Exception:
                pass
            raise RuntimeError(f"Kiro returned status {resp.status_code}")
        msgs, tools, system = _tokenizer_inputs(request_data)
        async for chunk in stream_kiro_to_anthropic(
            resp, request_data.model, account.model_cache, auth_manager,
            request_messages=msgs, request_tools=tools, request_system=system,
        ):
            yield chunk
    finally:
        await http_client.close()


async def handle_native_web_search_anthropic(request, request_data, account):
    """Model-driven native web_search handler (Path A v2).

    Two Kiro round-trips:
      1. Expose web_search as a normal function tool and let the model decide
         whether/what to search (non-streaming collect).
      2. If the model called web_search, execute it via MCP, feed the results
         back as a tool_result, and stream the model's thinking + synthesized
         answer to the client.

    If the model did not search, the first response is returned as-is.

    Args:
        request: FastAPI Request (for app.state.http_client)
        request_data: AnthropicMessagesRequest
        account: Account (auth_manager, model_cache, config)

    Returns:
        StreamingResponse or JSONResponse
    """
    from fastapi.responses import JSONResponse, StreamingResponse
    from kiro.streaming_anthropic import format_sse_event

    new_tools, _had_native = convert_native_web_search_to_function_tool(request_data.tools)

    # First round-trip is always non-streaming: we must inspect the full message
    # to see whether the model emitted a web_search tool_use.
    first_rd = request_data.model_copy(update={"tools": new_tools, "stream": False})
    try:
        first = await _kiro_collect(request, account, first_rd)
    except Exception as e:
        logger.error(f"Native web_search first call failed: {e}")
        return JSONResponse(status_code=502, content={
            "type": "error",
            "error": {"type": "api_error", "message": f"web_search first call failed: {e}"},
        })

    found = extract_web_search_tooluse(first)

    if not found:
        # Model chose not to search - return its direct answer.
        logger.info("Native web_search (Path A v2): model did not search, passthrough")
        if request_data.stream:
            async def passthrough_gen():
                async for ev in emit_message_dict_as_sse(first, request_data.model):
                    yield ev
            return StreamingResponse(
                passthrough_gen(),
                media_type="text/event-stream",
                headers={"Cache-Control": "no-cache", "Connection": "keep-alive"},
            )
        return JSONResponse(content=first)

    tool_use_id, query = found
    logger.info(f"WebSearch (Path A v2 - model-driven) query: {query}")

    _mcp_id, results = await call_kiro_mcp_api(query, account.auth_manager)
    if results is None:
        logger.error("MCP API call failed for native web_search (Path A v2)")
        return JSONResponse(status_code=502, content={
            "type": "error",
            "error": {"type": "api_error", "message": "Web search failed. Please try again."},
        })

    summary = generate_search_summary(query, results)
    base_for_second = request_data.model_copy(update={"tools": new_tools})
    second_rd = build_second_turn_request(base_for_second, tool_use_id, query, summary)

    if request_data.stream:
        async def search_gen():
            try:
                async for ev in _kiro_stream(request, account, second_rd.model_copy(update={"stream": True})):
                    yield ev
            except Exception as e:
                logger.error(f"Native web_search second (stream) call failed: {e}")
                yield format_sse_event("error", {
                    "type": "error",
                    "error": {"type": "api_error", "message": str(e)},
                })
        return StreamingResponse(
            search_gen(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "Connection": "keep-alive"},
        )

    try:
        second = await _kiro_collect(request, account, second_rd.model_copy(update={"stream": False}))
    except Exception as e:
        logger.error(f"Native web_search second call failed: {e}")
        return JSONResponse(status_code=502, content={
            "type": "error",
            "error": {"type": "api_error", "message": f"web_search synthesis failed: {e}"},
        })
    return JSONResponse(content=second)

#!/usr/bin/env python3
"""Hosted MCP and REST/OpenAPI adapter for the shared procurement core.

One FastAPI app, two protocols, identical behaviour:

- **MCP over StreamableHTTP** at ``/mcp`` — for MCP-native agents. The
  transport runs stateless with JSON responses (every request is
  self-contained), so Cloud Run autoscaling can route any request to any
  instance without breaking sessions.
- **REST/OpenAPI** — for everything that can't speak MCP. ``/tools`` lists
  the same tool schemas the MCP side declares; ``POST /tools/{tool_name}``
  calls any tool generically; and named convenience routes (``/search``,
  ``/details/{reference}``, ``/deadlines``, ``/matches``, ``/brief``,
  ``/bid-room/process``, ``/bid-room/classify``, ``/profile``,
  ``/cohere/analyze``) map one-to-one
  onto the highest-value tools. Interactive docs at ``/docs``, schema at
  ``/openapi.json``, liveness at ``/health`` (no upstream calls).

Agent-discovery documents are served under ``/.well-known`` (A2A agent card,
RFC 9728 protected-resource metadata, RFC 8414 authorization-server metadata,
and an ``mcp.json`` mirroring the registry entry). The hosted app is also its
own OAuth 2.1 authorization server (PKCE, DCR, CIMD) so Claude can sign a
user in; see ``docs/oauth.md``.

Both paths dispatch into ``procurement_core.service.call_tool_text``, so a
REST caller and an MCP agent always get byte-identical markdown for the same
tool and arguments. The bid-room routes are the exception: they return the
full JSON artifact envelope from ``process_bid_room_artifact`` (sandbox id,
artifact, rendered markdown) or ``classify_tender_artifact`` (artifact,
rendered markdown) and map payload errors to 400 and missing runtime
dependencies (E2B/Cohere/TypeSafe keys) to 503. Over MCP, ``classify_tender``
also returns its structured content as a second, JSON text block
(``mcp_text_blocks``).

Deploy: ``uvicorn server_http:app`` (see Dockerfile, Procfile, railway.json
in this directory). Local run: ``python server_http.py`` serves on :8000.
"""

import asyncio
import contextlib
import json
import sys
import time
from datetime import datetime, timezone
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

from fastapi import Body, FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse, Response
from starlette.exceptions import HTTPException as StarletteHTTPException
from mcp.server import Server, ServerRequestContext
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from mcp.types import (
    CallToolRequestParams,
    CallToolResult,
    GetPromptRequestParams,
    GetPromptResult,
    ListPromptsResult,
    ListToolsResult,
    TextContent,
    Tool,
)
from mcp_types import CLIENT_INFO_META_KEY

ROOT_DIR = Path(__file__).resolve().parents[2]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from procurement_core import blog, discovery, identity, oauth, storage, telemetry, trade_pages, usage  # noqa: E402
from procurement_core import http_hardening  # noqa: E402
from procurement_core.feedback import rate_key_for, rate_limit_scope  # noqa: E402
from procurement_core.auth import (  # noqa: E402
    FREE_WATCHLIST_LIMIT,
    GateError,
    access_help,
    access_help_text,
    checkout_url,
    PRO_TOOLS,
    PROTECTED_TOOLS,
    SIGN_IN_TOOLS,
    extract_bearer_key,
    gate_enabled,
    validate_key,
)
from procurement_core.billing import (  # noqa: E402
    WebhookError,
    create_billing_portal_session,
    create_checkout_session,
    process_webhook_event,
)
from procurement_core.identity import (  # noqa: E402
    check_tool_access,
    consume_pro_credit_if_needed,
    tenant_id_for,
)
from procurement_core.oauth_http import register_oauth_routes  # noqa: E402
from procurement_core.bid_room_upload_http import register_bid_room_upload_routes  # noqa: E402
from procurement_core.public_pages import register_public_pages  # noqa: E402
from procurement_core import web_pages  # noqa: E402
from procurement_core.service import (  # noqa: E402
    TOOL_NAMES,
    ClassifierNotConfigured,
    call_tool_text,
    call_tool_text_and_structured,
    is_tool_error_text,
    mcp_text_blocks,
    classify_tender_artifact_bounded,
    process_bid_room_artifact_bounded,
)
from mcp_tools import get_mcp_tools  # noqa: E402
from procurement_core.agent_contract import SERVER_INSTRUCTIONS, workflow_contract  # noqa: E402
from procurement_core.mcp_prompts import get_mcp_prompt, list_mcp_prompts  # noqa: E402

def _mcp_authorization_header(ctx: ServerRequestContext) -> str | None:
    """Read the Authorization header from the current MCP request context."""
    request = getattr(ctx, "request", None)
    headers = getattr(request, "headers", None)
    if headers is None:
        return None
    return headers.get("authorization")


def _protected_tool_name(payload: Any) -> str:
    """Name of the first protected tool a JSON-RPC body (single or batch) calls."""
    for message in payload if isinstance(payload, list) else [payload]:
        if isinstance(message, dict) and message.get("method") == "tools/call":
            name = (message.get("params") or {}).get("name")
            if isinstance(name, str) and name in PROTECTED_TOOLS:
                return name
    return ""


def _mcp_caller(ctx: ServerRequestContext) -> dict[str, Any]:
    """Telemetry caller context for the current MCP request."""
    request = getattr(ctx, "request", None)
    headers = getattr(request, "headers", None) or {}
    client = getattr(request, "client", None)
    meta = getattr(ctx, "meta", None)
    client_info = meta.get(CLIENT_INFO_META_KEY) if isinstance(meta, dict) else None
    return telemetry.caller_context(
        headers,
        transport="mcp",
        peer=getattr(client, "host", None),
        client_info=client_info if isinstance(client_info, dict) else None,
        protocol_version=getattr(ctx, "protocol_version", None) if client_info else None,
    )


def _rest_caller(request: Request, transport: str = "rest") -> dict[str, Any]:
    """Telemetry caller context for a REST call (or ``transport="web"`` for a page)."""
    return telemetry.caller_context(
        request.headers,
        transport=transport,
        peer=request.client.host if request.client else None,
    )


def _resolve_original_tool(tool_name: str) -> Tool | None:
    """Return the unmutated tool declaration so stateless instances strip SDK-owned args."""
    for tool in get_mcp_tools(include_hidden=True):
        if tool.name == tool_name:
            return tool
    return None


async def handle_list_tools(ctx: ServerRequestContext, params) -> ListToolsResult:
    """List available procurement MCP tools."""
    from procurement_core.openai_support import OpenAIListToolsResult
    return OpenAIListToolsResult(tools=get_mcp_tools())


async def handle_list_prompts(ctx: ServerRequestContext, params) -> ListPromptsResult:
    """List starter procurement prompts surfaced in Claude.ai and MCP clients."""
    return list_mcp_prompts()


async def handle_get_prompt(ctx: ServerRequestContext, params: GetPromptRequestParams) -> GetPromptResult:
    """Render a starter procurement prompt and record activation telemetry."""
    result = get_mcp_prompt(params)
    caller = _mcp_caller(ctx)
    record: dict[str, Any] | None = None
    token = extract_bearer_key(_mcp_authorization_header(ctx))
    if token and token.startswith(oauth.ACCESS_PREFIX):
        with contextlib.suppress(Exception):
            claims = oauth.validate_access_token(token)
            if claims.get("sub"):
                record = {"user_id": str(claims["sub"])}
    telemetry.capture(
        "mcp_prompt_selected",
        distinct_id=telemetry.distinct_id_for(record, caller),
        caller=caller,
        properties={"prompt_name": params.name, "authenticated": record is not None},
    )
    return result


async def handle_call_tool(ctx: ServerRequestContext, params: CallToolRequestParams) -> CallToolResult:
    """Handle an MCP tool call through the shared procurement core.

    Applies the same Pro-tool gate as REST: the Bearer key is read from the
    StreamableHTTP request headers via the MCP request context. Gate
    The HTTP gate challenges missing/invalid identities before dispatch.
    Denials that reach the handler (such as an inactive subscription) are
    tool errors, so clients can distinguish them from successful results.
    """
    name = params.name
    arguments = params.arguments or {}
    caller = _mcp_caller(ctx)
    try:
        record = await asyncio.to_thread(check_tool_access, name, _mcp_authorization_header(ctx))
    except GateError as exc:
        telemetry.capture_gate_denied(name, "mcp", exc.status_code, caller=caller)
        telemetry.set_mcp_call_context(
            ctx,
            arguments=arguments,
            caller=caller,
            error_type="permission",
            error_status=exc.status_code,
        )
        return CallToolResult(
            content=[
                TextContent(
                    type="text",
                    text=(
                        f"# workspaceAlberta access required\n\n{exc}\n\n"
                        f"{access_help_text(exc.status_code, name, email=exc.email, user_id=exc.user_id)}"
                    ),
                )
            ],
            is_error=True,
            _meta={"mcp/www_authenticate": [oauth.www_authenticate_challenge()]}
            if exc.status_code == 401 else None,
        )

    token = storage.set_tenant(tenant_id_for(record)) if record else None
    record_token = storage.set_tenant_record(record) if record else None
    started = time.monotonic()
    try:
        with rate_limit_scope(rate_key_for(caller, storage.current_tenant())):
            with usage.metering() as meter:
                text, structured = await call_tool_text_and_structured(name, arguments)
    finally:
        if record_token is not None:
            storage.reset_tenant_record(record_token)
        if token is not None:
            storage.reset_tenant(token)
    credit_note = await asyncio.to_thread(
        consume_pro_credit_if_needed, name, record, text=text, structured=structured
    )
    if credit_note:
        text = text + credit_note
    ok = telemetry.log_mcp_tool_call(
        name,
        record,
        arguments,
        text,
        int((time.monotonic() - started) * 1000),
        upstream=meter.log_fields(),
        caller=caller,
        ctx=ctx,
        known_tools=TOOL_NAMES,
    )
    if ok and name == "submit_feedback":
        await telemetry.capture_submit_feedback_to_posthog(
            arguments, record=record, caller=caller, ctx=ctx
        )
    return CallToolResult(
        content=[TextContent(type="text", text=block) for block in mcp_text_blocks(name, text, structured)],
        structured_content=structured,
        is_error=is_tool_error_text(text),
    )


mcp_server = Server(
    "canadabuys",
    version="1.3.0",
    instructions=SERVER_INSTRUCTIONS,
    on_list_tools=handle_list_tools,
    on_call_tool=handle_call_tool,
    on_list_prompts=handle_list_prompts,
    on_get_prompt=handle_get_prompt,
)
from procurement_core.openai_wire import preserve_auth_metadata
mcp_server.middleware.append(preserve_auth_metadata)
telemetry.instrument_mcp_server(mcp_server, resolve_original_tool=_resolve_original_tool)
session_manager: StreamableHTTPSessionManager | None = None


@contextlib.asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Run the StreamableHTTP MCP session manager for the app lifetime."""
    global session_manager
    oauth.validate_hosted_configuration()
    # Built per startup: the SDK allows .run() only once per manager instance.
    # Stateless + JSON: Cloud Run autoscaling routes each request to any
    # instance, so in-memory sessions would intermittently fail with
    # "Missing session ID".
    session_manager = StreamableHTTPSessionManager(
        app=mcp_server,
        json_response=True,
        stateless=True,
    )
    try:
        async with session_manager.run():
            yield
    finally:
        session_manager = None
        await telemetry.shutdown_mcp_analytics()


app = FastAPI(
    title="WorkspaceAlberta Procurement API",
    description=(
        "workspaceAlberta procurement API for every CanadaBuys and Alberta "
        "Purchasing Connection notice, matched to any business, with Buy "
        "Canadian signals, daily bid briefs, and a read-only industrial "
        "support catalog."
    ),
    version="1.3.0",
    lifespan=lifespan,
    # Swagger lists tags in this order: what a first-time visitor wants first.
    openapi_tags=[
        {"name": "procurement", "description": "Search tenders, details, deadlines, matches and briefs. Free."},
        {"name": "profile", "description": "Save or read your business profile (free sign-in)."},
        {"name": "bid-room", "description": "Pro: tender document review."},
        {"name": "analysis", "description": "Pro: Cohere tender analysis."},
        {"name": "tools", "description": "Call any tool by its MCP name."},
        {"name": "system", "description": "Health, tool list and token status."},
    ],
)

# Browser-based MCP clients (web inspectors, playgrounds) need CORS to pass
# preflight; the API is public, so a wildcard is acceptable. Authorization
# headers still apply per request for Pro tools.
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["mcp-session-id", "mcp-protocol-version", "WWW-Authenticate"],
)
register_oauth_routes(app)
register_bid_room_upload_routes(app)
register_public_pages(app)
# Added last, so it is the outermost layer: it sees every response, and keeps
# any header a route (such as the OAuth sign-in pages) already set.
app.add_middleware(http_hardening.SecurityHeadersMiddleware)


def serialize_tool(tool: Tool) -> dict[str, Any]:
    """Return a JSON-safe representation of an MCP Tool with wire-case keys."""
    return tool.model_dump(by_alias=True, exclude_none=True)


MAX_REST_STRING = 2000


def _tool_schema(tool_name: str) -> dict[str, Any]:
    for tool in get_mcp_tools(include_hidden=True):
        if tool.name == tool_name:
            return getattr(tool, "input_schema", None) or getattr(tool, "inputSchema", None) or {}
    return {}


_JSON_TYPES = {
    "string": (str,),
    "integer": (int,),
    "number": (int, float),
    "boolean": (bool,),
    "array": (list,),
    "object": (dict,),
}


def validate_rest_arguments(tool_name: str, arguments: dict[str, Any] | None) -> list[dict[str, Any]]:
    """Check REST arguments against the tool's input schema.

    REST callers (people in /docs, scripts) get a 422 that names the bad field
    instead of a silently ignored field or an internal error string. The MCP
    path is unchanged.
    """
    if arguments is None:
        return []
    if not isinstance(arguments, dict):
        return [{"loc": ["body"], "msg": "The request body must be a JSON object."}]
    schema = _tool_schema(tool_name)
    properties: dict[str, Any] = schema.get("properties") or {}
    errors: list[dict[str, Any]] = []
    for key, value in arguments.items():
        spec = properties.get(key)
        if spec is None:
            if isinstance(schema.get("additionalProperties"), dict):
                continue  # schema explicitly allows typed extra fields
            if properties:
                errors.append({
                    "loc": ["body", key],
                    "msg": f"Unknown field '{key}'. Valid fields: {', '.join(sorted(properties))}.",
                })
            continue
        expected = spec.get("type")
        allowed = _JSON_TYPES.get(expected) if isinstance(expected, str) else None
        if value is None:
            continue
        if allowed and (not isinstance(value, allowed) or (expected in {"integer", "number"} and isinstance(value, bool))):
            errors.append({"loc": ["body", key], "msg": f"'{key}' must be {'an' if expected[0] in 'aeiou' else 'a'} {expected}."})
            continue
        if isinstance(value, str) and len(value) > MAX_REST_STRING:
            errors.append({"loc": ["body", key], "msg": f"'{key}' is too long (max {MAX_REST_STRING} characters)."})
        if expected == "integer" and key in {"limit", "days"} and value < 1:
            errors.append({"loc": ["body", key], "msg": f"'{key}' must be 1 or more."})
        if spec.get("enum") and value not in spec["enum"]:
            errors.append({"loc": ["body", key], "msg": f"'{key}' must be one of: {', '.join(map(str, spec['enum']))}."})
    if "source" in properties and isinstance(arguments.get("source"), str):
        if arguments["source"].strip().lower() not in {"", "all", "both", "federal", "canadabuys", "canada", "national", "alberta", "apc"}:
            errors.append({"loc": ["body", "source"], "msg": "'source' must be all, federal or alberta."})
    return errors


async def run_tool(
    tool_name: str,
    arguments: dict[str, Any] | None = None,
    authorization: str | None = None,
    caller: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Run a shared-core tool and return a REST-friendly envelope.

    Pro tools (see ``auth.PRO_TOOLS``) require a valid subscriber Bearer key
    when the gate is enabled; the subscriber's key hash becomes the tenant
    context so profile/watchlist reads hit their own row.
    """
    if tool_name not in TOOL_NAMES:
        raise HTTPException(status_code=404, detail=f"Unknown tool: {tool_name}")
    errors = validate_rest_arguments(tool_name, arguments)
    if errors:
        raise HTTPException(status_code=422, detail=errors)

    try:
        # Key validation hits Supabase/Stripe with blocking urlopen on cache
        # misses; keep it off the event loop.
        record = await asyncio.to_thread(check_tool_access, tool_name, authorization)
    except GateError as exc:
        telemetry.capture_gate_denied(tool_name, "rest", exc.status_code, caller=caller)
        headers = {}
        if exc.status_code == 401:
            headers["WWW-Authenticate"] = oauth.www_authenticate_challenge()
        raise HTTPException(status_code=exc.status_code, detail=str(exc), headers=headers) from exc

    token = storage.set_tenant(tenant_id_for(record)) if record else None
    record_token = storage.set_tenant_record(record) if record else None
    started = time.monotonic()
    try:
        with rate_limit_scope(rate_key_for(caller, storage.current_tenant())):
            with usage.metering() as meter:
                content, structured = await call_tool_text_and_structured(tool_name, arguments or {})
    finally:
        if record_token is not None:
            storage.reset_tenant_record(record_token)
        if token is not None:
            storage.reset_tenant(token)
    credit_note = await asyncio.to_thread(
        consume_pro_credit_if_needed, tool_name, record, text=content, structured=structured
    )
    if credit_note:
        content = content + credit_note
    telemetry.capture_tool_call(
        tool_name, "rest", record, arguments, content, int((time.monotonic() - started) * 1000),
        upstream=meter.log_fields(), caller=caller,
    )
    return {
        "tool": tool_name,
        "content_type": "text/markdown",
        "content": content,
    }


async def _read_http_body(receive: Any, limit: int | None = None) -> bytes:
    """Read the whole request body; raise ``BodyTooLarge`` past ``limit`` bytes."""
    chunks: list[bytes] = []
    size = 0
    more = True
    while more:
        message = await receive()
        if message["type"] == "http.disconnect":
            return b""
        if message["type"] == "http.request":
            chunk = message.get("body") or b""
            size += len(chunk)
            if limit is not None and size > limit:
                raise http_hardening.BodyTooLarge(size)
            chunks.append(chunk)
            more = bool(message.get("more_body"))
        else:
            more = False
    return b"".join(chunks)


def _replay_receive(body: bytes):
    sent = False

    async def receive() -> dict[str, Any]:
        nonlocal sent
        if sent:
            return {"type": "http.disconnect"}
        sent = True
        return {"type": "http.request", "body": body, "more_body": False}

    return receive


def _header_value(scope: dict[str, Any], name: str) -> str | None:
    target = name.lower().encode("ascii")
    for key, value in scope.get("headers") or []:
        if key == target:
            return value.decode("latin-1")
    return None


def _scope_headers_dict(scope: dict[str, Any]) -> dict[str, str]:
    return {
        key.decode("latin-1").lower(): value.decode("latin-1")
        for key, value in (scope.get("headers") or [])
    }


class MCPStreamableHTTPApp:
    """ASGI adapter for the MCP StreamableHTTP session manager."""

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if session_manager is None:
            raise RuntimeError("MCP session manager is not running")
        if scope.get("type") == "http" and scope.get("method") == "GET":
            # The stateless transport has no server-push stream and never
            # answers GET, leaving the connection hanging; fail fast instead.
            response = JSONResponse(
                {"error": "Method Not Allowed. POST JSON-RPC messages to this endpoint."},
                status_code=405,
                headers={"Allow": "POST, DELETE"},
            )
            await response(scope, receive, send)
            return
        body = b""
        if scope.get("type") == "http":
            limit = http_hardening.body_limit_bytes()
            declared = _header_value(scope, "content-length") or ""
            try:
                if declared.isdigit() and int(declared) > limit:
                    raise http_hardening.BodyTooLarge(int(declared))
                body = await _read_http_body(receive, limit)
            except http_hardening.BodyTooLarge:
                http_hardening.security_event("mcp_body_too_large", limit=limit)
                response = JSONResponse(
                    {"error": "request_too_large", "error_description": f"MCP request bodies are limited to {limit} bytes."},
                    status_code=413,
                )
                await response(scope, _replay_receive(b""), send)
                return
            try:
                payload = json.loads(body) if body else None
            except (json.JSONDecodeError, UnicodeDecodeError):
                payload = None
            # Partial auth: all protected tools must 401 at the
            # HTTP layer *before* the SDK wraps the refusal in a 200 tool
            # result. initialize, tools/list, and free tools stay open.
            if (gate_enabled() or storage.is_hosted()) and body:
                if payload is not None and oauth.mcp_calls_pro_tool(payload, PROTECTED_TOOLS):
                    authorization = _header_value(scope, "authorization")
                    if not await asyncio.to_thread(identity.has_presentable_identity, authorization):
                        tool_name = _protected_tool_name(payload)
                        peer = scope["client"][0] if isinstance(scope.get("client"), (tuple, list)) and scope["client"] else None
                        caller = telemetry.caller_context(_scope_headers_dict(scope), transport="mcp", peer=peer)
                        telemetry.capture_gate_denied(tool_name, "mcp", 401, caller=caller)
                        response = JSONResponse(
                            {
                                "error": "invalid_token",
                                "error_description": "Authentication required for this tool",
                                **access_help(401, tool_name),
                            },
                            status_code=401,
                            headers={"WWW-Authenticate": oauth.www_authenticate_challenge()},
                        )
                        await response(scope, _replay_receive(b""), send)
                        return
            # The SDK 406s unless the client accepts BOTH application/json and
            # text/event-stream; many simple HTTP clients send only one. The
            # server runs in JSON response mode, so widening Accept is safe.
            headers = [(key, value) for key, value in scope.get("headers", []) if key != b"accept"]
            headers.append((b"accept", b"application/json, text/event-stream"))
            scope = {**scope, "headers": headers}
            receive = _replay_receive(body)
        await telemetry.wrap_mcp_http_handler(session_manager.handle_request)(scope, receive, send)
        # Let PostHog MCP's fire-and-forget capture task sanitize and enqueue before Cloud Run throttles CPU.
        await asyncio.sleep(0)


app.add_route("/mcp", MCPStreamableHTTPApp(), methods=["GET", "POST", "DELETE"])


@app.get("/", include_in_schema=False)
async def landing(request: Request) -> HTMLResponse:
    """Human-friendly landing page with MCP connect instructions.

    Browsers count as ``landing_page_viewed``; MCP clients, crawlers and
    scripts probing the root count as ``endpoint_root_hit``.
    """
    caller = _rest_caller(request, "web")
    is_browser = caller["ua_family"] == "browser"
    telemetry.capture(
        "landing_page_viewed" if is_browser else "endpoint_root_hit",
        caller=caller,
        properties={"source": "direct", "is_browser": is_browser},
    )
    return HTMLResponse(
        web_pages.landing_page(_public_mcp_url(request)),
        headers={
            "Link": (
                '</.well-known/mcp.json>; rel="mcp-server"; type="application/json", '
                '</.well-known/agent.json>; rel="agent-card"; type="application/json", '
                '</llms.txt>; rel="alternate"; type="text/markdown"'
            )
        },
    )


def _public_mcp_url(request: Request) -> str:
    """The one connection URL shown to people.

    Always the public origin (custom domain, or ``WA_PUBLIC_MCP_URL``) —
    never the Cloud Run host the proxy forwards to — so every page shows the
    same address and the OAuth resource check matches what clients paste.
    """
    return oauth.public_mcp_resource()


@app.get("/pricing", include_in_schema=False)
async def pricing_page(request: Request) -> HTMLResponse:
    telemetry.capture("pricing_page_viewed", caller=_rest_caller(request, "web"), properties={"source": "direct"})
    return HTMLResponse(web_pages.pricing_page())


@app.get("/features", include_in_schema=False)
async def features_page(request: Request) -> HTMLResponse:
    telemetry.capture("features_page_viewed", caller=_rest_caller(request, "web"), properties={"source": "direct"})
    return HTMLResponse(web_pages.features_page(_public_mcp_url(request)))


@app.api_route("/terms", methods=["GET", "HEAD"], include_in_schema=False)
async def terms_page() -> RedirectResponse:
    return RedirectResponse("/pricing#terms", status_code=302)


@app.get("/developers", include_in_schema=False)
async def developers_page(request: Request) -> HTMLResponse:
    return HTMLResponse(web_pages.developers_page(_public_mcp_url(request)))


@app.get("/try", include_in_schema=False)
async def try_page(request: Request) -> HTMLResponse:
    telemetry.capture("try_page_viewed", caller=_rest_caller(request, "web"), properties={"source": "direct"})
    return HTMLResponse(web_pages.try_page())


@app.get("/victory-garden", include_in_schema=False)
async def victory_garden_html(request: Request) -> HTMLResponse:
    """Public Victory Garden editorial & live industrial-pivot audit page."""
    from procurement_core.victory_garden_page import render_victory_garden_page

    telemetry.capture(
        "victory_garden_page_viewed",
        caller=_rest_caller(request, "web"),
        properties={"source": "direct"},
    )
    return HTMLResponse(render_victory_garden_page(_public_mcp_url(request), _public_origin()))


@app.post("/victory-garden", tags=["procurement"])
async def victory_garden_api(
    request: Request,
    arguments: dict[str, Any] | None = Body(default=None),
) -> JSONResponse:
    """Free Victory Garden audit: website URL/description -> Core Fit + Pivot Lanes + Grants."""
    from procurement_core.victory_garden import victory_garden_brief_result

    args = arguments if isinstance(arguments, dict) else {}
    website_url = str(args.get("website_url") or args.get("url") or "").strip()
    description = str(args.get("description") or "").strip()
    if not website_url and not description:
        return JSONResponse(
            {"detail": "Provide a website_url (e.g. https://yourshop.ca) or a brief shop description."},
            status_code=422,
        )
    started = time.monotonic()
    try:
        markdown, structured = await victory_garden_brief_result(args)
    except ValueError as exc:
        return JSONResponse({"detail": str(exc)}, status_code=400)
    except Exception:  # noqa: BLE001
        return JSONResponse(
            {"detail": "Victory Garden audit could not complete right now. Please try again shortly."},
            status_code=502,
        )
    telemetry.capture(
        "victory_garden_audit",
        caller=_rest_caller(request, "web"),
        properties={
            "has_url": bool(website_url),
            "core_count": structured.get("core_count", 0),
            "pivot_count": structured.get("pivot_count", 0),
            "ms": int((time.monotonic() - started) * 1000),
        },
    )
    return JSONResponse({**structured, "markdown": markdown})


@app.post("/try/search", include_in_schema=False)
async def try_search(request: Request, arguments: dict[str, Any] | None = Body(default=None)) -> JSONResponse:
    """Browser search for the /try page: structured records, plain-language errors."""
    args = arguments if isinstance(arguments, dict) else {}
    keywords = args.get("keywords")
    if not isinstance(keywords, str) or not keywords.strip():
        return JSONResponse({"message": "Type a word to search for, for example: concrete."}, status_code=422)
    if len(keywords) > 200:
        return JSONResponse({"message": "Please use 200 characters or fewer."}, status_code=422)
    source = args.get("source") if args.get("source") in {"all", "federal", "alberta"} else "all"
    started = time.monotonic()
    try:
        _, structured = await call_tool_text_and_structured(
            "search_opportunities", {"keywords": keywords.strip(), "source": source, "limit": 20}
        )
    except Exception:  # noqa: BLE001 - never show internals to a browser visitor
        structured = None
    telemetry.capture(
        "try_search", caller=_rest_caller(request, "web"),
        properties={"source": source, "ms": int((time.monotonic() - started) * 1000)},
    )
    if not structured:
        return JSONResponse({"message": "Search did not work just now. Please try again in a minute."}, status_code=502)
    now = datetime.now(timezone.utc)

    def _still_open(record: dict[str, Any]) -> bool:
        closes_at = record.get("closes_at")
        if not closes_at:
            return True
        try:
            return datetime.fromisoformat(closes_at) >= now
        except ValueError:
            return True

    records = [r for r in structured.get("opportunities") or [] if _still_open(r)]
    sources = sorted({r.get("source") for r in records if r.get("source")})
    summary = (f"{len(records)} open tender{'s' if len(records) != 1 else ''} for “{keywords.strip()}” "
               f"from {' and '.join(sources) or 'the sources'}.")
    return JSONResponse({
        "summary": summary,
        "opportunities": records,
        "warnings": [w for w in structured.get("warnings") or [] if not any(t in w.lower() for t in ("fallback", "cache", "planner"))][:3],
    })


@app.get("/health", tags=["system"])
async def health() -> dict[str, Any]:
    """Report service health without calling upstream procurement sources."""
    return {
        "status": "ok",
        "server": "workspacealberta-procurement",
        "mcp": {"streamable_http": "/mcp"},
        "rest": {"openapi": "/openapi.json", "docs": "/docs"},
        "tools": len(TOOL_NAMES),
        "gate": {
            "enabled": gate_enabled(),
            "pro_tools": sorted(PRO_TOOLS),
        },
    }


def _wants_html(request: Request) -> bool:
    """True for a person's browser navigating to a page (not fetch/API/MCP calls)."""
    accept = request.headers.get("accept", "")
    return request.method == "GET" and "text/html" in accept


@app.get("/me", tags=["system"], response_model=None)
async def me(request: Request) -> dict[str, Any] | HTMLResponse:
    """Validate the caller's OAuth token or legacy key and report status."""
    if not extract_bearer_key(request.headers.get("authorization")) and _wants_html(request):
        return HTMLResponse(web_pages.me_page(), status_code=200)
    if not extract_bearer_key(request.headers.get("authorization")):
        raise HTTPException(
            status_code=401,
            detail="Sign in or send `Authorization: Bearer wa_live_...`.",
            headers={"WWW-Authenticate": oauth.www_authenticate_challenge()},
        )
    try:
        record = await asyncio.to_thread(identity.resolve_bearer, request.headers.get("authorization"))
    except GateError as exc:
        headers = {}
        if exc.status_code == 401:
            headers["WWW-Authenticate"] = oauth.www_authenticate_challenge()
        raise HTTPException(status_code=exc.status_code, detail=str(exc), headers=headers) from exc
    if not record:
        raise HTTPException(
            status_code=401,
            detail="Sign in or send `Authorization: Bearer wa_live_...`.",
            headers={"WWW-Authenticate": oauth.www_authenticate_challenge()},
        )
    email = str(record.get("email") or "")
    user_id = str(record.get("user_id") or "")
    return {
        "status": record.get("status"),
        "plan": record.get("plan"),
        "email": email,
        "auth_type": record.get("auth_type"),
        "pro_active": record.get("pro_active"),
        "free_credits_remaining": record.get("free_credits_remaining", 0),
        "paid_credits": record.get("paid_credits", 0),
        "credits_remaining": record.get("credits_remaining", 0),
        "free_watchlist_limit": FREE_WATCHLIST_LIMIT,
        "sign_in_tools": sorted(SIGN_IN_TOOLS),
        "pro_tools": sorted(PRO_TOOLS),
        "billing": {
            "checkout_pro": checkout_url("pro", email=email, user_id=user_id),
            "checkout_pack_1": checkout_url("pack_1", email=email, user_id=user_id),
            "checkout_pack_3": checkout_url("pack_3", email=email, user_id=user_id),
            "portal": f"{oauth.public_origin()}/billing/portal",
        },
    }


@app.get("/checkout", include_in_schema=False, response_model=None)
async def checkout(
    request: Request,
    plan: str = "pro",
    email: str = "",
    user_id: str = "",
) -> RedirectResponse | HTMLResponse | JSONResponse:
    """Redirect to a Stripe Checkout Session (or prefilled Payment Link) for Pro or Bid Packs."""
    caller = _rest_caller(request, "web")
    try:
        result = await asyncio.to_thread(
            create_checkout_session,
            plan,
            email=email,
            user_id=user_id,
            origin=oauth.public_origin(),
        )
    except WebhookError as exc:
        if _wants_html(request):
            return HTMLResponse(
                web_pages.message_page("Checkout unavailable", "Checkout unavailable", str(exc)),
                status_code=exc.status_code,
            )
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
    checkout_record = {"user_id": user_id or email} if (user_id or email) else None
    telemetry.capture(
        "checkout_started",
        distinct_id=telemetry.distinct_id_for(checkout_record, caller),
        caller=caller,
        properties={
            "plan": result.get("plan", plan),
            "source": result.get("source", ""),
            "authenticated": checkout_record is not None,
        },
    )
    return RedirectResponse(result["url"], status_code=303)


@app.get("/billing/success", include_in_schema=False)
async def billing_success(plan: str = "pro") -> HTMLResponse:
    """Friendly confirmation page after Stripe Checkout completes."""
    return HTMLResponse(web_pages.billing_success_page(plan))


@app.get("/billing/portal", include_in_schema=False, response_model=None)
async def billing_portal_get(request: Request) -> RedirectResponse | HTMLResponse | JSONResponse:
    """Self-serve Stripe billing portal for managing or cancelling a Pro subscription."""
    auth_header = request.headers.get("authorization")
    if extract_bearer_key(auth_header):
        try:
            record = await asyncio.to_thread(identity.resolve_bearer, auth_header)
        except GateError as exc:
            raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
        customer_id = str((record or {}).get("stripe_customer_id") or "")
        try:
            portal = await asyncio.to_thread(
                create_billing_portal_session,
                customer_id,
                return_url=f"{oauth.public_origin()}/pricing",
            )
        except WebhookError as exc:
            raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
        if _wants_html(request):
            return RedirectResponse(portal["url"], status_code=303)
        return JSONResponse(portal)
    return HTMLResponse(web_pages.billing_portal_page())


@app.post("/billing/portal", include_in_schema=False, response_model=None)
async def billing_portal_post(request: Request) -> RedirectResponse | HTMLResponse:
    """Open the Stripe Billing Portal by matching the subscriber's billing email."""
    form = await request.form()
    email = str(form.get("email") or "").strip().lower()
    if not email or "@" not in email:
        return HTMLResponse(
            web_pages.billing_portal_page(error="Enter the email address you used at checkout."),
            status_code=400,
        )
    subscriber = await asyncio.to_thread(identity.lookup_subscriber_by_email, email)
    customer_id = str((subscriber or {}).get("stripe_customer_id") or "")
    try:
        portal = await asyncio.to_thread(
            create_billing_portal_session,
            customer_id,
            return_url=f"{oauth.public_origin()}/pricing",
        )
    except WebhookError:
        return HTMLResponse(
            web_pages.billing_portal_page(
                error=(
                    "We could not open an automatic billing portal for that email right now. "
                    "Check that it matches your Stripe receipt, or email christian@warreandvavasour.com and we will update or cancel your plan right away."
                )
            ),
            status_code=200,
        )
    return RedirectResponse(portal["url"], status_code=303)


# ---------------------------------------------------------------------------
# Agent-discovery documents.
#
# Agent registries and security scanners crawl these well-known paths within
# hours of an MCP registry publish (observed in production access logs). All
# are derived from request.base_url so they stay correct on any host.
# ---------------------------------------------------------------------------

STRIPE_SUBSCRIBE_URL = "https://buy.stripe.com/14AfZieZmcb2eYB5v1g7e0a"
REPO_URL = "https://github.com/WarreAndVavasour/WorkspaceAlberta"


def _base_url(request: Request) -> str:
    return str(request.base_url).rstrip("/")


def _public_origin() -> str:
    """Canonical public origin (never the internal Cloud Run *.run.app host)."""
    return oauth.public_mcp_resource().removesuffix("/mcp").rstrip("/")


def _agent_card(base: str) -> dict[str, Any]:
    """Build an enriched A2A agent card from the live tool list."""
    return discovery.build_agent_card(base, version=app.version, tools=get_mcp_tools())


@app.get("/.well-known/agent.json", include_in_schema=False)
@app.get("/.well-known/agent-card.json", include_in_schema=False)
@app.get("/agents/.well-known/agent-card.json", include_in_schema=False)
@app.get("/mcp/.well-known/agent-card.json", include_in_schema=False)
async def agent_card(request: Request) -> JSONResponse:
    """A2A agent card at every location crawlers have asked for."""
    return JSONResponse(_agent_card(_public_origin()), headers={"Cache-Control": "public, max-age=3600"})


@app.get("/agent/authenticatedExtendedCard", include_in_schema=False)
async def authenticated_extended_card(request: Request) -> JSONResponse:
    """A2A extended card: 401 without a key, subscriber view with one."""
    key = extract_bearer_key(request.headers.get("authorization"))
    if not key:
        return JSONResponse(
            {"error": "Send `Authorization: Bearer wa_live_...` for the extended card."},
            status_code=401,
            headers={"WWW-Authenticate": "Bearer"},
        )
    try:
        validate_key(key)
    except GateError as exc:
        return JSONResponse(
            {"error": str(exc)},
            status_code=exc.status_code,
            headers={"WWW-Authenticate": "Bearer"},
        )
    card = _agent_card(_public_origin())
    card["authenticated"] = True
    card["proTools"] = sorted(PRO_TOOLS)
    return JSONResponse(card)


@app.get("/.well-known/oauth-protected-resource", include_in_schema=False)
@app.get("/.well-known/oauth-protected-resource/mcp", include_in_schema=False)
async def oauth_protected_resource() -> JSONResponse:
    """RFC 9728 protected-resource metadata for the MCP endpoint.

    ``resource`` is the canonical public MCP URL, not ``request.base_url``,
    because Claude requires an exact match with the URL users paste and
    Cloud Run sees the internal ``*.run.app`` host behind Cloudflare.
    """
    return JSONResponse(oauth.protected_resource_metadata())


@app.get("/.well-known/oauth-authorization-server", include_in_schema=False)
async def oauth_authorization_server() -> JSONResponse:
    """RFC 8414 metadata for the in-process workspaceAlberta authorization server."""
    return JSONResponse(oauth.authorization_server_metadata())


@app.get("/.well-known/mcp.json", include_in_schema=False)
async def mcp_well_known(request: Request) -> JSONResponse:
    """MCP server-discovery document mirroring the Official MCP Registry server.json."""
    return JSONResponse(
        discovery.build_mcp_well_known(_public_origin(), version=app.version),
        headers={"Cache-Control": "public, max-age=3600"},
    )


@app.get("/.well-known/mcp/server-card.json", include_in_schema=False)
async def mcp_server_card(request: Request) -> JSONResponse:
    """Static MCP Server Card for Smithery, MCPfinder, and static registry crawlers."""
    return JSONResponse(
        discovery.build_mcp_server_card(_public_origin(), version=app.version, tools=get_mcp_tools()),
        headers={"Cache-Control": "public, max-age=3600"},
    )


@app.get("/llms.txt", include_in_schema=False)
async def llms_txt() -> PlainTextResponse:
    """Concise llmstxt.org Markdown map for AI search engines and autonomous agents."""
    return PlainTextResponse(
        discovery.build_llms_txt(_public_origin()),
        media_type="text/markdown; charset=utf-8",
        headers={"Cache-Control": "public, max-age=3600"},
    )


@app.get("/llms-full.txt", include_in_schema=False)
async def llms_full_txt() -> PlainTextResponse:
    """Full machine-readable reference with every live MCP tool and REST quick-start."""
    return PlainTextResponse(
        discovery.build_llms_full_txt(_public_origin(), version=app.version, tools=get_mcp_tools()),
        media_type="text/markdown; charset=utf-8",
        headers={"Cache-Control": "public, max-age=3600"},
    )


@app.get("/robots.txt", include_in_schema=False)
async def robots_txt() -> PlainTextResponse:
    """Search and AI-search crawler directives."""
    return PlainTextResponse(
        discovery.build_robots_txt(_public_origin()),
        media_type="text/plain; charset=utf-8",
        headers={"Cache-Control": "public, max-age=3600"},
    )


@app.get(f"/{discovery.INDEXNOW_KEY}.txt", include_in_schema=False)
async def indexnow_key_file() -> PlainTextResponse:
    """IndexNow ownership verification key for instant Bing / ChatGPT Search indexing."""
    return PlainTextResponse(
        discovery.INDEXNOW_KEY,
        media_type="text/plain; charset=utf-8",
        headers={"Cache-Control": "public, max-age=86400"},
    )


@app.get("/sitemap.xml", include_in_schema=False)
async def sitemap_xml() -> Response:
    """Dynamic XML sitemap covering core pages, trade tender hubs, and blog posts."""
    posts = blog.load_posts()
    return Response(
        discovery.build_sitemap_xml(_public_origin(), blog_posts=posts),
        media_type="application/xml; charset=utf-8",
        headers={"Cache-Control": "public, max-age=3600"},
    )


@app.get("/tenders", include_in_schema=False)
async def tenders_index_page() -> HTMLResponse:
    """Public hub of live trade-specific Canadian government contract pages."""
    return HTMLResponse(
        trade_pages.render_trades_index_html(_public_origin()),
        headers={"Cache-Control": "public, max-age=900"},
    )


@app.get("/tenders.md", include_in_schema=False)
async def tenders_index_md() -> PlainTextResponse:
    """Markdown index of live trade-specific Canadian government contract feeds."""
    return PlainTextResponse(
        trade_pages.render_trades_index_md(_public_origin()),
        media_type="text/markdown; charset=utf-8",
        headers={"Cache-Control": "public, max-age=900"},
    )


@app.get("/tenders/{slug}.md", include_in_schema=False)
async def tenders_trade_md(slug: str) -> PlainTextResponse:
    """Markdown feed of live open tenders and warm historical awards for one trade."""
    vertical = trade_pages.get_trade_vertical(slug)
    if not vertical:
        raise HTTPException(status_code=404, detail="Unknown trade category")
    snapshot = await trade_pages.fetch_trade_snapshot(vertical, search_fn=call_tool_text_and_structured)
    return PlainTextResponse(
        trade_pages.render_trade_detail_md(vertical, snapshot, _public_origin()),
        media_type="text/markdown; charset=utf-8",
        headers={"Cache-Control": "public, max-age=900"},
    )


@app.get("/tenders/{slug}", include_in_schema=False)
async def tenders_trade_html(slug: str) -> HTMLResponse:
    """Live, crawlable HTML page of open tenders and warm historical awards for one trade."""
    vertical = trade_pages.get_trade_vertical(slug)
    if not vertical:
        raise HTTPException(status_code=404, detail="Unknown trade category")
    snapshot = await trade_pages.fetch_trade_snapshot(vertical, search_fn=call_tool_text_and_structured)
    return HTMLResponse(
        trade_pages.render_trade_detail_html(vertical, snapshot, _public_origin()),
        headers={"Cache-Control": "public, max-age=900"},
    )


@app.post("/stripe/webhook", tags=["billing"], include_in_schema=False)
async def stripe_webhook(request: Request) -> JSONResponse:
    """Stripe webhook: provisions subscribers and revokes cancelled ones.

    Verifies the ``Stripe-Signature`` header against
    ``STRIPE_WEBHOOK_SECRET`` before touching anything. Handles
    ``checkout.session.completed`` (issue key, upsert Supabase row, mirror
    key into Stripe customer metadata) and ``customer.subscription.deleted``
    (revoke). All other events are acknowledged and ignored.
    """
    payload = await request.body()
    try:
        # Provisioning does several blocking Supabase/Stripe round-trips.
        result = await asyncio.to_thread(
            process_webhook_event, payload, request.headers.get("stripe-signature")
        )
    except WebhookError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
    if result.get("provisioned"):
        if result.get("kind") == "bid_pack":
            telemetry.capture(
                "bid_pack_purchased",
                properties={
                    "plan": result.get("plan", "pack_1"),
                    "credits": result.get("credits_added", 0),
                    **telemetry.WEBHOOK_CALLER,
                },
            )
        else:
            telemetry.capture("subscription_started", properties={"plan": "pro", **telemetry.WEBHOOK_CALLER})
    elif result.get("revoked"):
        telemetry.capture("subscription_cancelled", properties={"plan": "pro", **telemetry.WEBHOOK_CALLER})
    return JSONResponse(result)


@app.get("/tools", tags=["system"])
async def tools() -> dict[str, Any]:
    """List MCP-compatible tools and JSON schemas."""
    return {"tools": [serialize_tool(tool) for tool in get_mcp_tools()]}


def _auth(request: Request) -> str | None:
    return request.headers.get("authorization")


@app.post("/tools/{tool_name}", tags=["tools"])
async def generic_tool(
    tool_name: str,
    request: Request,
    arguments: dict[str, Any] | None = Body(default=None),
) -> dict[str, Any]:
    """Call any procurement tool by MCP tool name."""
    return await run_tool(tool_name, arguments, _auth(request), _rest_caller(request))


@app.post("/search", tags=["procurement"])
async def search(request: Request, arguments: dict[str, Any] | None = Body(default=None)) -> dict[str, Any]:
    """Search CanadaBuys and Alberta Purchasing Connection together."""
    return await run_tool("search_opportunities", arguments, _auth(request), _rest_caller(request))


@app.get("/details/{reference}", tags=["procurement"])
async def details(reference: str, request: Request) -> dict[str, Any]:
    """Get details for a CanadaBuys or Alberta APC opportunity."""
    return await run_tool("get_opportunity_details", {"reference": reference}, _auth(request), _rest_caller(request))


@app.post("/deadlines", tags=["procurement"])
async def deadlines(request: Request, arguments: dict[str, Any] | None = Body(default=None)) -> dict[str, Any]:
    """List federal and Alberta opportunities closing soon."""
    return await run_tool("list_deadlines", arguments, _auth(request), _rest_caller(request))


@app.post("/matches", tags=["procurement"])
async def matches(request: Request, arguments: dict[str, Any] | None = Body(default=None)) -> dict[str, Any]:
    """Rank opportunities against the saved business profile."""
    return await run_tool("find_matching_opportunities", arguments, _auth(request), _rest_caller(request))


@app.post("/brief", tags=["procurement"])
async def brief(request: Request, arguments: dict[str, Any] | None = Body(default=None)) -> dict[str, Any]:
    """Generate the daily bid brief."""
    return await run_tool("daily_bid_brief", arguments, _auth(request), _rest_caller(request))


@app.post("/industrial-programs", tags=["procurement"])
async def industrial_programs(request: Request, arguments: dict[str, Any] | None = Body(default=None)) -> dict[str, Any]:
    """Match a business to the read-only industrial and tariff support catalog."""
    return await run_tool("match_industrial_support_programs", arguments, _auth(request), _rest_caller(request))


@app.post("/awards/history", tags=["analysis"])
async def awards_history(request: Request, arguments: dict[str, Any] | None = Body(default=None)) -> dict[str, Any]:
    """Look up historical contract awards, past winners, award values, and incumbent signals."""
    return await run_tool("get_buyer_award_history", arguments, _auth(request), _rest_caller(request))


@app.post("/bid-room/process", tags=["bid-room"])
async def bid_room_process(request: Request, arguments: dict[str, Any] | None = Body(default=None)) -> dict[str, Any]:
    """Process a bid room in E2B and analyze it with Cohere inside the sandbox.

    Pro-gated: requires a valid subscriber Bearer key when the gate is on.
    """
    try:
        record = await asyncio.to_thread(check_tool_access, "process_bid_room", _auth(request))
    except GateError as exc:
        headers = {}
        if exc.status_code == 401:
            headers["WWW-Authenticate"] = oauth.www_authenticate_challenge()
        raise HTTPException(status_code=exc.status_code, detail=str(exc), headers=headers) from exc

    token = storage.set_tenant(tenant_id_for(record)) if record else None
    record_token = storage.set_tenant_record(record) if record else None
    try:
        result = await process_bid_room_artifact_bounded(arguments or {})
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    finally:
        if record_token is not None:
            storage.reset_tenant_record(record_token)
        if token is not None:
            storage.reset_tenant(token)
    await asyncio.to_thread(
        consume_pro_credit_if_needed,
        "process_bid_room",
        record,
        text=str(result.get("markdown") or "ok"),
        structured=result if isinstance(result, dict) else None,
    )
    return result


@app.post("/bid-room/classify", tags=["bid-room"])
async def bid_room_classify(request: Request, arguments: dict[str, Any] | None = Body(default=None)) -> dict[str, Any]:
    """List the bidder requirements in a tender package (TypeSafe Jev classification).

    Pro-gated like ``/bid-room/process``. Returns the artifact envelope, or the private
    upload link for an APC reference called without ``upload_token``.
    """
    try:
        record = await asyncio.to_thread(check_tool_access, "classify_tender", _auth(request))
    except GateError as exc:
        headers = {}
        if exc.status_code == 401:
            headers["WWW-Authenticate"] = oauth.www_authenticate_challenge()
        raise HTTPException(status_code=exc.status_code, detail=str(exc), headers=headers) from exc

    token = storage.set_tenant(tenant_id_for(record)) if record else None
    record_token = storage.set_tenant_record(record) if record else None
    try:
        result = await classify_tender_artifact_bounded(arguments or {})
    except ClassifierNotConfigured as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    finally:
        if record_token is not None:
            storage.reset_tenant_record(record_token)
        if token is not None:
            storage.reset_tenant(token)
    await asyncio.to_thread(
        consume_pro_credit_if_needed,
        "classify_tender",
        record,
        text=str(result.get("markdown") or "ok"),
        structured=result if isinstance(result, dict) else None,
    )
    return result


@app.post("/profile", tags=["profile"])
async def set_profile(request: Request, arguments: dict[str, Any] | None = Body(default=None)) -> dict[str, Any]:
    """Set the business profile used for opportunity matching."""
    return await run_tool("set_business_profile", arguments, _auth(request), _rest_caller(request))


@app.get("/profile", tags=["profile"])
async def get_profile(request: Request) -> dict[str, Any]:
    """Return the saved business profile."""
    return await run_tool("get_my_profile", {}, _auth(request), _rest_caller(request))


@app.post("/cohere/analyze", tags=["analysis"])
async def cohere_analyze(request: Request, arguments: dict[str, Any] | None = Body(default=None)) -> dict[str, Any]:
    """Analyze a CanadaBuys tender with Cohere Command A+ when configured."""
    return await run_tool("analyze_contract_with_cohere", arguments, _auth(request), _rest_caller(request))


# ---------------------------------------------------------------------------
# Browser-facing errors and /docs request examples.
# ---------------------------------------------------------------------------

_HTML_ERROR_COPY = {
    400: ("This link is not complete", "Something in this address is missing or wrong."),
    401: ("Sign-in happens in your AI app", "You do not need to sign in on this website. Your AI app asks you to sign in when you use a Pro feature."),
    403: ("This page is not available", "You do not have access to this page."),
    404: ("Page not found", "We could not find that page. It may have moved, or the address may have a typo."),
    410: ("This link has expired", "This link is no longer valid. Start again from your AI app."),
}


@app.exception_handler(StarletteHTTPException)
async def html_friendly_http_errors(request: Request, exc: StarletteHTTPException):
    """People navigating in a browser get a readable page; API clients keep JSON."""
    if _wants_html(request) and exc.status_code in _HTML_ERROR_COPY:
        heading, message = _HTML_ERROR_COPY[exc.status_code]
        detail = exc.detail if isinstance(exc.detail, str) and exc.status_code != 404 else ""
        if exc.status_code == 401:
            detail = ""
        return HTMLResponse(
            web_pages.message_page(heading, heading, message, status_hint=detail),
            status_code=exc.status_code,
            headers=getattr(exc, "headers", None),
        )
    from fastapi.exception_handlers import http_exception_handler

    return await http_exception_handler(request, exc)


_EXAMPLE_PROFILE = {"description": "Concrete and excavation contractor", "location": "Calgary, Alberta"}
_DOCS_EXAMPLES = {
    "/search": ("search_opportunities", {"keywords": "concrete", "source": "all", "limit": 10}),
    "/deadlines": ("list_deadlines", {"days": 14, "source": "alberta", "limit": 10}),
    "/matches": ("find_matching_opportunities", {"profile": _EXAMPLE_PROFILE, "days": 60, "limit": 10}),
    "/brief": ("daily_bid_brief", {"profile": _EXAMPLE_PROFILE, "days": 14}),
    "/industrial-programs": (
        "match_industrial_support_programs",
        {"description": "Steel fabrication and welding", "location": "Edmonton, Alberta"},
    ),
    "/awards/history": (
        "get_buyer_award_history",
        {"buyer": "Alberta Transportation", "keywords": "bridge concrete", "limit": 10},
    ),
    "/victory-garden": (
        "victory_garden_brief",
        {
            "website_url": "https://example.ca",
            "description": "5-axis CNC oilfield machine shop and CWB welding bays in Red Deer, Alberta",
            "source": "all",
            "limit": 6,
        },
    ),
    "/profile": ("set_business_profile", {"company_name": "Example Concrete Ltd", **_EXAMPLE_PROFILE}),
}


def _openapi_with_examples() -> dict[str, Any]:
    """Show each REST body's real fields and a working example in /docs."""
    if app.openapi_schema:
        return app.openapi_schema
    from fastapi.openapi.utils import get_openapi

    schema = get_openapi(title=app.title, version=app.version, description=app.description,
                         routes=app.routes, tags=app.openapi_tags)
    for path, (tool_name, example) in _DOCS_EXAMPLES.items():
        operation = schema.get("paths", {}).get(path, {}).get("post")
        tool_schema = _tool_schema(tool_name)
        if not operation or not tool_schema:
            continue
        body_schema = dict(tool_schema)
        operation["requestBody"] = {
            "required": False,
            "content": {"application/json": {"schema": body_schema, "example": example}},
        }
    app.openapi_schema = schema
    return schema


app.openapi = _openapi_with_examples  # type: ignore[method-assign]


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="0.0.0.0", port=8000)

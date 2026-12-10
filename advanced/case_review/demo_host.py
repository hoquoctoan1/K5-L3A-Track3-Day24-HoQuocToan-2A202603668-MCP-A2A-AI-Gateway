"""Host MCP Apps tối giản để demo màn hình duyệt (thay cho ext-apps/examples/basic-host).

Chạy:  python -m advanced.case_review.demo_host --port 8003   rồi mở http://127.0.0.1:8003
Host là một MCP client (in-process) của server case-review: lấy danh sách case bằng
list_cases, gọi review_case, đọc resource ui://..., nhúng HTML vào iframe sandbox và nói
chuyện với iframe bằng JSON-RPC qua postMessage (logic phía trình duyệt nằm trong host.html).
"""

from __future__ import annotations

import argparse
import contextlib
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

from mcp import Client
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse
from starlette.routing import Route

from .server import build_server

HOST_HTML_PATH = Path(__file__).with_name("host.html")


# ---------------------------------------------------------------------------
# Tác dụng: Đổi kết quả MCP (pydantic) sang JSON camelCase như trên dây.
# Đầu vào: model (pydantic BaseModel của mcp.types).
# Đầu ra: dict JSON.
# ---------------------------------------------------------------------------
def _wire(model: Any) -> dict[str, Any]:
    return model.model_dump(mode="json", by_alias=True, exclude_none=True)


# ---------------------------------------------------------------------------
# Tác dụng: Kiểm quyền gọi tool theo _meta.ui.visibility: tool chỉ-app
#   (visibility=["app"]) chỉ cho iframe gọi; model không gọi được.
# Đầu vào: meta (_meta của tool), caller ("app" | "model").
# Đầu ra: True nếu được phép.
# ---------------------------------------------------------------------------
def allowed(meta: dict[str, Any] | None, caller: str) -> bool:
    visibility = ((meta or {}).get("ui") or {}).get("visibility") or ["model", "app"]
    return caller in visibility


# ---------------------------------------------------------------------------
# Tác dụng: Tạo ứng dụng web của host: trang host.html + API nội bộ để trang
#   gọi MCP (list tools, đọc resource, gọi tool có kiểm visibility).
# Đầu vào: root (thư mục gốc repo cho server case-review).
# Đầu ra: Starlette app.
# ---------------------------------------------------------------------------
def build_host(root: Path) -> Starlette:
    server = build_server(root)
    state: dict[str, Any] = {}

    # -----------------------------------------------------------------------
    # Tác dụng: Mở một phiên MCP client in-process suốt vòng đời app.
    # Đầu vào: app. Đầu ra: async context (yield khi đã kết nối).
    # -----------------------------------------------------------------------
    @contextlib.asynccontextmanager
    async def lifespan(app: Starlette) -> AsyncIterator[None]:
        async with Client(server) as client:
            state["client"] = client
            state["tools"] = {t.name: t for t in (await client.list_tools()).tools}
            yield

    # -----------------------------------------------------------------------
    # Tác dụng: Trả trang host.
    # Đầu vào: request. Đầu ra: HTMLResponse.
    # -----------------------------------------------------------------------
    async def index(request: Request) -> HTMLResponse:
        return HTMLResponse(HOST_HTML_PATH.read_text(encoding="utf-8"))

    # -----------------------------------------------------------------------
    # Tác dụng: Đọc resource ui:// mà tool trỏ tới.
    # Đầu vào: query ?uri=. Đầu ra: JSON {uri, mimeType, text}.
    # -----------------------------------------------------------------------
    async def resource(request: Request) -> JSONResponse:
        result = await state["client"].read_resource(request.query_params["uri"])
        content = result.contents[0]
        return JSONResponse({"uri": str(content.uri), "mimeType": content.mime_type,
                             "text": content.text})

    # -----------------------------------------------------------------------
    # Tác dụng: Liệt kê tool kèm _meta (để trang biết resourceUri).
    # Đầu vào: request. Đầu ra: JSON {tools: [...]}.
    # -----------------------------------------------------------------------
    async def tools(request: Request) -> JSONResponse:
        return JSONResponse({"tools": [_wire(t) for t in state["tools"].values()]})

    # -----------------------------------------------------------------------
    # Tác dụng: Gọi tool MCP thay cho model hoặc cho iframe, có kiểm visibility.
    # Đầu vào: JSON {name, arguments, caller}. Đầu ra: JSON CallToolResult,
    #   hoặc 403 nếu caller không được phép gọi tool đó.
    # -----------------------------------------------------------------------
    async def call(request: Request) -> JSONResponse:
        body = await request.json()
        tool = state["tools"].get(body.get("name"))
        caller = body.get("caller", "model")
        if tool is None or not allowed(tool.meta, caller):
            return JSONResponse({"error": f"{caller} may not call {body.get('name')}"},
                                status_code=403)
        result = await state["client"].call_tool(tool.name, body.get("arguments") or {})
        return JSONResponse(_wire(result))

    return Starlette(routes=[Route("/", index), Route("/api/resource", resource),
                             Route("/api/tools", tools),
                             Route("/api/call", call, methods=["POST"])],
                     lifespan=lifespan)


# ---------------------------------------------------------------------------
# Tác dụng: Chạy host demo bằng uvicorn.
# Đầu vào: --root, --host, --port. Đầu ra: không trả về.
# ---------------------------------------------------------------------------
def main() -> None:
    import uvicorn

    parser = argparse.ArgumentParser(description="Minimal MCP Apps host for case-review")
    parser.add_argument("--root", default=".")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8003)
    args = parser.parse_args()
    print(f"Demo host: http://{args.host}:{args.port}")
    uvicorn.run(build_host(Path(args.root)), host=args.host, port=args.port, log_level="warning")


if __name__ == "__main__":
    main()

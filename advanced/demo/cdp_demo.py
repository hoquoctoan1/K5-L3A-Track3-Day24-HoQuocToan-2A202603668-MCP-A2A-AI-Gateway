"""Quay demo bài nâng cao bằng trình duyệt headless (Edge/Chrome) qua Chrome DevTools Protocol.

Không cần thư viện ngoài: tự nói WebSocket tối giản với DevTools. Kịch bản:
  - MCP Apps (demo host :8003): duyệt 3 case, bấm "Đánh dấu case" trong iframe cho 1 case.
  - AG-UI (:8010): điều tra 1 case (mock-server --fault-rate 0.05) rồi hỏi 3 câu chat.
Ảnh lưu vào advanced/screenshots/.

Chạy (khi mock-server, demo host và app AG-UI đang chạy):
    python advanced/demo/cdp_demo.py --browser "C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe"
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import socket
import struct
import subprocess
import tempfile
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

OUT = Path(__file__).resolve().parents[1] / "screenshots"


# ---------------------------------------------------------------------------
# Tác dụng: Client WebSocket tối giản (RFC 6455) đủ cho DevTools Protocol.
# Đầu vào (khởi tạo): url ws://host:port/path.
# Đầu ra: object có send_json() / recv_json().
# ---------------------------------------------------------------------------
class MiniWebSocket:
    def __init__(self, url: str) -> None:
        parsed = urllib.parse.urlparse(url)
        self.sock = socket.create_connection((parsed.hostname, parsed.port), timeout=60)
        key = base64.b64encode(os.urandom(16)).decode()
        handshake = (f"GET {parsed.path} HTTP/1.1\r\nHost: {parsed.hostname}:{parsed.port}\r\n"
                     f"Upgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Key: {key}\r\n"
                     f"Sec-WebSocket-Version: 13\r\n\r\n")
        self.sock.sendall(handshake.encode())
        response = b""
        while b"\r\n\r\n" not in response:
            response += self.sock.recv(4096)
        if b" 101 " not in response.split(b"\r\n", 1)[0]:
            raise ConnectionError(response.decode(errors="replace"))
        self.buffer = response.split(b"\r\n\r\n", 1)[1]

    # -----------------------------------------------------------------------
    # Tác dụng: Đọc đúng n byte từ socket (dùng buffer còn dư).
    # Đầu vào: n. Đầu ra: bytes.
    # -----------------------------------------------------------------------
    def _read(self, n: int) -> bytes:
        while len(self.buffer) < n:
            chunk = self.sock.recv(1 << 20)
            if not chunk:
                raise ConnectionError("socket closed")
            self.buffer += chunk
        data, self.buffer = self.buffer[:n], self.buffer[n:]
        return data

    # -----------------------------------------------------------------------
    # Tác dụng: Gửi một frame text (client phải mask).
    # Đầu vào: obj (JSON). Đầu ra: không có.
    # -----------------------------------------------------------------------
    def send_json(self, obj: Any) -> None:
        payload = json.dumps(obj).encode()
        header = bytearray([0x81])
        if len(payload) < 126:
            header.append(0x80 | len(payload))
        elif len(payload) < 65536:
            header += bytes([0x80 | 126]) + struct.pack(">H", len(payload))
        else:
            header += bytes([0x80 | 127]) + struct.pack(">Q", len(payload))
        mask = os.urandom(4)
        self.sock.sendall(bytes(header) + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(payload)))

    # -----------------------------------------------------------------------
    # Tác dụng: Nhận một message JSON (ghép frame phân mảnh).
    # Đầu vào: không có. Đầu ra: object JSON.
    # -----------------------------------------------------------------------
    def recv_json(self) -> Any:
        message = b""
        while True:
            b1, b2 = self._read(2)
            length = b2 & 0x7F
            if length == 126:
                length = struct.unpack(">H", self._read(2))[0]
            elif length == 127:
                length = struct.unpack(">Q", self._read(8))[0]
            message += self._read(length)
            if b1 & 0x80:
                return json.loads(message)


# ---------------------------------------------------------------------------
# Tác dụng: Phiên DevTools với một tab: gửi lệnh, chờ điều kiện, chụp ảnh,
#   thao tác trong iframe.
# Đầu vào (khởi tạo): ws_url của tab.
# Đầu ra: object CDP.
# ---------------------------------------------------------------------------
class CDP:
    def __init__(self, ws_url: str) -> None:
        self.ws = MiniWebSocket(ws_url)
        self.next_id = 0

    # -----------------------------------------------------------------------
    # Tác dụng: Gửi lệnh CDP và chờ kết quả cùng id (bỏ qua event).
    # Đầu vào: method, **params. Đầu ra: dict result; raise nếu lỗi.
    # -----------------------------------------------------------------------
    def call(self, method: str, **params: Any) -> dict[str, Any]:
        self.next_id += 1
        self.ws.send_json({"id": self.next_id, "method": method, "params": params})
        while True:
            msg = self.ws.recv_json()
            if msg.get("id") == self.next_id:
                if "error" in msg:
                    raise RuntimeError(f"{method}: {msg['error']}")
                return msg.get("result", {})

    # -----------------------------------------------------------------------
    # Tác dụng: Chạy biểu thức JS (trong trang hoặc context cho trước).
    # Đầu vào: expr, context_id. Đầu ra: giá trị trả về.
    # -----------------------------------------------------------------------
    def eval(self, expr: str, context_id: int | None = None) -> Any:
        params: dict[str, Any] = {"expression": expr, "returnByValue": True, "awaitPromise": True}
        if context_id is not None:
            params["contextId"] = context_id
        return self.call("Runtime.evaluate", **params).get("result", {}).get("value")

    # -----------------------------------------------------------------------
    # Tác dụng: Chờ tới khi biểu thức JS trả truthy.
    # Đầu vào: expr, timeout (giây), context_id. Đầu ra: giá trị; raise khi hết giờ.
    # -----------------------------------------------------------------------
    def wait(self, expr: str, timeout: float = 60, context_id: int | None = None) -> Any:
        end = time.time() + timeout
        while time.time() < end:
            value = self.eval(expr, context_id)
            if value:
                return value
            time.sleep(0.3)
        raise TimeoutError(expr)

    # -----------------------------------------------------------------------
    # Tác dụng: Mở URL và chờ tải xong.
    # Đầu vào: url. Đầu ra: không có.
    # -----------------------------------------------------------------------
    def goto(self, url: str) -> None:
        self.call("Page.navigate", url=url)
        self.wait("document.readyState === 'complete'")

    # -----------------------------------------------------------------------
    # Tác dụng: Chụp toàn trang thành PNG.
    # Đầu vào: path. Đầu ra: không có.
    # -----------------------------------------------------------------------
    def shot(self, path: Path) -> None:
        data = self.call("Page.captureScreenshot", format="png")["data"]
        path.write_bytes(base64.b64decode(data))
        print("saved", path.name)

    # -----------------------------------------------------------------------
    # Tác dụng: Lấy execution context trong iframe con đầu tiên (isolated
    #   world: dùng chung DOM với app, sự kiện click chạy listener của app).
    # Đầu vào: không có. Đầu ra: contextId.
    # -----------------------------------------------------------------------
    def iframe_context(self) -> int:
        tree = self.call("Page.getFrameTree")["frameTree"]
        frame_id = tree["childFrames"][0]["frame"]["id"]
        return self.call("Page.createIsolatedWorld", frameId=frame_id,
                         worldName="demo")["executionContextId"]


# ---------------------------------------------------------------------------
# Tác dụng: Demo MCP Apps: duyệt 3 case trong demo host, đánh dấu 1 case
#   bằng nút trong UI (iframe), chụp ảnh từng bước.
# Đầu vào: cdp, base (URL host). Đầu ra: không có.
# ---------------------------------------------------------------------------
def demo_mcp_apps(cdp: CDP, base: str) -> None:
    for case_id in ("L3A_MOCK_007", "L3A_MOCK_021", "L3A_MOCK_022"):
        cdp.goto(f"{base}/?case={case_id}")
        cdp.wait("document.getElementById('hint').textContent.includes('mcp-app')")
        time.sleep(0.5)
        ctx = cdp.iframe_context()
        cdp.wait(f"document.getElementById('title').textContent.includes('{case_id}')", context_id=ctx)
        time.sleep(0.5)
        if case_id == "L3A_MOCK_022":
            cdp.eval("document.getElementById('reason').value = 'REFUND_AMOUNT_DOUBT';"
                     "document.getElementById('flag').click(); true", ctx)
            cdp.wait("document.getElementById('status').textContent.includes('REFUND_AMOUNT_DOUBT')",
                     context_id=ctx)
            cdp.wait("document.body.textContent.includes('đã đánh dấu')")
            time.sleep(0.5)
            cdp.shot(OUT / f"mcp_apps_{case_id}.png")
            # cuộn tới khung "Duyệt" trong iframe để thấy cờ vừa ghi
            cdp.eval("document.querySelector('section').scrollTop = 1e6; true")
            time.sleep(0.5)
            cdp.shot(OUT / f"mcp_apps_{case_id}_flagged.png")
            continue
        cdp.shot(OUT / f"mcp_apps_{case_id}.png")


# ---------------------------------------------------------------------------
# Tác dụng: Demo AG-UI: điều tra lần lượt các case tới khi thấy ít nhất một
#   tool call bị retry (fault-rate 0.05 là ngẫu nhiên) mà vẫn xong, rồi hỏi 3
#   câu chat; chụp ảnh.
# Đầu vào: cdp, base (URL app), cases (danh sách case thử). Đầu ra: không có.
# ---------------------------------------------------------------------------
def demo_agui(cdp: CDP, base: str, cases: list[str]) -> None:
    ask = "|".join(["Hoàn bao nhiêu?", "Ai chịu trách nhiệm?", "Bằng chứng nào?"])
    for case_id in cases:
        cdp.goto(f"{base}/?case={case_id}&ask={urllib.parse.quote(ask)}")
        cdp.wait("['done','error'].includes(document.getElementById('badge').textContent)", 120)
        cdp.wait("document.querySelectorAll('.msg.assistant').length >= 4", 60)
        retried = cdp.eval("document.querySelectorAll('.retry').length")
        print(case_id, "retries shown:", retried)
        if retried:
            time.sleep(0.5)
            cdp.shot(OUT / f"agui_{case_id}_retry.png")
            return
    cdp.shot(OUT / f"agui_{cases[-1]}.png")


# ---------------------------------------------------------------------------
# Tác dụng: Mở trình duyệt headless với cổng DevTools, chạy hai demo.
# Đầu vào: --browser, --host-url, --agui-url. Đầu ra: ảnh trong screenshots/.
# ---------------------------------------------------------------------------
def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--browser", required=True)
    parser.add_argument("--host-url", default="http://127.0.0.1:8003")
    parser.add_argument("--agui-url", default="http://127.0.0.1:8010")
    parser.add_argument("--only", choices=["apps", "agui"], default=None)
    args = parser.parse_args()
    OUT.mkdir(exist_ok=True)
    port = 9333
    profile = tempfile.mkdtemp(prefix="cdp_demo_")
    browser = subprocess.Popen([args.browser, "--headless=new", "--disable-gpu",
                                f"--remote-debugging-port={port}", f"--user-data-dir={profile}",
                                "--window-size=1440,1000", "--hide-scrollbars",
                                # giữ iframe sandbox trong cùng tiến trình để DevTools thấy frame con
                                "--disable-site-isolation-trials",
                                "--disable-features=IsolateOrigins,site-per-process,IsolateSandboxedIframes",
                                "about:blank"])
    try:
        for _ in range(60):
            try:
                pages = json.loads(urllib.request.urlopen(f"http://127.0.0.1:{port}/json/list").read())
                page = next(p for p in pages if p["type"] == "page")
                break
            except Exception:
                time.sleep(0.5)
        cdp = CDP(page["webSocketDebuggerUrl"])
        cdp.call("Page.enable")
        cdp.call("Emulation.setDeviceMetricsOverride", width=1440, height=1000,
                 deviceScaleFactor=1, mobile=False)
        if args.only in (None, "apps"):
            demo_mcp_apps(cdp, args.host_url)
        if args.only in (None, "agui"):
            demo_agui(cdp, args.agui_url, [f"L3A_MOCK_{i:03d}" for i in
                                           (22, 21, 2, 13, 6, 46, 92, 94, 63, 47, 4, 8, 29)])
    finally:
        browser.terminate()


if __name__ == "__main__":
    main()

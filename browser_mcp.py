# -*- coding: utf-8 -*-
"""browser-backend-mcp：stdio MCP 外壳，转发到本机 12000 端口的 CDP 后端。

- 后端 stdout/stderr 重定向到同目录 backend.log（不阻塞、不污染 MCP 协议流）
- 启动时探测 12000：已被占用则复用，否则拉起 backend_service.py
- 调用失败（后端不在）会自动拉起后端并重试一次
- 所有自身输出走 stderr，stdout 只走 MCP JSON-RPC
"""
import json
import os
import socket
import subprocess
import sys
import threading
import time

from fastmcp import FastMCP

# =========配置=========
HERE = os.path.dirname(os.path.abspath(__file__))
BACKEND_SCRIPT = os.path.join(HERE, "backend_service.py")
PYTHON_EXE = sys.executable or r"D:\Python312\python.exe"
HOST = "127.0.0.1"
PORT = 12000
BACKEND_LOG = os.path.join(HERE, "backend.log")
CALL_TIMEOUT = 60   # 秒：大页面 outerHTML + lxml 解析可能较慢

backend_proc: subprocess.Popen | None = None

# MCP服务实例
server = FastMCP("browser-backend-mcp")


# ---------- 父进程守护：DSH/MCP宿主退出则本进程退出 ----------
def _watch_parent(ppid: int) -> None:
    while True:
        time.sleep(3)
        try:
            cur = os.getppid()
        except Exception:
            cur = 0
        if cur != ppid:
            os._exit(0)

threading.Thread(target=_watch_parent, args=(os.getppid(),), daemon=True).start()


def port_open(timeout: float = 0.3) -> bool:
    try:
        with socket.create_connection((HOST, PORT), timeout=timeout):
            return True
    except OSError:
        return False


def wait_port_ready(timeout: float = 15) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if port_open():
            return True
        time.sleep(0.25)
    return False


def _log_tail(lines: int = 12) -> str:
    try:
        with open(BACKEND_LOG, encoding="utf-8", errors="replace") as f:
            return "".join(f.readlines()[-lines:])
    except OSError:
        return ""


def start_backend() -> str:
    """确保 12000 端口有可用后端：已监听则复用，否则拉起新进程。"""
    global backend_proc
    if port_open():
        return "reuse running backend"
    try:
        log_f = open(BACKEND_LOG, "w", encoding="utf-8", errors="replace")
    except OSError:
        log_f = open(os.devnull, "w", encoding="utf-8")
    try:
        backend_proc = subprocess.Popen(
            [PYTHON_EXE, BACKEND_SCRIPT],
            stdout=log_f,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            env={**os.environ, "PYTHONUNBUFFERED": "1"},
        )
    finally:
        log_f.close()
    if wait_port_ready():
        return f"backend started (pid {backend_proc.pid})"
    return f"backend failed to start; see {BACKEND_LOG}\n{_log_tail()}"


def _call_backend(payload: dict, timeout: float) -> dict:
    """短连接：每次调用新建 socket，按换行读一条响应。"""
    buf = b""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(timeout)
        s.connect((HOST, PORT))
        s.sendall((json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8"))
        while True:
            chunk = s.recv(65536)
            if not chunk:
                break
            buf += chunk
            if b"\n" in buf:
                line, _ = buf.split(b"\n", 1)
                return json.loads(line.decode("utf-8"))
    raise ConnectionError("backend closed connection without response")


@server.tool()
def browser_call(cmd: str, params: dict | None = None) -> str:
    """调用浏览器后端（本机 12000 端口 socket，短连接）。

    Chrome 未开 9222 调试端口时，后端会自动启动独立 profile 的 Chrome
    （chrom_con/chrome-debug-profile），无需手动开浏览器。

    常用流程：
    1. get_browser_dom 取页面快照（返回 yaml 树，元素形如 `div [ref=a3]`）
    2. dom_action 用 ref 点击/操作元素
    3. 页面变化后重新 get_browser_dom 再取新 ref（旧 ref 会失效）

    可用 cmd（参数放 params）：
    - ping: 连通性测试 -> {"msg":"pong"}
    - connect_chrome: 手动连接/重连（params {"force":true} 强制重建；一般自动连）
    - list_tabs: 标签页列表 [{tab_id,title,url,active}]
    - new_tab: {"url":"https://..."} 新建并切换标签页
    - switch_tab: {"tab_id":"..."} 切换标签页
    - close_tab: {"tab_id":"..."} 关闭标签页
    - get_browser_dom: 当前页 DOM 快照（含 url/title 头），缓存最多 2 份
    - use_snapshot: {"index":0} 切换生效快照（0=最新，1=次新）
    - get_ref: {"ref":"a3"} 查 ref 对应 xpath
    - get_ref_map: 当前快照全部 ref->xpath 映射
    - dom_action: {"ref":"a3"} JS 点击；{"ref":"a3","native":true} 真实鼠标点击
      （悬停/按下生效的按钮用 native）；{"selector":"#id"} 按 CSS 选择器操作
    - eval_js: {"js":"1+1"} 当前页执行 JS -> {"value":2}；异步加 {"awaitPromise":true}
    - html_to_snap: {"html":"<div>..."} HTML 转快照（无浏览器也能用）

    Args:
        cmd: 上面列表中的命令
        params: 该命令的参数字典
    """
    payload = dict(params or {})
    payload["cmd"] = cmd          # cmd 以本参数为准，不被 params 覆盖
    try:
        resp = _call_backend(payload, CALL_TIMEOUT)
    except socket.timeout:
        resp = {"error": f"backend timeout (> {CALL_TIMEOUT}s); 页面可能过大或卡住, see {BACKEND_LOG}"}
    except OSError as e:
        # 后端不在（崩溃/被清理）-> 自动拉起后重试一次
        msg = start_backend()
        print(f"[browser-mcp] backend reconnect: {msg}", file=sys.stderr, flush=True)
        try:
            resp = _call_backend(payload, CALL_TIMEOUT)
        except Exception as e2:
            resp = {
                "error": f"backend unreachable ({e}); retry failed ({e2})",
                "backend": msg,
                "log_tail": _log_tail(),
            }
    except Exception as e:
        resp = {"error": f"{type(e).__name__}: {e}", "log_tail": _log_tail()}
    return json.dumps(resp, ensure_ascii=False, indent=2)


def main():
    print(f"[browser-mcp] {start_backend()}", file=sys.stderr, flush=True)
    server.run(show_banner=False)


if __name__ == "__main__":
    try:
        main()
    finally:
        if backend_proc is not None and backend_proc.poll() is None:
            backend_proc.terminate()
            try:
                backend_proc.wait(timeout=5)
            except Exception:
                backend_proc.kill()

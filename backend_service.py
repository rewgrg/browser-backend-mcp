# -*- coding: utf-8 -*-
"""Chrome CDP 后端服务：监听 127.0.0.1:12000，短连接换行分隔 JSON 协议。

由 browser_mcp.py 拉起；父进程退出后本进程自动退出（防孤儿占端口）。
stdout/stderr 由 browser_mcp.py 重定向到同目录 backend.log。
"""
import os
import time
import json
import socket
import subprocess
import threading
import traceback
from collections import deque

import requests
import pychrome
from lxml.html import fromstring

# ---------- 父进程守护：browser_mcp 退出后自动退出 ----------
def _watch_parent(ppid: int) -> None:
    if ppid <= 0:
        return
    while True:
        time.sleep(3)
        try:
            cur = os.getppid()
        except Exception:
            cur = 0
        if cur != ppid:
            os._exit(0)

threading.Thread(target=_watch_parent, args=(os.getppid(),), daemon=True).start()


ALPHABET = "0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ"
BASE = len(ALPHABET)
MAX_AGENT_SNAPSHOT = 2
CHROME_DEBUG_PORT = 9222
HOST = "127.0.0.1"
PORT = 12000

# ---------- 快照参数 ----------
MAX_TEXT_LEN = 140          # 单个文本节点最大长度
MAX_ATTR_LEN = 60           # 单个属性值最大长度
MAX_NODES = 1500            # 单次快照最多输出节点数，超出截断
# 整棵子树直接丢弃：样式、脚本、外链、元信息、图标 svg、模板
SKIP_TAGS = {
    "style", "script", "link", "meta", "noscript", "head",
    "base", "template", "svg", "path", "iframe",
}
# 保留节点但丢弃其文本（百度会把整段 CSS 塞进 textarea 里）
HIDE_TEXT_TAGS = {"textarea", "option"}
ATTR_KEEP = ("id", "class", "href", "src", "alt", "title",
             "placeholder", "name", "type", "aria-label")


def int_to_ref(n: int):
    high = n // BASE
    low = n % BASE
    return ALPHABET[high] + ALPHABET[low]


def _short(value, limit):
    text = " ".join(str(value).split())
    return text if len(text) <= limit else text[: limit - 1] + "\u2026"


def dom_xpath(xpath: str) -> str:
    """把 rootwrap 包裹层的 xpath 映射回真实页面。"""
    for prefix in ("/html/body/rootwrap", "/rootwrap"):
        if xpath.startswith(prefix):
            return "/html/body" + xpath[len(prefix):]
    return xpath


def build_snapshot(html: str):
    """把 HTML 转成紧凑的结构快照（去掉所有样式/脚本，文本截断）。"""
    counter = 1
    ref_map = {}
    node_count = 0
    truncated = False
    lines = []

    def render(elem, indent):
        nonlocal counter, node_count, truncated
        if node_count >= MAX_NODES:
            truncated = True
            return
        tag = elem.tag
        if not isinstance(tag, str):        # 注释 / 处理指令
            return
        tag_lower = tag.lower()
        if tag_lower in SKIP_TAGS:
            return
        node_count += 1
        ref = int_to_ref(counter)
        counter += 1
        ref_map[ref] = {
            "xpath": elem.getroottree().getpath(elem),
            "is_shadow": False,
        }
        line = "  " * indent + f"{tag} [ref={ref}]"
        attrs = []
        for key in ATTR_KEEP:
            value = elem.get(key)
            if value:
                attrs.append(f"{key}={_short(value, MAX_ATTR_LEN)}")
        if attrs:
            line += " " + " ".join(attrs)
        lines.append(line)
        if tag_lower not in HIDE_TEXT_TAGS:
            text = (elem.text or "").strip()
            if text:
                lines.append("  " * (indent + 1) + "- text: " + _short(text, MAX_TEXT_LEN))
        for child in elem.getchildren():
            render(child, indent + 1)

    root = fromstring(f"<rootwrap>{html}</rootwrap>")
    for child in root.getchildren():
        render(child, 0)

    return {
        "yaml": "\n".join(lines),
        "ref_map": ref_map,
        "nodes": node_count,
        "truncated": truncated,
    }


# ================= Chrome 调试端口 / 连接管理 =================
CHROME_EXE_CANDIDATES = [
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    os.path.expandvars(r"%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe"),
]
# 独立 profile：Chrome 136+ 禁止用默认 User Data 目录开远程调试，必须独立目录
CHROME_DEBUG_PROFILE = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "chrome-debug-profile"
)


def _debug_port_open() -> bool:
    try:
        r = requests.get(
            f"http://127.0.0.1:{CHROME_DEBUG_PORT}/json/version", timeout=1
        )
        return r.status_code == 200
    except Exception:
        return False


def _launch_chrome() -> bool:
    for exe in CHROME_EXE_CANDIDATES:
        if os.path.exists(exe):
            os.makedirs(CHROME_DEBUG_PROFILE, exist_ok=True)
            subprocess.Popen(
                [
                    exe,
                    f"--remote-debugging-port={CHROME_DEBUG_PORT}",
                    f"--user-data-dir={CHROME_DEBUG_PROFILE}",
                    "--no-first-run",
                    "--no-default-browser-check",
                    "--disable-default-apps",
                    "about:blank",
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            return True
    return False


def _ensure_debug_port(timeout: float = 15) -> bool:
    """9222 没开就自动启动独立 profile 的 Chrome，并等待端口就绪。"""
    if _debug_port_open():
        return True
    _launch_chrome()
    deadline = time.time() + timeout
    while time.time() < deadline:
        if _debug_port_open():
            return True
        time.sleep(0.4)
    return _debug_port_open()


def _stop_tab(t) -> None:
    if t is None:
        return
    try:
        if getattr(t, "_started", False):
            t.stop()
    except Exception:
        pass


def connect_chrome_impl(force: bool = False):
    """连接/复用 Chrome 调试端口。返回 (ok: bool, resp: dict)。

    - 9222 未监听时自动启动 chrome-debug-profile 的 Chrome
    - force=False 时若当前 tab 仍存活则直接复用
    """
    global browser, tab
    if not _ensure_debug_port():
        return False, {
            "error": (
                f"chrome debug port {CHROME_DEBUG_PORT} unavailable; "
                "start Chrome with: chrome --remote-debugging-port=9222 "
                "--user-data-dir=<non-default-profile>"
            )
        }
    try:
        browser = pychrome.Browser(f"http://127.0.0.1:{CHROME_DEBUG_PORT}")
        raw = requests.get(
            f"http://127.0.0.1:{CHROME_DEBUG_PORT}/json", timeout=5
        ).json()
    except Exception as e:
        browser = None
        tab = None
        return False, {"error": f"chrome debug http fail: {type(e).__name__}: {e}"}

    ids = {t.get("id") for t in raw}
    if not force and tab is not None and tab.id in ids:
        try:
            if not getattr(tab, "_started", False):
                tab.start()
            url = next(
                (t.get("url", "") for t in raw if t.get("id") == tab.id), ""
            )
            return True, {"msg": "chrome connected ok", "url": url, "tab_id": tab.id}
        except Exception:
            pass  # 复用失败 → 走重建

    _stop_tab(tab)
    usable = [
        t for t in raw
        if t.get("type") == "page"
        and not t.get("url", "").startswith("chrome://omnibox-popup")
        and t.get("webSocketDebuggerUrl")
    ]
    try:
        if usable:
            info = usable[0]
            new_tab = pychrome.Tab(**info)
        else:
            new_tab = browser.new_tab()
            info = {"url": ""}
        new_tab.start()      # 已有 tab 也必须 start，否则收不到 CDP 响应
    except Exception as e:
        tab = None
        return False, {"error": f"tab start fail: {type(e).__name__}: {e}"}
    tab = new_tab
    return True, {
        "msg": "chrome connected ok",
        "url": info.get("url", ""),
        "tab_id": new_tab.id,
    }


def _with_browser(fn):
    """执行需要 browser 的操作；连接失效时自动重连一次后重试。"""
    ok, resp = connect_chrome_impl()
    if not ok:
        return resp
    try:
        return fn(browser)
    except Exception as e1:
        ok, resp = connect_chrome_impl(force=True)
        if not ok:
            return resp
        try:
            return fn(browser)
        except Exception as e2:
            return {"error": f"{type(e2).__name__}: {e2}"}


def _with_tab(fn):
    """执行需要 tab 的操作；tab 未连接或失效时自动连接/重连一次后重试。"""
    ok, resp = connect_chrome_impl()
    if not ok:
        return resp
    try:
        return fn(tab)
    except Exception as e1:
        ok, resp = connect_chrome_impl(force=True)
        if not ok:
            return resp
        try:
            return fn(tab)
        except Exception as e2:
            return {"error": f"{type(e2).__name__}: {e2}"}


# ================= 会话状态 =================
agent_queue = deque(maxlen=MAX_AGENT_SNAPSHOT)
active_index = 0
browser = None   # pychrome.Browser
tab = None       # pychrome.Tab


def _send(conn: socket.socket, obj: dict) -> None:
    conn.sendall(json.dumps(obj, ensure_ascii=False).encode("utf8") + b"\n")


def _dispatch(cmd: str, req: dict) -> dict:
    global browser, tab, active_index

    if cmd == "ping":
        return {"msg": "pong"}

    if cmd == "connect_chrome":
        _, resp = connect_chrome_impl(force=bool(req.get("force", False)))
        return resp

    if cmd == "list_tabs":
        def _op(b):
            raw = requests.get(
                f"http://127.0.0.1:{CHROME_DEBUG_PORT}/json", timeout=5
            ).json()
            out = [
                {
                    "tab_id": t.get("id"),
                    "title": t.get("title"),
                    "url": t.get("url"),
                    "active": bool(tab is not None and t.get("id") == tab.id),
                }
                for t in raw
            ]
            return {"tabs": out}
        return _with_browser(_op)

    if cmd == "switch_tab":
        tid = req.get("tab_id")
        if not tid:
            return {"error": "need tab_id; call list_tabs first"}

        def _op(b):
            global tab
            target = next((t for t in b.list_tab() if t.id == tid), None)
            if target is None:
                return {"error": f"tab {tid} not found; call list_tabs first"}
            if tab is not None and tab is not target:
                _stop_tab(tab)
            target.start()   # list_tab 返回的新对象未 start，必须手动 start
            tab = target
            return {"msg": "switched ok", "tab_id": tid}
        return _with_browser(_op)

    if cmd == "new_tab":
        url = req.get("url") or None

        def _op(b):
            global tab
            t = b.new_tab(url)
            t.start()
            if tab is not None and tab is not t:
                _stop_tab(tab)
            tab = t
            return {"msg": "new tab ok", "tab_id": t.id, "url": url or ""}
        return _with_browser(_op)

    if cmd == "close_tab":
        tid = req.get("tab_id")
        if not tid:
            return {"error": "need tab_id; call list_tabs first"}

        def _op(b):
            global tab
            b.close_tab(tid)   # pychrome 自带：停 ws + GET /json/close
            if tab is not None and getattr(tab, "id", None) == tid:
                tab = None
            return {"msg": f"tab {tid} closed ok"}
        return _with_browser(_op)

    if cmd == "get_browser_dom":
        def _op(t):
            global active_index
            ret = t.Runtime.evaluate(
                expression=(
                    "({url: location.href, title: document.title,"
                    " html: document.documentElement.outerHTML})"
                ),
                returnByValue=True,
            )
            if "exceptionDetails" in ret:
                return {"error": f"evaluate fail: {ret['exceptionDetails']}"}
            page = ret.get("result", {}).get("value") or {}
            snap = build_snapshot(page.get("html", ""))
            header = (
                f"url: {page.get('url', '')}\n"
                f"title: {page.get('title', '')}\n"
            )
            snap["yaml"] = header + snap["yaml"]
            agent_queue.append(snap)
            active_index = len(agent_queue) - 1
            return {
                "yaml": snap["yaml"],
                "nodes": snap["nodes"],
                "truncated": snap["truncated"],
                "ref_count": len(snap["ref_map"]),
                "active_index": active_index,
                "snapshot_count": len(agent_queue),
            }
        return _with_tab(_op)

    if cmd == "use_snapshot":
        try:
            idx = int(req.get("index"))
        except (TypeError, ValueError):
            return {"error": "index must be an integer"}
        if 0 <= idx < len(agent_queue):
            active_index = idx
            return {"msg": "switched snapshot ok", "active_index": idx,
                    "snapshot_count": len(agent_queue)}
        return {"error": f"index out of range (0..{max(len(agent_queue) - 1, 0)})"}

    if cmd == "get_ref":
        ref = req.get("ref")
        if len(agent_queue) == 0:
            return {"error": "no snapshot available; call get_browser_dom first"}
        if ref not in agent_queue[active_index]["ref_map"]:
            return {"error": f"ref {ref} not found in active snapshot"}
        entry = dict(agent_queue[active_index]["ref_map"][ref])
        entry["dom_xpath"] = dom_xpath(entry["xpath"])
        return {"ref": ref, "active_index": active_index, **entry}

    if cmd == "get_ref_map":
        if len(agent_queue) == 0:
            return {"error": "no snapshot available; call get_browser_dom first"}
        return {"ref_map": agent_queue[active_index]["ref_map"],
                "active_index": active_index}

    if cmd == "dom_action":
        ref = req.get("ref")
        selector = req.get("selector")
        native = bool(req.get("native", False))
        if not ref and not selector:
            return {"error": "need ref or selector"}
        if selector:
            target_js = f"document.querySelector({json.dumps(selector)})"
            desc = selector
        else:
            if len(agent_queue) == 0:
                return {"error": "no snapshot available; call get_browser_dom first"}
            snap = agent_queue[active_index]
            if ref not in snap["ref_map"]:
                return {"error": f"ref {ref} not in snapshot; retake get_browser_dom"}
            xpath = snap["ref_map"][ref]["xpath"]
            target_js = (
                "document.evaluate("
                f"{json.dumps(dom_xpath(xpath))}, document, null,"
                " XPathResult.FIRST_ORDERED_NODE_TYPE, null"
                ").singleNodeValue"
            )
            desc = dom_xpath(xpath)

        def _op(t):
            info_ret = t.Runtime.evaluate(
                expression=(
                    "(() => {"
                    f"  const el = {target_js};"
                    "  if (!el) return {found: false};"
                    "  el.scrollIntoView({block: 'center', inline: 'center'});"
                    "  const r = el.getBoundingClientRect();"
                    "  return {found: true, tag: el.tagName,"
                    "    text: (el.innerText || el.value || '').trim().slice(0, 80),"
                    "    x: r.left + r.width / 2, y: r.top + r.height / 2,"
                    "    w: r.width, h: r.height};"
                    "})()"
                ),
                returnByValue=True,
            )
            if "exceptionDetails" in info_ret:
                return {"error": f"evaluate fail: {info_ret['exceptionDetails']}"}
            info = info_ret.get("result", {}).get("value") or {}
            if not info.get("found"):
                return {"ok": False, "error": "element not found", "target": desc}
            if native and info.get("w", 0) > 0 and info.get("h", 0) > 0:
                # 走 CDP 原生鼠标事件，触发 mousedown/mouseup/click 与默认行为
                for event_type in ("mousePressed", "mouseReleased"):
                    t.Input.dispatchMouseEvent(
                        type=event_type,
                        x=info["x"], y=info["y"],
                        button="left", clickCount=1,
                    )
                return {"ok": True, "mode": "native", "element": info}
            click_ret = t.Runtime.evaluate(
                expression=(
                    "(() => {"
                    f"  const el = {target_js};"
                    "  if (!el) return false;"
                    "  el.click();"
                    "  return true;"
                    "})()"
                ),
                returnByValue=True,
            )
            return {
                "ok": click_ret.get("result", {}).get("value", False),
                "mode": "js",
                "element": info,
            }
        return _with_tab(_op)

    if cmd == "eval_js":
        expr = req.get("js") or req.get("expression")
        if not expr:
            return {"error": "need js"}

        def _op(t):
            kwargs = {"expression": expr, "returnByValue": True}
            if req.get("awaitPromise"):
                kwargs["awaitPromise"] = True
            ret = t.Runtime.evaluate(**kwargs)
            if "exceptionDetails" in ret:
                return {"error": str(ret["exceptionDetails"])}
            return {"value": ret.get("result", {}).get("value")}
        return _with_tab(_op)

    if cmd == "html_to_snap":
        html = req.get("html")
        if not html:
            return {"error": "need html"}
        snap = build_snapshot(html)
        agent_queue.append(snap)
        active_index = len(agent_queue) - 1
        return {
            "yaml": snap["yaml"],
            "nodes": snap["nodes"],
            "truncated": snap["truncated"],
            "ref_count": len(snap["ref_map"]),
            "active_index": active_index,
            "snapshot_count": len(agent_queue),
        }

    return {"error": f"unknown cmd: {cmd}"}


def handle_client(conn: socket.socket, addr) -> None:
    buffer = b""
    try:
        conn.settimeout(120)
    except Exception:
        pass
    while True:
        try:
            chunk = conn.recv(65536)
            if not chunk:
                break
            buffer += chunk
            while b"\n" in buffer:
                line, buffer = buffer.split(b"\n", 1)
                if not line.strip():
                    continue
                try:
                    req = json.loads(line.decode("utf8"))
                except Exception as e:
                    _send(conn, {"error": f"invalid json: {e}"})
                    continue
                cmd = req.get("cmd")
                meta = json.dumps(
                    {k: v for k, v in req.items() if k != "cmd"}, ensure_ascii=False
                )
                print(f"-> {cmd} {meta[:150]}")
                try:
                    resp = _dispatch(cmd, req)
                except Exception as e:
                    resp = {"error": f"{type(e).__name__}: {e}"}
                    print(traceback.format_exc()[-800:])
                _send(conn, resp)
                print(f"<- {json.dumps(resp, ensure_ascii=False)[:200]}")
        except socket.timeout:
            break
        except Exception as e:
            print(f"handle client error: {type(e).__name__}: {e}")
            try:
                _send(conn, {"error": f"server inner err: {e}"})
            except Exception:
                pass
            break
    try:
        conn.close()
    except Exception:
        pass


def start_server():
    s = socket.socket()
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.bind((HOST, PORT))
    s.listen(5)
    print(f"Backend listening {HOST}:{PORT} parent_pid={os.getppid()}", flush=True)
    while True:
        c, addr = s.accept()
        t = threading.Thread(target=handle_client, args=(c, addr), daemon=True)
        t.start()


if __name__ == "__main__":
    start_server()

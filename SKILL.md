---
name: browser-backend-mcp
description: 操控谷歌浏览器 获取页面快照
---

# browser-backend-mcp

操控 Chrome：页面快照、点击、输入、执行 JS。

## 用法（唯一入口）

**所有操作一律通过 MCP 工具 `browser_call`，禁止直接 import pychrome、禁止手工起 Chrome 或后端。**

```
browser_call(cmd="<命令>", params={...})
```

常用命令：

| cmd | params | 说明 |
|---|---|---|
| `ping` | - | 探活 |
| `get_browser_dom` | - | 获取页面快照，返回带 `ref` 编号的 YAML 树 |
| `dom_action` | `action`=click\|input, `ref`, `text`(input时) | 按快照里的 ref 点击/输入 |
| `eval_js` | `js`, `awaitPromise`(可选) | 页面里执行 JS（取标题、读属性用这个） |
| `get_ref` / `get_ref_map` | `ref` | 查 ref 对应的 xpath / 全部映射 |
| `list_tabs` / `switch_tab` / `new_tab` / `close_tab` | `index`/`url` 等 | 多标签页管理 |
| `connect_chrome` | - | 手动强制重连 Chrome |

典型流程：`get_browser_dom` 拿快照 → 找到目标 `ref` → `dom_action` 操作。

## 自动化行为（通常无需手动干预）

- 后端（127.0.0.1:12000）由 `browser_call` 自动拉起并**复用**已运行实例；连接失败会自动重启后端并重试一次。
- Chrome（9222）未开时，后端自动以独立 profile `chrome-debug-profile` 拉起，与日常 Chrome 互不干扰。
- 后端日志：`C:\Users\A\Desktop\_ai\chrom_con\backend.log`（排查先看这里）。

## 已知限制

- `<title>` 等 head 元素的 ref 在 `dom_action` 中找不到（xpath 映射问题），改用 `eval_js` 取。

## 兜底（仅当后端/工具本身挂掉时）

手动启动 Chrome 必须用独立 profile（Chrome 136+ 禁止默认 `User Data` 目录开远程调试）：

```powershell
& "C:\Program Files\Google\Chrome\Application\chrome.exe" --remote-debugging-port=9222 --user-data-dir="C:\Users\A\Desktop\_ai\chrom_con\chrome-debug-profile"
```

原始协议诊断脚本：`C:\Users\A\Documents\deepseek-harness\default-workspace\cdp_eval.py`（执行 JS 文件）、`cdp_nav.py`（导航），依赖 9222 端口。

回归测试：`D:\Python312\python.exe -X utf8 -u C:\Users\A\Desktop\_ai\chrom_con\z_test_mcp.py`（预期 11/11 PASS）。

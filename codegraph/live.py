"""Live map: `codegraph serve` plus the event plumbing that feeds it.

- The server serves the map page and pushes events to it over Server-Sent
  Events. It listens on 127.0.0.1 only and records its port in
  `.codegraph/serve.json` so other processes can find it.
- `codegraph` queries post what was asked (callers, trace, tests-for...).
- `codegraph hook` is a Claude Code PostToolUse hook: it reads the tool call
  from stdin and posts which file was read, searched or edited. It prints
  nothing, so it adds nothing to the agent's context.
- The index is rebuilt when files change, and open pages reload in place.

Everything is best effort: if no server is running, posting is a no-op.
"""
from __future__ import annotations

import json
import os
import queue
import sys
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HEADER = "X-Codegraph"          # custom header: browsers can't send it cross-site without a preflight
HISTORY = 500


# ----------------------------------------------------------------- client side

def _serve_info(root: Path) -> dict | None:
    f = root / ".codegraph" / "serve.json"
    try:
        info = json.loads(f.read_text())
    except (OSError, ValueError):
        return None
    return info if isinstance(info.get("port"), int) else None


def find_root(start: Path) -> Path | None:
    """Nearest folder at or above `start` with a running codegraph server."""
    start = start if start.is_dir() else start.parent
    for d in [start, *start.parents]:
        if (d / ".codegraph" / "serve.json").exists():
            return d
    return None


def post(root: Path, event: dict, timeout: float = 0.3) -> bool:
    info = _serve_info(root)
    if not info:
        return False
    req = urllib.request.Request(f"http://127.0.0.1:{info['port']}/event", method="POST",
                                 data=json.dumps(event).encode(),
                                 headers={"Content-Type": "application/json", HEADER: "1"})
    try:
        urllib.request.urlopen(req, timeout=timeout).close()
        return True
    except OSError:
        return False


def _line_of(path: Path, text: str) -> int | None:
    if not text:
        return None
    try:
        body = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    i = body.find(text)
    return body.count("\n", 0, i) + 1 if i >= 0 else None


def hook_event(payload: dict) -> tuple[Path, dict] | None:
    """Turn a Claude Code PostToolUse payload into (root, event), or None."""
    tool = payload.get("tool_name", "")
    ti = payload.get("tool_input") or {}
    cwd = Path(payload.get("cwd") or os.getcwd())
    fp = ti.get("file_path") or ti.get("notebook_path")
    target = Path(fp) if fp else Path(ti.get("path") or cwd)
    if not target.is_absolute():
        target = cwd / target
    root = find_root(target) or find_root(cwd)
    if not root:
        return None
    ev: dict = {"type": "tool", "tool": tool}
    if fp:
        try:
            ev["file"] = target.resolve().relative_to(root.resolve()).as_posix()
        except ValueError:
            return None
        if tool == "Read" and ti.get("offset"):
            ev["line"] = int(ti["offset"])
        elif tool == "Edit":
            ev["line"] = _line_of(target, ti.get("new_string", ""))
        elif tool == "MultiEdit":
            lines = [_line_of(target, e.get("new_string", "")) for e in ti.get("edits", [])]
            ev["lines"] = [x for x in lines if x]
    elif tool in ("Grep", "Glob"):
        ev["pattern"] = str(ti.get("pattern", ""))[:120]
    elif tool == "Bash":
        cmd = str(ti.get("command", ""))
        if "codegraph" in cmd:
            return None          # the CLI posts its own, richer event
        ev["command"] = cmd[:160]
    else:
        return None
    return root, ev


def run_hook(stdin=sys.stdin) -> int:
    """Entry point for `codegraph hook`. Never fails, never prints."""
    try:
        got = hook_event(json.load(stdin))
        if got:
            post(*got)
    except Exception:
        pass
    return 0


# ----------------------------------------------------------------- hook install

def hook_command() -> str:
    return f'"{sys.executable}" -m codegraph hook'


HOOK_MATCHER = "Read|Edit|MultiEdit|Write|Grep|Glob|Bash"


def install_hooks(root: Path, remove: bool = False) -> str:
    """Add (or remove) the PostToolUse hook in ROOT/.claude/settings.local.json."""
    f = root / ".claude" / "settings.local.json"
    cfg = {}
    if f.exists():
        try:
            cfg = json.loads(f.read_text())
        except ValueError:
            return f"{f} is not valid JSON; not changed."
    post_hooks = cfg.setdefault("hooks", {}).setdefault("PostToolUse", [])
    mine = [h for h in post_hooks if any("codegraph hook" in x.get("command", "") for x in h.get("hooks", []))]
    for h in mine:
        post_hooks.remove(h)
    if not remove:
        post_hooks.append({"matcher": HOOK_MATCHER,
                           "hooks": [{"type": "command", "command": hook_command(), "timeout": 5}]})
    if not post_hooks:
        cfg["hooks"].pop("PostToolUse")
    if not cfg["hooks"]:
        cfg.pop("hooks")
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(json.dumps(cfg, indent=2) + "\n")
    if remove:
        return f"Removed the codegraph hook from {f}."
    return (f"Added a PostToolUse hook to {f} (local to you, not committed).\n"
            "It runs after Read/Edit/Write/Grep/Glob/Bash, posts to `codegraph serve` if it is running, "
            "and prints nothing. Restart Claude Code sessions in this folder to pick it up.\n"
            "Remove it with: codegraph hooks --remove")


# ----------------------------------------------------------------- server

class Hub:
    def __init__(self):
        self.clients: list[queue.Queue] = []
        self.history: list[dict] = []
        self.lock = threading.Lock()

    def publish(self, ev: dict, keep: bool = True) -> None:
        ev.setdefault("t", time.time())
        with self.lock:
            if keep:
                self.history = (self.history + [ev])[-HISTORY:]
            for q in self.clients:
                q.put(ev)

    def subscribe(self) -> tuple[queue.Queue, list[dict]]:
        q: queue.Queue = queue.Queue()
        with self.lock:
            self.clients.append(q)
            return q, list(self.history)

    def drop(self, q) -> None:
        with self.lock:
            if q in self.clients:
                self.clients.remove(q)


def serve(root: Path, port: int, load, render, changed, open_browser: bool = False) -> int:
    """Run until interrupted. `load()` returns a fresh Graph (rebuilding if stale),
    `changed()` says whether the index is stale, `render(g)` returns the page HTML."""
    hub = Hub()
    state = {"g": load(), "version": 1}

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _send(self, code, body: bytes, ctype="text/plain; charset=utf-8"):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if self.path in ("/", "/index.html") or self.path.startswith("/?"):
                self._send(200, render(state["g"]).encode(), "text/html; charset=utf-8")
            elif self.path == "/events":
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                q, hist = hub.subscribe()
                try:
                    self.wfile.write(f"data: {json.dumps({'type': 'hello', 'version': state['version'], 'history': hist})}\n\n".encode())
                    self.wfile.flush()
                    while True:
                        try:
                            ev = q.get(timeout=15)
                            self.wfile.write(f"data: {json.dumps(ev)}\n\n".encode())
                        except queue.Empty:
                            self.wfile.write(b": ping\n\n")
                        self.wfile.flush()
                except OSError:
                    pass
                finally:
                    hub.drop(q)
            else:
                self._send(404, b"not found")

        def do_POST(self):
            if self.path != "/event" or self.headers.get(HEADER) != "1":
                self._send(403, b"forbidden")
                return
            try:
                n = int(self.headers.get("Content-Length", "0"))
                ev = json.loads(self.rfile.read(min(n, 65536)))
                if not isinstance(ev, dict):
                    raise ValueError
            except ValueError:
                self._send(400, b"bad event")
                return
            hub.publish(ev)
            self._send(204, b"")

    srv = None
    for p in range(port, port + 20):
        try:
            srv = ThreadingHTTPServer(("127.0.0.1", p), H)
            break
        except OSError:
            continue
    if srv is None:
        print(f"No free port between {port} and {port + 19}.", file=sys.stderr)
        return 1
    srv.daemon_threads = True
    port = srv.server_address[1]
    info = root / ".codegraph" / "serve.json"
    info.parent.mkdir(parents=True, exist_ok=True)
    info.write_text(json.dumps({"port": port, "pid": os.getpid()}))

    def watch():
        while True:
            time.sleep(1.5)
            try:
                if changed():
                    state["g"] = load()
                    state["version"] += 1
                    hub.publish({"type": "reload", "version": state["version"]}, keep=False)
            except Exception:
                pass

    threading.Thread(target=watch, daemon=True).start()
    url = f"http://127.0.0.1:{port}/"
    print(f"codegraph live map: {url}  (Ctrl+C to stop)", flush=True)
    if open_browser:
        import webbrowser
        webbrowser.open(url)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
        try:
            if json.loads(info.read_text()).get("pid") == os.getpid():
                info.unlink()
        except (OSError, ValueError):
            pass
    return 0

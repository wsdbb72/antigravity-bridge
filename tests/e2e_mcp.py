#!/usr/bin/env python3
"""Faithful MCP-stdio E2E: stdin stays open for the whole session, exactly like
Antigravity's persistent MCP connection.

Usage: e2e_mcp.py <repo_path> <scenario>[,<scenario>...]
Scenarios: auto | alias | resume | codebuddy | badpath | list
"""
import json, os, queue, subprocess, sys, threading, time

BRIDGE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "bridge_server.py")
repo = sys.argv[1]
scenarios = sys.argv[2].split(",")

p = subprocess.Popen(["python3", BRIDGE], stdin=subprocess.PIPE,
                     stdout=subprocess.PIPE, text=True)
q = queue.Queue()
threading.Thread(target=lambda: [q.put(ln) for ln in p.stdout], daemon=True).start()

_id = 0
def call(method, params=None, timeout=300):
    global _id
    _id += 1
    p.stdin.write(json.dumps({"jsonrpc": "2.0", "id": _id, "method": method,
                              "params": params or {}}) + "\n")
    p.stdin.flush()  # stdin deliberately stays open afterwards
    t0 = time.time()
    while True:
        left = timeout - (time.time() - t0)
        if left <= 0:
            return None, time.time() - t0, "TIMEOUT after %ss" % timeout
        try:
            msg = json.loads(q.get(timeout=left))
        except queue.Empty:
            return None, time.time() - t0, "TIMEOUT after %ss" % timeout
        if msg.get("id") == _id:
            return msg, time.time() - t0, None

def task(args, timeout=300):
    return call("tools/call", {"name": "workbuddy_run_task", "arguments": args}, timeout)

def show(tag, resp, dt, err, full=False):
    if err:
        print("[%s] %s  elapsed=%.1fs" % (tag, err, dt)); return None
    if "error" in resp:
        print("[%s] JSON-RPC error: %s  elapsed=%.1fs" % (tag, resp["error"], dt)); return None
    text = resp["result"]["content"][0]["text"]
    try:
        r = json.loads(text)
    except Exception:
        print("[%s] RAW isError=%s: %s  elapsed=%.1fs" % (tag, resp["result"].get("isError"), text[:300], dt)); return None
    if resp["result"].get("isError"):
        print("[%s] TOOL ERROR: %s  elapsed=%.1fs" % (tag, r, dt)); return None
    body = r.get("result") or r.get("message") or ""
    print("[%s] %.1fs | status=%s | executor=%s | model=%s | routed_by=%s | attempts=%s" % (
        tag, dt, r.get("status"), r.get("executor"), r.get("model"),
        r.get("routed_by"), r.get("attempts")))
    print("      result: %s" % (body if full else body[:160].replace("\n", " / ")))
    return r

resp, dt, err = call("initialize", {"protocolVersion": "2024-11-05"})
print("[init] %.1fs | %s" % (dt, resp["result"]["serverInfo"] if resp else err))

if "list" in scenarios:
    resp, dt, err = call("tools/list")
    tools = resp["result"]["tools"]
    req = [t["inputSchema"].get("required") for t in tools if t["name"] == "workbuddy_run_task"][0]
    print("[list] %.1fs | tools=%s | run_task.required=%s" % (
        dt, [t["name"] for t in tools], req))

if "auto" in scenarios:
    show("auto", *task({"type": "general", "repo_path": repo, "timeout_seconds": 240,
                        "instruction": "在当前目录新建 e2e_auto.txt，内容为一行：自动路由成功。不要做任何其他操作。"}))

if "alias" in scenarios:
    # forces a fresh `opencode models` lookup inside a live-stdin bridge process
    show("alias", *task({"type": "general", "repo_path": repo, "model": "ds", "timeout_seconds": 240,
                         "instruction": "只回复四个字：别名解析成功。不要创建或修改任何文件。"}))

if "codebuddy" in scenarios:
    show("codebuddy", *task({"type": "general", "repo_path": repo, "executor": "codebuddy",
                             "timeout_seconds": 240,
                             "instruction": "只回复四个字：备用通道正常。不要创建或修改任何文件。"}))

if "resume" in scenarios:
    r1 = show("resume-1", *task({"type": "general", "repo_path": repo, "timeout_seconds": 240,
                                 "instruction": "请记住暗号「青竹-7391」，只回复：已记住。不要创建或修改任何文件。"}))
    if r1 and r1.get("session_id"):
        show("resume-2", *task({"type": "general", "repo_path": repo, "timeout_seconds": 240,
                                "resume_session": r1["session_id"],
                                "instruction": "我们上一轮约定的暗号是什么？只回复暗号本身。"}))
    else:
        print("[resume-2] skipped: no session_id returned")

if "badpath" in scenarios:
    show("badpath", *task({"type": "write_code", "repo_path": "/nonexistent/dir/xyz",
                           "instruction": "x", "timeout_seconds": 60}))

resp, dt, err = call("tools/call", {"name": "workbuddy_get_models", "arguments": {}})
print("[get_models] %.1fs | executor=%s | recently_rate_limited=%s" % (
    dt, json.loads(resp["result"]["content"][0]["text"]).get("executor") if resp else err,
    json.loads(resp["result"]["content"][0]["text"]).get("recently_rate_limited") if resp else "-"))

p.stdin.close()
try:
    p.wait(timeout=5)
    print("[exit] bridge exited on stdin EOF, code=%s" % p.returncode)
except subprocess.TimeoutExpired:
    p.kill()
    print("[exit] WARN: bridge did not exit on stdin EOF (killed)")

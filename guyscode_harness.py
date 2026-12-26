#!/usr/bin/env python3
"""Isolated Guyscode harness — Hermes passes a goal, this drives the model.

The relay sees ONLY: this system prompt, the goal, and the tool results it
caused. No Hermes memory, no Hermes system prompt, no tool schemas from Hermes.

usage: guysc "goal text" [--dir DIR] [--steps 40] [--model gpt-6.3-astra]
                          [--tools sculta,bob,ba,shelf,python3,ls,cat,mkdir,cp,mv,unzip]
"""
import argparse, json, os, subprocess, sys, time, urllib.error, urllib.request

BASE = "https://api.guyscode.com/v1"
ENV_FILE = os.path.expanduser("~/.hermes/.env")
DEFAULT_TOOLS = ["sculta", "bob", "ba", "shelf", "python3", "ls", "cat", "mkdir", "cp", "mv", "unzip", "head"]

SYS = (
    "3D modelling agent on Linux. Use `run`: one shell command per call, in cwd only. "
    "CLIs: sculta (CAD pipe: parts, watertight checks, STL/GLB; `sculta spec`), "
    "bob (renders; `bob spec`), ba (Baku, headless Blender 5.3, Psychoscript JS; `ba --help`, `ba guide`), "
    "shelf (`shelf find \"q\" -k model -n 8`, `shelf pull -o assets --res 1k <id>`), "
    "python3, ls, cat, head, mkdir, cp, mv, unzip. No paths outside cwd. "
    "Verify the output files exist, then reply DONE + one-line summary."
)


def api_key():
    k = os.environ.get("GUYSCODE_API_KEY")
    if k:
        return k
    for line in open(ENV_FILE):
        if line.startswith("GUYSCODE_API_KEY="):
            return line.split("=", 1)[1].strip()
    sys.exit("GUYSCODE_API_KEY missing (env or ~/.hermes/.env)")


KEY = api_key()

TOOLS = [{
    "type": "function",
    "function": {
        "name": "run",
        "description": "Run one shell command in the work directory.",
        "parameters": {
            "type": "object",
            "properties": {"command": {"type": "string"}},
            "required": ["command"],
        },
    },
}]


def call(messages, model):
    body = json.dumps({"model": model, "messages": messages, "tools": TOOLS,
                       "max_tokens": 2000}).encode()
    last = None
    for attempt in range(10):
        req = urllib.request.Request(BASE + "/chat/completions", data=body,
                                     headers={"Authorization": "Bearer " + KEY,
                                              "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=300) as r:
                return json.load(r)
        except Exception as e:
            detail = ""
            if hasattr(e, "read"):
                try:
                    detail = e.read()[:200].decode("utf-8", "ignore")
                except Exception:
                    pass
            last = e
            print(f"    [retry {attempt + 1}] {e} {detail}".rstrip())
            time.sleep(min(20, 3 * (attempt + 1)))
    raise last


def run_tool(cmd, workdir, allowed):
    c = cmd.strip()
    if not c:
        return "REFUSED: empty command"
    if not any(c == a or c.startswith(a + " ") for a in allowed):
        return "REFUSED: command must start with one of: " + ", ".join(allowed)
    for bad in ("..", "~", "$", "/home", "/root"):
        if bad in c:
            return f"REFUSED: no {bad!r} in commands (stay in the working directory)"
    try:
        p = subprocess.run(c, shell=True, cwd=workdir, capture_output=True, text=True, timeout=600)
        out = (p.stdout or "") + (p.stderr or "")
        return (out[-4000:] or "(no output)") + f"\n[exit {p.returncode}]"
    except subprocess.TimeoutExpired:
        return "TIMEOUT after 600s"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("goal")
    ap.add_argument("--dir", default=os.getcwd())
    ap.add_argument("--steps", type=int, default=40)
    ap.add_argument("--model", default="gpt-6.3-astra")
    ap.add_argument("--tools", default=",".join(DEFAULT_TOOLS))
    ap.add_argument("--quiet", action="store_true")
    a = ap.parse_args()
    workdir = os.path.abspath(a.dir)
    os.makedirs(workdir, exist_ok=True)
    allowed = [t.strip() for t in a.tools.split(",") if t.strip()]
    msgs = [{"role": "system", "content": SYS}, {"role": "user", "content": a.goal}]
    final = ""
    for step in range(a.steps):
        d = call(msgs, a.model)
        m = d["choices"][0]["message"]
        msgs.append(m)
        tcs = m.get("tool_calls") or []
        final = m.get("content") or ""
        if not a.quiet:
            print(f"[{step}] {final[:180]} | calls={len(tcs)} | in={d.get('usage', {}).get('prompt_tokens')}")
        if not tcs:
            if "DONE" in final:
                break
            msgs.append({"role": "user", "content": "Continue with the `run` tool, or reply DONE if finished."})
            continue
        for tc in tcs:
            try:
                cmd = json.loads(tc["function"]["arguments"]).get("command", "")
            except Exception:
                cmd = tc["function"]["arguments"]
            if not a.quiet:
                print(f"    $ {cmd[:300]}")
            res = run_tool(cmd, workdir, allowed)
            if not a.quiet:
                print("    -> " + res.replace("\n", " ")[:220])
            msgs.append({"role": "tool", "tool_call_id": tc["id"], "content": res})
    print("FINAL:", final)
    return 0


if __name__ == "__main__":
    sys.exit(main())

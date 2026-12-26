#!/usr/bin/env python3
"""Isolated Guyscode harness — Hermes passes a goal, this drives the model.

Isolation:
  * The relay sees ONLY: this system prompt, the goal, and its own tool output.
  * Every command runs under a Landlock kernel sandbox: writable only inside the
    work directory (plus its .harness/ scratch), read-only on system and tool
    paths, /home unreadable outside the work directory, TCP connect allowed
    only to the local shelf API (127.0.0.1:8041).
  * No shell: the command line is split into argv and exec'd directly.

usage: guysc "goal text" [--dir DIR] [--steps 40] [--model gpt-6.3-astra]
                          [--tools sculta,bob,ba,shelf,python3,ls,cat,mkdir,cp,mv,unzip,head]
"""
import argparse, ctypes, json, os, shlex, subprocess, sys, time, urllib.error, urllib.request

BASE = "https://api.guyscode.com/v1"
ENV_FILE = os.path.expanduser("~/.hermes/.env")
DEFAULT_TOOLS = ["sculta", "bob", "ba", "shelf", "python3", "ls", "cat", "mkdir", "cp", "mv", "unzip", "head"]
RENDER_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".exr", ".hdr"}

SYS = (
    "3D modelling agent on Linux. Use `run`: one command per call, no pipes, no redirects, "
    "cwd paths only. CLIs: sculta (`sculta spec`), bob (`bob spec`), ba (`ba guide`; "
    "script.run is JavaScript), shelf, python3, ls, cat, head, mkdir, cp, mv, unzip. "
    "The work dir is the only readable and writable path. Verify outputs, reply DONE."
)

CONTRACT = (
    "Standing contract for every job: "
    "1. Write plan.md first: each object and size, the Shelf query and id to pull for it, "
    "parts to model from scratch, materials and textures. Search Shelf first "
    "(`shelf find \"q\" -k model -n 8`, `shelf pull -o assets --res 1k <id>`); ph:, oga: and "
    "isrc: ids all pull real textured models, so model only what Shelf lacks. Check "
    "`shelf fileinfo <id>` first: filename must end .glb/.gltf/.fbx (a .b3d source cannot be "
    "used — pick the next id). Pick models that look cohesive, and pull them before building. "
    "2. Build the scene in ba; GPU is off in this sandbox, so render with CYCLES on CPU "
    "(set the scene engine to CYCLES). "
    "3. Deliver scene.blend (editable) and out/render.png, both verified. "
    "4. Write scene.json: a JSON list of {name, source: \"shelf\" or \"modeled\", shelf_id, "
    "url, verts, tris, materials} for every object set in the saved scene, counts read from "
    "Blender, not guessed."
)

# ---------------------------------------------------------------- Landlock
SYS_CREATE_RULESET, SYS_ADD_RULE, SYS_RESTRICT_SELF = 444, 445, 446
RULE_PATH_BENEATH, RULE_NET_PORT = 1, 2
PR_SET_NO_NEW_PRIVS = 38
F_EXECUTE, F_WRITE_FILE, F_READ_FILE, F_READ_DIR = 1 << 0, 1 << 1, 1 << 2, 1 << 3
F_REMOVE_DIR, F_REMOVE_FILE, F_MAKE_CHAR, F_MAKE_DIR = 1 << 4, 1 << 5, 1 << 6, 1 << 7
F_MAKE_REG, F_MAKE_SOCK, F_MAKE_FIFO, F_MAKE_BLOCK, F_MAKE_SYM = 1 << 8, 1 << 9, 1 << 10, 1 << 11, 1 << 12
F_REFER, F_TRUNCATE, F_IOCTL_DEV = 1 << 13, 1 << 14, 1 << 15
N_BIND_TCP, N_CONNECT_TCP = 1 << 0, 1 << 1

ALLOWED_CONNECT_PORTS = [8041]  # local shelf service only


class _PathBeneath(ctypes.Structure):
    _pack_ = 1
    _layout_ = "ms"
    _fields_ = [("allowed_access", ctypes.c_uint64), ("parent_fd", ctypes.c_int32)]


class _RulesetAttr(ctypes.Structure):
    _fields_ = [("handled_access_fs", ctypes.c_uint64), ("handled_access_net", ctypes.c_uint64)]


class _NetPort(ctypes.Structure):
    _pack_ = 1
    _layout_ = "ms"
    _fields_ = [("allowed_access", ctypes.c_uint64), ("port", ctypes.c_uint64)]


def _libc():
    return ctypes.CDLL(None, use_errno=True)


def landlock_abi():
    r = _libc().syscall(SYS_CREATE_RULESET, None, 0, 1)  # LANDLOCK_CREATE_RULESET_VERSION
    return r if r > 0 else 0


def _fs_mask(abi):
    m = (F_EXECUTE | F_WRITE_FILE | F_READ_FILE | F_READ_DIR | F_REMOVE_DIR | F_REMOVE_FILE |
         F_MAKE_CHAR | F_MAKE_DIR | F_MAKE_REG | F_MAKE_SOCK | F_MAKE_FIFO | F_MAKE_BLOCK | F_MAKE_SYM)
    if abi >= 2:
        m |= F_REFER
    if abi >= 3:
        m |= F_TRUNCATE
    if abi >= 5:
        m |= F_IOCTL_DEV
    return m


def _readable_paths():
    """Read-only paths: system runtime + the modelling toolchains. No other home data."""
    import glob
    home = os.path.expanduser("~")
    paths = [
        "/usr", "/bin", "/sbin", "/lib", "/lib32", "/lib64", "/libx32", "/etc", "/opt",
        "/proc", "/sys", "/run",
        home + "/.local/bin",
        home + "/.local/share/sculta",
        home + "/.local/share/baku",
        home + "/Projects/shelf",
    ]
    # interpreters the tool venvs symlink to (shelf venv -> ~/.hermes/tools/python-3.14.*)
    paths += sorted(glob.glob(home + "/.hermes/tools/python-*"))
    return paths


def apply_sandbox(workdir, abi):
    """Run in the forked child, before exec. Confines the command with Landlock."""
    libc = _libc()
    fs_all = _fs_mask(abi)
    net = abi >= 4
    attr = _RulesetAttr(fs_all, (N_BIND_TCP | N_CONNECT_TCP) if net else 0)
    fd = libc.syscall(SYS_CREATE_RULESET, ctypes.byref(attr), ctypes.sizeof(attr), 0)
    if fd < 0:
        raise OSError(ctypes.get_errno(), "landlock_create_ruleset failed")
    rules = []
    ro = (F_READ_FILE | F_READ_DIR | F_EXECUTE) & fs_all
    for p in _readable_paths():
        if os.path.exists(p):
            rules.append((p, ro))
    if os.path.exists("/dev"):
        rules.append(("/dev", fs_all))  # GPU/device nodes need rw + ioctl
    rules.append((workdir, fs_all))  # the only writable tree
    for p, access in rules:
        try:
            pfd = os.open(p, os.O_PATH | os.O_CLOEXEC)
        except OSError:
            continue
        pb = _PathBeneath(access, pfd)
        rc = libc.syscall(SYS_ADD_RULE, fd, RULE_PATH_BENEATH, ctypes.byref(pb), 0)
        os.close(pfd)
        if rc < 0:
            raise OSError(ctypes.get_errno(), "landlock_add_rule failed for " + p)
    if net:
        for port in ALLOWED_CONNECT_PORTS:
            np = _NetPort(N_CONNECT_TCP, port)
            if libc.syscall(SYS_ADD_RULE, fd, RULE_NET_PORT, ctypes.byref(np), 0) < 0:
                raise OSError(ctypes.get_errno(), "landlock_add_rule(net) failed")
    if libc.prctl(PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0) != 0:
        raise OSError(ctypes.get_errno(), "prctl(NO_NEW_PRIVS) failed")
    if libc.syscall(SYS_RESTRICT_SELF, fd, 0) != 0:
        raise OSError(ctypes.get_errno(), "landlock_restrict_self failed")
    os.close(fd)


def child_env(workdir):
    scratch = os.path.join(workdir, ".harness")
    home = os.path.join(scratch, "home")
    tmp = os.path.join(scratch, "tmp")
    run = os.path.join(scratch, "run")
    os.makedirs(home, exist_ok=True)
    os.makedirs(tmp, exist_ok=True)
    os.makedirs(run, exist_ok=True)
    os.chmod(run, 0o700)  # baku residency locks need a writable XDG_RUNTIME_DIR
    cfgdir = os.path.join(os.path.dirname(run), "home", ".config", "baku")
    os.makedirs(cfgdir, exist_ok=True)
    with open(os.path.join(cfgdir, "config.json"), "w") as f:
        json.dump({"gpu": False, "default_engine": "CYCLES", "cycles_device": "CPU"}, f)
    return {
        "PATH": "/usr/local/bin:/usr/bin:/bin:" + os.path.expanduser("~/.local/bin"),
        "HOME": home, "TMPDIR": tmp, "TMP": tmp, "TEMP": tmp, "XDG_RUNTIME_DIR": run,
        "XDG_CACHE_HOME": os.path.join(home, ".cache"),
        "XDG_CONFIG_HOME": os.path.join(home, ".config"),
        "XDG_DATA_HOME": os.path.join(home, ".local", "share"),
        "SHELF_URL": "http://127.0.0.1:8041",
        # baku's GPU admission lock needs a path the sandbox hides; CPU Cycles is the
        # reliable path inside Landlock (EEVEE is unavailable without the GPU).
        "BAKU_GPU": "false",
        "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8", "TERM": "dumb",
    }


# ---------------------------------------------------------------- relay API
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
        "description": "Run one command in the work directory.",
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


# ---------------------------------------------------------------- execution
def run_tool(cmd, workdir, allowed, abi):
    c = cmd.strip()
    if not c:
        return "REFUSED: empty command"
    if abi <= 0:
        return "REFUSED: landlock unavailable on this kernel — the sandbox must be on"
    try:
        argv = shlex.split(c)
    except ValueError as e:
        return f"REFUSED: bad quoting: {e}"
    if not argv:
        return "REFUSED: empty command"
    if argv[0] not in allowed:
        return "REFUSED: command must start with one of: " + ", ".join(allowed)
    for tok in argv[1:]:
        if tok.startswith("/") or tok.startswith("~") or ".." in tok:
            return "REFUSED: absolute paths and '..' are not allowed; stay in the work directory"
    env = child_env(workdir)
    try:
        p = subprocess.run(argv, cwd=workdir, capture_output=True, text=True, timeout=600,
                           env=env, start_new_session=True,
                           preexec_fn=lambda: apply_sandbox(workdir, abi))
        out = (p.stdout or "") + (p.stderr or "")
        return (out[-4000:] or "(no output)") + f"\n[exit {p.returncode}]"
    except subprocess.TimeoutExpired:
        return "TIMEOUT after 600s"
    except OSError as e:
        return f"REFUSED: sandbox setup failed: {e}"


# ---------------------------------------------------------------- results
def snapshot(root):
    out = {}
    for base, dirs, files in os.walk(root):
        if base == root:
            dirs[:] = [d for d in dirs if not d.startswith(".")]
        if os.path.basename(base) == ".harness":
            dirs[:] = []
            continue
        for f in files:
            p = os.path.join(base, f)
            try:
                st = os.stat(p)
            except OSError:
                continue
            out[os.path.relpath(p, root)] = (st.st_size, st.st_mtime_ns)
    return out


def shelf_pulls(cmds):
    """Shelf ids pulled during the run (direct `shelf pull` or inside a python helper)."""
    import re
    seen, out = set(), []
    idd = re.compile(r"(?:isrc|ph|oga|os3d|nasa|godotlib):[A-Za-z0-9_.:-]+")
    for c in cmds:
        argv = c["argv"]
        direct = len(argv) >= 2 and argv[0] == "shelf" and argv[1] == "pull"
        text = c["command"]
        if not direct and not ("pull" in text and "shelf" in text):
            continue
        ids = [next((a for a in reversed(argv[2:]) if not a.startswith("-")), "")] if direct else []
        ids += idd.findall(text)
        for i in ids:
            i = i.rstrip(".,;)\\'\"")
            if i and i not in seen:
                seen.add(i)
                out.append({"id": i, "command": text, "seconds": c["seconds"]})
    return out


def _shelf_url(aid):
    """Look up the source page url for a shelf id (best effort, parent process)."""
    try:
        import urllib.parse
        req = urllib.request.Request("http://127.0.0.1:8041/api/fileinfo/" +
                                     urllib.parse.quote(aid, safe=""))
        with urllib.request.urlopen(req, timeout=10) as r:
            d = json.load(r)
        return d.get("page_url") or ""
    except Exception:
        return ""


def report(workdir, before, final, steps, model, goal, cmds, total_secs):
    after = snapshot(workdir)
    changed = sorted(((rel, after[rel][0]) for rel in after
                      if rel not in before or after[rel] != before[rel]),
                     key=lambda x: -x[1])
    lines = ["RESULT FILES (new or changed):"]
    if not changed:
        lines.append("  (none)")
    for rel, size in changed:
        lines.append(f"  {size:>10}  {os.path.join(workdir, rel)}")
    claimed = "DONE" in (final or "").upper()
    changed_set = {r for r, _ in changed}
    blend_ok = any(r.lower().endswith((".blend", ".glb", ".gltf", ".fbx", ".obj")) for r in changed_set)
    renders = [r for r in changed_set if os.path.splitext(r)[1].lower() in RENDER_EXTS]
    objects = []
    scene_json = os.path.join(workdir, "scene.json")
    if os.path.exists(scene_json):
        try:
            data = json.load(open(scene_json, encoding="utf-8"))
            objects = data if isinstance(data, list) else data.get("objects", [])
        except Exception as e:
            lines.append(f"WARNING: scene.json unreadable: {e}")
    for o in objects:
        if o.get("source") == "shelf" and not o.get("url") and o.get("shelf_id"):
            o["url"] = _shelf_url(o["shelf_id"]) or ""
    polys = sum(int(o.get("tris") or 0) for o in objects if str(o.get("tris", "")).isdigit())
    ok = claimed
    if claimed and not blend_ok:
        lines.append("WARNING: no model file (.blend/.glb) was written")
        ok = False
    if claimed and not renders:
        lines.append("WARNING: no render image was written")
        ok = False
    if claimed and not objects:
        lines.append("WARNING: no scene.json (object list with sources and poly counts)")
        ok = False
    if claimed and objects and polys == 0:
        lines.append("WARNING: scene.json has no polygon counts (all tris 0)")
        ok = False
    if claimed and ok:
        lines.append(f"DONE VERIFIED: blend + {len(renders)} render(s), {len(objects)} objects")
    elif not claimed:
        lines.append("INCOMPLETE: model never replied DONE")
    meta = {"goal": goal, "model": model, "steps": steps, "done": ok,
            "seconds": round(total_secs, 1),
            "files": [{"path": os.path.join(workdir, r), "bytes": s} for r, s in changed]}
    os.makedirs(os.path.join(workdir, ".harness"), exist_ok=True)
    with open(os.path.join(workdir, ".harness", "manifest.json"), "w") as f:
        json.dump(meta, f, indent=2)
    rep = os.path.join(workdir, "scene-report.md")
    with open(rep, "w", encoding="utf-8") as f:
        f.write("# Scene report\n\n")
        f.write(f"- Goal: {goal}\n- Model: {model}\n- Steps: {steps}\n")
        f.write(f"- Wall time: {total_secs:.0f} s\n- Done: {ok}\n\n")
        f.write("## Objects\n\n")
        if objects:
            f.write("| name | source | shelf id | url | verts | tris | materials |\n")
            f.write("| --- | --- | --- | --- | --- | --- | --- |\n")
            for o in objects:
                mats = o.get("materials")
                if isinstance(mats, list):
                    mats = ", ".join(str(m) for m in mats)
                f.write(f"| {o.get('name','')} | {o.get('source','')} | {o.get('shelf_id') or ''} | "
                        f"{o.get('url') or ''} | {o.get('verts','')} | {o.get('tris','')} | {mats or ''} |\n")
            tv = sum(int(o.get("verts") or 0) for o in objects if str(o.get("verts", "")).isdigit())
            tt = sum(int(o.get("tris") or 0) for o in objects if str(o.get("tris", "")).isdigit())
            shelf_n = sum(1 for o in objects if o.get("source") == "shelf")
            f.write(f"\nTotals: {len(objects)} objects, {shelf_n} from Shelf, "
                    f"{len(objects) - shelf_n} modeled, {tv} verts, {tt} tris\n")
        else:
            f.write("(none — no scene.json written)\n")
        f.write("\n## Shelf pulls\n\n")
        for s in shelf_pulls(cmds):
            f.write(f"- {s['id']} ({s['seconds']:.1f} s) `{s['command']}`\n")
        if not shelf_pulls(cmds):
            f.write("(none)\n")
        f.write("\n## Command timeline\n\n| step | seconds | command | exit |\n| --- | --- | --- | --- |\n")
        for c in cmds:
            f.write(f"| {c['step']} | {c['seconds']:.1f} | `{c['command'][:160]}` | {c['exit']} |\n")
        f.write("\n## Files\n\n")
        for r, s in changed:
            f.write(f"- {s}  {os.path.join(workdir, r)}\n")
        plan = os.path.join(workdir, "plan.md")
        if os.path.exists(plan):
            f.write("\n## plan.md\n\n```\n")
            f.write(open(plan, encoding="utf-8", errors="replace").read()[:4000])
            f.write("\n```\n")
    if objects:
        shelf_n = sum(1 for o in objects if o.get("source") == "shelf")
        lines.append(f"OBJECTS: {len(objects)} ({shelf_n} shelf, {len(objects) - shelf_n} modeled)")
    lines.append("REPORT: " + rep)
    print("\n".join(lines))
    return 0 if ok else 2


SYS_BOB = (
    "3D modelling agent on Linux. Use `run`: one command per call, no pipes, no redirects, "
    "cwd paths only. CLIs: bob (`bob spec`, `bob eval`/`bob render`; script = parts + "
    "materials + camera + render), sculta (`sculta spec`), python3, ls, cat, head, mkdir, "
    "cp, mv. The work dir is the only readable and writable path. Verify outputs, reply DONE."
)

CONTRACT_BOB = (
    "Standing contract for every job (sculta + bob stack, no Blender): "
    "1. Write plan.md first: each object and size, parts, materials, camera. "
    "2. Neither sculta nor bob can import GLB/glTF, so shelf models cannot be used — "
    "model every object with bob/sculta scripts (`bob spec`, `bob spec materials`, "
    "`bob spec scene`, `sculta spec`). "
    "3. Render a PERSPECTIVE camera view, not isometric: "\
    "camera(at=(..,..),look=(..,..),fov=40) + render(size=(1280,960),spp=64), then "
    "`bob eval --scene --render out/render.png --out scene.glb model.bob`. "
    "4. Deliver scene.glb (editable scene, all parts) and out/render.png, both verified "
    "(open the PNG or check its size). "
    "5. Write scene.json: JSON list of {name, source: \"modeled\", verts, tris, materials} "
    "per part — get counts from `bob eval --json`/`--full` output, do not guess."
)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("goal")
    ap.add_argument("--dir", default=os.getcwd())
    ap.add_argument("--steps", type=int, default=40)
    ap.add_argument("--model", default="gpt-6.3-astra")
    ap.add_argument("--tools", default=",".join(DEFAULT_TOOLS))
    ap.add_argument("--stack", choices=["ba", "bob"], default="ba")
    ap.add_argument("--quiet", action="store_true")
    a = ap.parse_args()
    workdir = os.path.abspath(a.dir)
    os.makedirs(workdir, exist_ok=True)
    abi = landlock_abi()
    if abi <= 0:
        sys.exit("landlock unavailable on this kernel; refusing to run unsandboxed")
    if abi < 4:
        sys.exit("landlock ABI < 4: no TCP restriction, refusing to run")
    if a.stack == "bob":
        a.tools = "bob,sculta,python3,ls,cat,mkdir,cp,mv,head"
    allowed = [t.strip() for t in a.tools.split(",") if t.strip()]
    ssh_t0 = time.time()
    cmds = []
    before = snapshot(workdir)
    contract = CONTRACT_BOB if a.stack == "bob" else CONTRACT
    sysmsg = SYS if a.stack == "ba" else SYS_BOB
    msgs = [{"role": "system", "content": sysmsg},
            {"role": "user", "content": contract},
            {"role": "user", "content": a.goal}]
    final = ""
    steps = 0
    for step in range(a.steps):
        steps = step + 1
        d = call(msgs, a.model)
        m = d["choices"][0]["message"]
        msgs.append(m)
        tcs = m.get("tool_calls") or []
        final = m.get("content") or ""
        if not a.quiet:
            print(f"[{step}] {final[:180]} | calls={len(tcs)} | in={d.get('usage', {}).get('prompt_tokens')}")
        if not tcs:
            if "DONE" in final.upper():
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
            ts = time.time()
            res = run_tool(cmd, workdir, allowed, abi)
            try:
                argv = shlex.split(cmd)
            except Exception:
                argv = []
            ex = res.rsplit("[exit ", 1)[-1].split("]")[0] if "[exit " in res else "-"
            cmds.append({"step": step, "command": cmd, "argv": argv,
                         "seconds": time.time() - ts, "exit": ex})
            if not a.quiet:
                print("    -> " + res.replace("\n", " ")[:220])
            msgs.append({"role": "tool", "tool_call_id": tc["id"], "content": res})
    print("FINAL:", final)
    return report(workdir, before, final, steps, a.model, a.goal, cmds, time.time() - ssh_t0)


if __name__ == "__main__":
    sys.exit(main())

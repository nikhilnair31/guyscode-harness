#!/usr/bin/env python3
"""Propshop — layered, Shelf-first scene pipeline.

Goal -> relay model writes a shopping list -> harness searches Shelf -> previews
are sent back to the model to pick (it sees the thumbnails) -> harness pulls and
places the chosen models -> the model only models what Shelf lacks -> render ->
scene.blend.  Only three places need the model; everything between is code.

usage: propshop "goal" [--dir DIR] [--rounds 3] [--model gpt-6.3-astra]
"""
import argparse, base64, hashlib, json, math, os, re, shutil, subprocess, sys, time, urllib.parse, urllib.request

SHELF = "http://127.0.0.1:8041"
BASE = "https://api.guyscode.com/v1"
ENV_FILE = os.path.expanduser("~/.hermes/.env")
DEFAULT_MODEL = "gpt-6.3-astra"
USABLE_EXT = (".glb", ".gltf")  # .gltf packs are converted to a single .glb on fetch
CANDIDATES = 6


def api_key():
    k = os.environ.get("GUYSCODE_API_KEY")
    if k:
        return k
    for line in open(ENV_FILE):
        if line.startswith("GUYSCODE_API_KEY="):
            return line.split("=", 1)[1].strip()
    sys.exit("GUYSCODE_API_KEY missing")


KEY = api_key()


def _http(url, timeout=60):
    req = urllib.request.Request(url)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def shelf_json(path):
    return json.loads(_http(SHELF + path))


def relay(messages, tools=None, model=DEFAULT_MODEL, max_tokens=1500, timeout=300):
    body = {"model": model, "messages": messages, "max_tokens": max_tokens}
    if tools:
        body["tools"] = tools
    data = json.dumps(body).encode()
    last = None
    for a in range(8):
        req = urllib.request.Request(BASE + "/chat/completions", data=data,
                                     headers={"Authorization": "Bearer " + KEY,
                                              "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.load(r)
        except Exception as e:
            last = e
            time.sleep(min(15, 2 * (a + 1)))
    raise last


def reply_text(messages, **kw):
    d = relay(messages, **kw)
    return (d["choices"][0]["message"].get("content") or "").strip()


def json_block(text):
    m = re.search(r"```(?:json)?\s*(.*?)```", text, re.S)
    if m:
        text = m.group(1)
    i, j = text.find("["), text.rfind("]")
    k, l = text.find("{"), text.rfind("}")
    if i != -1 and (k == -1 or i < k):
        return json.loads(text[i:j + 1])
    if k != -1:
        return json.loads(text[k:l + 1])
    raise ValueError("no json in reply: " + text[:200])


# ------------------------------------------------------------------ stage 1: list
SLOTS = ["center", "left", "right", "back-center", "back-left", "back-right",
         "front-center", "front-left", "front-right"]

LIST_SYS = (
    "You plan 3D scenes. Reply with ONLY a JSON array. Each entry: "
    '{"name": short_slug, "query": "2-4 word Shelf search query", "count": 1, '
    '"place": "floor" | "on:<other name>" | "front:<other name>", '
    '"slot": one of ' + ", ".join(SLOTS) + ", "
    '"size_m": [x, y, z] or null, "note": "one line: look, colours, style"}'
)


def stage_list(goal, model, workdir):
    msgs = [{"role": "system", "content": LIST_SYS},
            {"role": "user", "content": "Scene goal: " + goal}]
    items = json_block(reply_text(msgs, model=model))
    for it in items:
        it["count"] = int(it.get("count") or 1)
        it["status"] = "pending"
    json.dump(items, open(os.path.join(workdir, "shopping.json"), "w"), indent=2)
    return items


# ---------------------------------------------------------------- stage 2: search
def usable_id(aid, cache):
    """True when Shelf can hand over a GLB/glTF file for this id."""
    if aid in cache:
        return cache[aid]
    ok = False
    try:
        fi = shelf_json("/api/fileinfo/" + urllib.parse.quote(aid, safe=""))
        names = [f.get("name", "") for f in (fi.get("files") or [])] or [fi.get("filename", "")]
        ok = any(n.lower().endswith(USABLE_EXT) for n in names if n)
    except Exception:
        ok = False
    cache[aid] = ok
    return ok


def stage_search(items, workdir, cache):
    os.makedirs(os.path.join(workdir, "previews"), exist_ok=True)
    for it in items:
        if it.get("cands"):
            continue
        got, seen = [], set()
        queries = [it["query"], it["name"].replace("_", " "),
                   it["name"].replace("_", " ").split()[0]]
        for q in queries:
            if len(got) >= 4:
                break
            try:
                d = shelf_json("/api/find?" + urllib.parse.urlencode(
                    {"q": q, "kind": "model", "n": 24, "sort": "relevance"}))
            except Exception as e:
                it["search_error"] = str(e)
                continue
            for row in d.get("items", []):
                aid = row.get("id")
                if not aid or aid in seen:
                    continue
                seen.add(aid)
                if not usable_id(aid, cache):
                    continue
                got.append({"id": aid, "name": row.get("name", ""), "source": row.get("source", ""),
                            "sub": row.get("sub", ""), "license": row.get("license", ""),
                            "quality": row.get("quality"), "downloads": row.get("downloads")})
                if len(got) >= CANDIDATES:
                    break
        # preview thumbnails -> jpeg (cheap for the relay model)
        for i, c in enumerate(got):
            try:
                raw = _http(SHELF + "/api/thumb/" + urllib.parse.quote(c["id"], safe=""), timeout=30)
                from PIL import Image
                import io
                im = Image.open(io.BytesIO(raw)).convert("RGB")
                im.thumbnail((256, 256))
                p = os.path.join(workdir, "previews",
                                 f"{i}_{hashlib.sha1(c['id'].encode()).hexdigest()[:8]}.jpg")
                im.save(p, "JPEG", quality=70)
                c["preview"] = os.path.relpath(p, workdir)
            except Exception as e:
                c["preview"] = None
                c["preview_error"] = str(e)
        it["cands"] = got
    json.dump(items, open(os.path.join(workdir, "shopping.json"), "w"), indent=2)
    return items


# ------------------------------------------------------------------ stage 3: pick
PICK_SYS = (
    "You pick 3D assets for one scene from candidate preview images. You see every item's "
    "candidates together: choose a visually COHESIVE set (same era, same material family, same "
    "colour palette, similar realism; no clash of art style). Answer ONLY with JSON: "
    '{"picks": {"<item name>": <0-based index> | "model"}} — "model" only when no candidate fits. '
    "Prefer the set that looks like it belongs in one room."
)


def _img_b64(workdir, rel):
    return "data:image/jpeg;base64," + base64.b64encode(
        open(os.path.join(workdir, rel), "rb").read()).decode()


def stage_pick(items, workdir, model, scene_notes):
    """One call: the relay model sees every item's candidates at once and picks a cohesive set."""
    todo = [it for it in items if (it.get("cands") or []) and not it.get("pick")]
    if not todo:
        return items
    content = [{"type": "text", "text":
                f"Scene goal: {scene_notes}\nPick one candidate per item. Keep the set visually cohesive."}]
    for it in todo:
        content.append({"type": "text", "text":
                        f"\nITEM {it['name']} (search: {it['query']}"
                        + (f", size {it['size_m']} m" if it.get("size_m") else "")
                        + f"): {it.get('note', '')}"})
        for i, c in enumerate(it["cands"]):
            content.append({"type": "text", "text": f"  [{i}] {c['id']} — {c['name']} ({c['source']})"})
            if c.get("preview"):
                content.append({"type": "image_url", "image_url": {"url": _img_b64(workdir, c["preview"])}})
    picks = {}
    try:
        ans = json_block(reply_text([{"role": "system", "content": PICK_SYS},
                                     {"role": "user", "content": content}], model=model, max_tokens=1200))
        picks = ans.get("picks") or {}
    except Exception as e:
        print("[pick] joint pick failed:", e)
    for it in items:
        cands = it.get("cands") or []
        if it.get("pick"):
            continue
        p = picks.get(it["name"], picks.get(it["name"].replace("_", " ")))
        if isinstance(p, int) and 0 <= p < len(cands):
            it["pick"] = cands[p]["id"]
            it["pick_name"] = cands[p]["name"]
        else:
            it["pick"] = "model"
    json.dump(items, open(os.path.join(workdir, "shopping.json"), "w"), indent=2)
    return items


# ----------------------------------------------------------------- stage 4: fetch
def slug(s):
    return re.sub(r"[^a-z0-9]+", "_", s.lower()).strip("_")


def to_glb(data, dest, tmpdir):
    """Ensure dest is a single-file .glb. Unzips packs and packs .gltf (+bin/textures)."""
    if data[:4] == b"glTF":
        open(dest, "wb").write(data)
        return True
    import io, zipfile
    if data[:2] == b"PK":
        os.makedirs(tmpdir, exist_ok=True)
        try:
            zipfile.ZipFile(io.BytesIO(data)).extractall(tmpdir)
        except Exception:
            return False
        for base, _dirs, files in os.walk(tmpdir):
            for f in files:
                if f.lower().endswith(".glb"):
                    open(dest, "wb").write(open(os.path.join(base, f), "rb").read())
                    return True
        for base, _dirs, files in os.walk(tmpdir):
            for f in files:
                if f.lower().endswith(".gltf"):
                    # packs usually nest the .bin and textures/ one folder down: flatten
                    for b2, _ds, fs2 in os.walk(tmpdir):
                        for f2 in fs2:
                            src = os.path.join(b2, f2)
                            if src == os.path.join(base, f) or ".gltf" in src:
                                continue
                            if f2.lower().endswith(".bin"):
                                shutil.copy2(src, os.path.join(base, f2))
                            elif os.path.basename(b2).lower() == "textures":
                                os.makedirs(os.path.join(base, "textures"), exist_ok=True)
                                shutil.copy2(src, os.path.join(base, "textures", f2))
                    r = subprocess.run(["npx", "-y", "@gltf-transform/cli@4.5.1", "copy",
                                        f, dest], cwd=base, capture_output=True, text=True,
                                       timeout=240)
                    if r.returncode == 0 and os.path.exists(dest) and os.path.getsize(dest) > 500:
                        return True
        return False
    return False


def stage_fetch(items, workdir):
    adir = os.path.join(workdir, "assets")
    os.makedirs(adir, exist_ok=True)
    for it in items:
        if it.get("pick") == "model" or not it.get("pick"):
            it["status"] = "model"
            continue
        aid = it["pick"]
        ext = ".gltf" if aid.endswith(".gltf") else ".glb"
        base = slug(it["name"]) + "_" + str(it.get("idx", items.index(it)))
        dest = os.path.join(adir, base + ".glb")
        if not os.path.exists(dest):
            try:
                data = _http(SHELF + "/api/download/" + urllib.parse.quote(aid, safe=""), timeout=180)
                tmp = os.path.join(adir, ".tmp_" + base)
                if not to_glb(data, dest, tmp):
                    it["status"] = "model"
                    it["fetch_error"] = "no usable glb from " + aid
                    continue
            except Exception as e:
                it["status"] = "model"
                it["fetch_error"] = str(e)
                continue
        it["asset"] = os.path.relpath(dest, workdir)
        it["status"] = "shelf"
    json.dump(items, open(os.path.join(workdir, "shopping.json"), "w"), indent=2)
    return items


# ------------------------------------------------------------------ stage 5: gaps
GAP_SYS = (
    "You are a 3D modeller writing a Bob-Pipe script (Z up, metres, degrees, no camera needed). "
    "Cheat sheet: `name = box(sx,sy,sz) | cyl(r,h,z0=) | sphere(r) | cone(r0,r1,h)`; combine with "
    "`+` (add), `-` (cut), `bevel(vertical,w)`, `smooth(angle=35)`; place with `at=(x,y,z)` or "
    "`z0=`, `rot=(rx,ry,rz)`; materials `mat(\"wood\"|\"plastic\"|\"ceramic\"|\"steel\"|\"fabric\"|"
    "\"glass\"|\"rubber\")`; `[e for e in xs]` repeats; the last part is what exports. Write the "
    "script to the EXACT .bob filename named in the ask, then run "
    "`bob eval --out assets/<name>.glb <name>.bob`. ONE plain command per call: no pipes, no "
    "semicolons, no redirects. Real size in metres. Reply DONE when the .glb exists."
)


def _run(cmd, cwd, allowed, timeout=300):
    import shlex
    if any(ch in cmd for ch in "|;&><`"):
        return "REFUSED: no pipes, redirects or chains; send one plain command per call. [exit 2]", 2
    argv = shlex.split(cmd)
    p = subprocess.run(argv, cwd=cwd, capture_output=True, text=True, timeout=timeout)
    return (p.stdout or "") + (p.stderr or ""), p.returncode


def stage_gaps(items, workdir, model, max_steps=12):
    """The relay model writes bob scripts only for the objects Shelf lacks."""
    tools = [{"type": "function", "function": {
        "name": "run", "description": "Run one command in the work directory.",
        "parameters": {"type": "object", "properties": {"command": {"type": "string"}},
                       "required": ["command"]}}}]
    allowed = ["bob", "sculta", "python3", "ls", "cat", "mkdir", "cp", "mv", "head"]
    for it in items:
        if it.get("status") != "model":
            continue
        name = slug(it["name"])
        dest = os.path.join(workdir, "assets", name + ".glb")
        if os.path.exists(dest):
            it["asset"] = os.path.relpath(dest, workdir)
            it["status"] = "modeled"
            continue
        goal = (f"Model: {it['name']}. Search query that found nothing: {it['query']}. "
                f"Size: {it.get('size_m')} m. Note: {it.get('note', '')}. "
                f"Write {name}.bob and export to assets/{name}.glb.")
        msgs = [{"role": "system", "content": GAP_SYS}, {"role": "user", "content": goal}]
        for _ in range(max_steps):
            d = relay(msgs, tools=tools, model=model, max_tokens=2000)
            m = d["choices"][0]["message"]
            msgs.append(m)
            tcs = m.get("tool_calls") or []
            if not tcs:
                if "DONE" in (m.get("content") or "").upper():
                    break
                msgs.append({"role": "user", "content": "Continue with the run tool, or reply DONE."})
                continue
            for tc in tcs:
                try:
                    cmd = json.loads(tc["function"]["arguments"]).get("command", "")
                except Exception:
                    cmd = ""
                if cmd.split()[:1] and cmd.split()[0] in allowed and not cmd.startswith(("/", "~")):
                    try:
                        out, rc = _run(cmd, workdir, allowed, timeout=240)
                    except Exception as e:
                        out, rc = str(e), 1
                else:
                    out, rc = "REFUSED: use " + ", ".join(allowed), 2
                msgs.append({"role": "tool", "tool_call_id": tc["id"],
                             "content": (out[-3000:] or "(no output)") + f"\n[exit {rc}]"})
        if not os.path.exists(dest):
            scribe = os.path.join(workdir, name + ".bob")
            if os.path.exists(scribe):  # model wrote the script but forgot the export
                try:
                    _run(f"bob eval --out assets/{name}.glb {name}.bob", workdir, allowed, timeout=240)
                except Exception:
                    pass
        if os.path.exists(dest):
            it["asset"] = os.path.relpath(dest, workdir)
            it["status"] = "modeled"
        else:
            it["status"] = "missing"
    json.dump(items, open(os.path.join(workdir, "shopping.json"), "w"), indent=2)
    return items


# ---------------------------------------------------------------- glb bbox helpers
def glb_bbox(path):
    """World-ish axis aligned bounds of a .glb (node transforms + accessor min/max)."""
    b = open(path, "rb").read()
    clen = int.from_bytes(b[12:16], "little")
    g = json.loads(b[20:20 + clen])
    nodes = g.get("nodes", [])
    lo = [float("inf")] * 3
    hi = [float("-inf")] * 3

    def walk(i, scale=(1, 1, 1)):
        n = nodes[i]
        s = list(scale)
        if "scale" in n:
            s = [s[k] * n["scale"][k] for k in range(3)]
        if "matrix" in n:
            m = n["matrix"]
            s = [s[k] * (m[0] ** 2 + m[1] ** 2 + m[2] ** 2) ** 0.5 for k in range(3)]
        if "mesh" in n:
            for p in g["meshes"][n["mesh"]].get("primitives", []):
                acc = g["accessors"][p["attributes"]["POSITION"]]
                if "min" in acc and "max" in acc:
                    for k in range(3):
                        a, c = acc["min"][k] * s[k], acc["max"][k] * s[k]
                        lo[k] = min(lo[k], a)
                        hi[k] = max(hi[k], c)
        for ch in n.get("children", []):
            walk(ch, s)

    for r in g.get("scenes", [{}])[g.get("scene", 0)].get("nodes", []):
        walk(r)
    if lo[0] == float("inf"):
        return (0, 0, 0), (0, 0, 0)
    # glTF is Y-up; the scene is Z-up (x, y, z)_gltf -> (x, -z, y)
    lo_z = (lo[0], -hi[2], lo[1])
    hi_z = (hi[0], -lo[2], hi[1])
    return lo_z, hi_z


def glb_stats(path):
    b = open(path, "rb").read()
    clen = int.from_bytes(b[12:16], "little")
    g = json.loads(b[20:20 + clen])
    tris = 0
    for m in g.get("meshes", []):
        for p in m.get("primitives", []):
            if "indices" in p:
                tris += g["accessors"][p["indices"]]["count"] // 3
            else:
                tris += g["accessors"][p["attributes"]["POSITION"]]["count"] // 3
    verts = sum(g["accessors"][p["attributes"]["POSITION"]]["count"]
                for m in g.get("meshes", []) for p in m.get("primitives", []))
    mats = [m.get("name", "mat") for m in g.get("materials", [])]
    return verts, tris, mats


def stage_layout(items, workdir):
    """Deterministic placement. Each item gets a world target (bbox-centre xy, bottom z) and a
    Z rotation; siblings sharing a parent's top face are spread along x."""
    for i, it in enumerate(items):
        it["idx"] = i
    boxes = {}
    for it in items:
        if it.get("asset"):
            lo, hi = glb_bbox(os.path.join(workdir, it["asset"]))
            size = it.get("size_m")
            if size and it.get("status") in ("modeled", "model"):
                got = max(hi[0] - lo[0], hi[1] - lo[1], hi[2] - lo[2])
                want = max(size)
                if got > want * 3 or got < want * 0.25:
                    it["status"] = "rejected_scale"
                    it["scale_problem"] = f"model is {got:.2f} m vs {want:.2f} m asked"
                    continue
            it["bbox"] = [list(lo), list(hi)]
            it.setdefault("rot", 0.0)
            it.setdefault("rot0", it["rot"])
            boxes[slug(it["name"])] = it

    def resolve(it, depth=0):
        if it.get("target") is not None:
            return it["target"]
        lo, hi = it["bbox"]
        kind, _, ref = (it.get("place") or "floor").strip().partition(":")
        ref = slug(ref.strip()) if ref else ""
        if kind in ("on", "front") and ref in boxes and depth < 6:
            parent = boxes[ref]
            resolve(parent, depth + 1)
            plo, phi = parent["bbox"]
            ptx, pty, ptz = parent["target"]
            pcx, pcy = ptx, pty
            pw, pd = phi[0] - plo[0], phi[1] - plo[1]
            slot = (it.get("slot") or "center").lower()
            fx = {"left": -0.42, "front-left": -0.30, "back-left": -0.30,
                  "right": 0.42, "front-right": 0.30, "back-right": 0.30}.get(slot, 0.0)
            fy = {"back-center": 0.26, "back-left": 0.26, "back-right": 0.26,
                  "front-center": -0.26, "front-left": -0.26, "front-right": -0.26}.get(slot, 0.0)
            if kind == "on":
                it["target"] = [pcx + pw * fx, pcy + pd * fy, ptz + (phi[2] - plo[2])]
            else:
                it["target"] = [pcx - pw * 0.55, pcy - pd / 2 - 0.06 - (hi[1] - lo[1]) / 2, 0.0]
        else:
            it["target"] = [0.0, 0.0, 0.0]
        return it["target"]

    for it in items:
        if it.get("bbox"):
            resolve(it)

    # spread siblings on the same parent's top face along x
    groups = {}
    for it in items:
        if it.get("bbox") and (it.get("place") or "").startswith("on:"):
            groups.setdefault(slug(it["place"].partition(":")[2]), []).append(it)
    for _parent, kids in groups.items():
        if any((k.get("slot") or "").strip() for k in kids):
            continue  # explicit slots win over the automatic left-to-right spread
        kids.sort(key=lambda k: (k["bbox"][1][0] - k["bbox"][0][0]), reverse=True)
        total = sum(k["bbox"][1][0] - k["bbox"][0][0] for k in kids) + 0.04 * (len(kids) - 1)
        cur = -total / 2
        for k in kids:
            w = k["bbox"][1][0] - k["bbox"][0][0]
            tx, ty, tz = k["target"]
            k["target"] = [cur + w / 2, ty, tz]
            cur += w + 0.04

    layout = []
    for it in items:
        if not it.get("bbox"):
            continue
        lo, hi = it["bbox"]
        cx, cy = (lo[0] + hi[0]) / 2, (lo[1] + hi[1]) / 2
        th = math.radians(it.get("rot") or 0)
        rx = math.cos(th) * cx - math.sin(th) * cy
        ry = math.sin(th) * cx + math.cos(th) * cy
        tx, ty, tz = it["target"]
        it["loc"] = [tx - rx, ty - ry, tz - lo[2]]
        layout.append({"name": it["name"], "asset": it["asset"], "loc": it["loc"],
                       "rot": it.get("rot") or 0.0, "target": it["target"],
                       "source": it["status"],
                       "shelf_id": it.get("pick") if it["status"] == "shelf" else None})
    json.dump(layout, open(os.path.join(workdir, "layout.json"), "w"), indent=2)
    return layout


def _camera_at(frame, cam):
    """Perspective camera position from frame bounds + {az, el, mult} degrees."""
    c = math.radians(cam["az"])
    e = math.radians(cam["el"])
    dist = frame["radius"] * cam["mult"]
    d = (math.cos(e) * math.cos(c), -math.cos(e) * math.sin(c), math.sin(e))
    look = [frame["cx"], frame["cy"], frame["zmid"]]
    at = [look[0] + dist * d[0], look[1] + dist * d[1], look[2] + dist * d[2]]
    return at, [round(v, 3) for v in at], [round(v, 3) for v in look]


ASSEMBLE_JS = r"""
const ASSETS = __ASSETS__;
const CAM = __CAM__;

function newObjects(fn) {
  const before = new Set(Array.from(bpy.data.objects).map(o => o.name));
  fn();
  return Array.from(bpy.data.objects).map(o => o.name).filter(n => !before.has(n));
}

for (const a of ASSETS) {
  const added = newObjects(() => bpy.ops.import_scene.gltf({filepath: a.asset}));
  const emp = D.objects.new("item_" + a.name, null);
  C.collection.objects.link(emp);
  for (const n of added) {
    const o = D.objects[n];
    if (o.parent === null) {
      const mw = o.matrix_world.copy();
      o.parent = emp;
      o.matrix_world = mw;
    }
  }
  emp.rotation_euler.z = (a.rot || 0) * Math.PI / 180;
  emp.location = a.loc;
}

// floor
const z0 = CAM.zmin;
const gm = D.meshes.new("floor");
gm.from_pydata([[-9, -9, z0], [9, -9, z0], [9, 9, z0], [-9, 9, z0]], [], [[0, 1, 2, 3]]);
const go = D.objects.new("floor", gm);
C.collection.objects.link(go);
const gmat = D.materials.new("studio_floor");
gmat.use_nodes = true;
gmat.node_tree.nodes["Principled BSDF"].inputs["Base Color"].default_value = [0.32, 0.32, 0.33, 1];
gmat.node_tree.nodes["Principled BSDF"].inputs["Roughness"].default_value = 0.85;
gm.materials.append(gmat);

// lights
const LIGHTS = [
  {name: "key", at: [CAM.look[0] + 2.6, CAM.look[1] - 2.8, CAM.zmax + 2.4], power: 900, size: 2.2},
  {name: "fill", at: [CAM.look[0] - 3.2, CAM.look[1] - 1.6, CAM.zmax + 1.2], power: 320, size: 3.0},
  {name: "rim", at: [CAM.look[0] - 0.8, CAM.look[1] + 3.0, CAM.zmax + 2.0], power: 500, size: 1.8},
];
for (const L of LIGHTS) {
  const ld = D.lights.new(L.name, "AREA");
  ld.energy = L.power;
  ld.size = L.size;
  const lo = D.objects.new(L.name, ld);
  C.collection.objects.link(lo);
  lo.location = L.at;
  const d = new Vector(CAM.look).sub(new Vector(L.at));
  lo.rotation_mode = "QUATERNION";
  lo.rotation_quaternion = d.to_track_quat("-Z", "Y");
}

// world
let w = C.scene.world || D.worlds.new("World");
C.scene.world = w;
w.use_nodes = true;
w.node_tree.nodes["Background"].inputs[0].default_value = [0.055, 0.06, 0.07, 1];
w.node_tree.nodes["Background"].inputs[1].default_value = 1.0;

// camera (perspective)
const cd = D.cameras.new("Camera");
cd.lens = CAM.lens;
const co = D.objects.new("Camera", cd);
C.collection.objects.link(co);
co.location = CAM.at;
const look = new Vector(CAM.look).sub(new Vector(CAM.at));
co.rotation_mode = "QUATERNION";
co.rotation_quaternion = look.to_track_quat("-Z", "Y");
C.scene.camera = co;

// render settings
C.scene.render.engine = "CYCLES";
C.scene.cycles.device = "CPU";
C.scene.cycles.samples = 48;
C.scene.cycles.use_denoising = true;
C.scene.render.resolution_x = 1280;
C.scene.render.resolution_y = 720;
C.scene.render.resolution_percentage = 100;
C.scene.render.filepath = "out/render.png";
return {objects: Array.from(bpy.data.objects).length};
"""


def stage_build(items, workdir, cam):
    layout = stage_layout(items, workdir)
    xs, ys, zs = [], [], []
    for it in items:
        if it.get("bbox") and it.get("target"):
            (lo, hi), t = it["bbox"], it["target"]
            w, d = hi[0] - lo[0], hi[1] - lo[1]
            th = math.radians(it.get("rot") or 0)
            span = abs(w * math.cos(th)) + abs(d * math.sin(th))
            span2 = abs(w * math.sin(th)) + abs(d * math.cos(th))
            xs += [t[0] - span / 2, t[0] + span / 2]
            ys += [t[1] - span2 / 2, t[1] + span2 / 2]
            zs += [t[2], t[2] + (hi[2] - lo[2])]
    if not xs:
        raise SystemExit("nothing to assemble")
    frame = {"cx": round((min(xs) + max(xs)) / 2, 3), "cy": round((min(ys) + max(ys)) / 2, 3),
             "zmin": round(min(zs), 3), "zmax": round(max(zs), 3), "zmid": round((min(zs) + max(zs)) / 2, 3),
             "radius": round(max(max(xs) - min(xs), max(ys) - min(ys), (max(zs) - min(zs)) * 1.6) / 2, 3)}
    cam_at, at, look = _camera_at(frame, cam)
    cam_args = dict(frame, at=at, look=look, lens=cam.get("lens", 35))
    js = ASSEMBLE_JS.replace("__ASSETS__", json.dumps(
        [{"name": slug(a["name"]), "asset": os.path.join(workdir, a["asset"]),
          "loc": [round(v, 4) for v in a["loc"]], "rot": a["rot"]} for a in layout])).replace(
        "__CAM__", json.dumps(cam_args))
    open(os.path.join(workdir, "assemble.js"), "w").write(js)
    os.makedirs(os.path.join(workdir, "out"), exist_ok=True)
    steps = ["ba session.reset --width 1280 --height 720",
             f"ba script.run --path assemble.js --root {workdir}",
             "ba session.save --path scene.blend",
             f"ba render.frame --path {os.path.join(workdir, 'out', 'render.png')} --preset scene --attach none"]
    for cmd in steps:
        t = time.time()
        pr = subprocess.run(cmd.split(), cwd=workdir, capture_output=True, text=True, timeout=900)
        out = (pr.stdout or "") + (pr.stderr or "")
        print(f"[build] {cmd[:52]:52s} {time.time() - t:6.1f}s exit {pr.returncode} :: {out.strip()[-140:]}")
        if pr.returncode != 0:
            raise SystemExit("build step failed: " + cmd)
    objs = []
    for it in items:
        if not it.get("asset") or not it.get("bbox"):
            continue
        v, t, mats = glb_stats(os.path.join(workdir, it["asset"]))
        objs.append({"name": it["name"], "source": "shelf" if it["status"] == "shelf" else "modeled",
                     "shelf_id": it.get("pick") if it["status"] == "shelf" else None,
                     "url": _shelf_url(it["pick"]) if it["status"] == "shelf" else None,
                     "verts": v, "tris": t, "materials": mats, "asset": it["asset"],
                     "at": [round(x, 3) for x in it.get("target", [0, 0, 0])],
                     "rot": it.get("rot") or 0.0})
    json.dump(objs, open(os.path.join(workdir, "scene.json"), "w"), indent=2)
    write_report(workdir, items, objs, frame, cam)
    return objs, frame


def _shelf_url(aid):
    try:
        d = shelf_json("/api/fileinfo/" + urllib.parse.quote(aid, safe=""))
        return d.get("page_url") or ""
    except Exception:
        return ""


def write_report(workdir, items, objs, frame, cam):
    tv = sum(o["verts"] for o in objs)
    tt = sum(o["tris"] for o in objs)
    sn = sum(1 for o in objs if o["source"] == "shelf")
    lines = ["# Scene report", "",
             f"- Objects: {len(objs)} ({sn} pulled from Shelf, {len(objs) - sn} modeled)",
             f"- Geometry: {tv} verts, {tt} tris",
             f"- Camera: perspective, lens {cam.get('lens', 35)} mm, az {cam['az']} el {cam['el']}",
             f"- Frame: {frame}", "",
             "## Objects", "",
             "| name | source | shelf id | url | verts | tris | materials | at (x,y,z) | rot |",
             "| --- | --- | --- | --- | --- | --- | --- | --- | --- |"]
    for o in objs:
        lines.append(f"| {o['name']} | {o['source']} | {o.get('shelf_id') or ''} | "
                     f"{o.get('url') or ''} | {o['verts']} | {o['tris']} | "
                     f"{', '.join(o['materials'])} | {o['at']} | {o['rot']} |")
    lines += ["", "## Items", ""]
    for it in items:
        lines.append(f"- {it['name']} — pick: {it.get('pick')} — status: {it.get('status')}")
    open(os.path.join(workdir, "scene-report.md"), "w").write("\n".join(lines) + "\n")


REFINE_SYS = (
    "You review a 3D render of a scene assembled from models. You get the image, a JSON list of "
    "objects (name, size_m, position = [centre_x, centre_y, bottom_z] metres, rot = degrees around "
    "Z) and the count of overlapping pairs / floating items. Reply ONLY with JSON: "
    '{"ok": true} ONLY when nothing overlaps or floats and every object sits where it belongs, or '
    '{"ok": false, "notes": "one line", "fixes": [{"name": str, "dx": m, "dy": m, "rot": deg}], '
    '"camera": {"az": deg, "el": deg, "mult": num}}. '
    "Only horizontal moves and Z rotations are applied: dx,dy are clamped to +/-0.35 m per round, "
    "rot snaps to 15 degrees and never drifts more than 45 degrees from the slot pose, height is "
    "fixed by the slot. So move objects apart in x/y and turn them to face the camera; fix camera "
    "az/el/mult to stop cropping or occlusion. Be decisive: 3 rounds is the budget."
)


def _footprint(it):
    """World AABB (x0, x1, y0, y1, z0, z1) after Z rotation."""
    (lo, hi), t = it["bbox"], it["target"]
    w, d, h = hi[0] - lo[0], hi[1] - lo[1], hi[2] - lo[2]
    th = math.radians(it.get("rot") or 0)
    sw = abs(w * math.cos(th)) + abs(d * math.sin(th))
    sd = abs(w * math.sin(th)) + abs(d * math.cos(th))
    return (t[0] - sw / 2, t[0] + sw / 2, t[1] - sd / 2, t[1] + sd / 2, t[2], t[2] + h)


def _defects(items):
    """Deterministic quality score: (collisions, floating/sunk items)."""
    live = [it for it in items if it.get("bbox") and it.get("target")]
    cols = 0
    eps = 0.01
    for i in range(len(live)):
        for j in range(i + 1, len(live)):
            a, b = _footprint(live[i]), _footprint(live[j])
            if (min(a[1], b[1]) - max(a[0], b[0]) > eps and
                    min(a[3], b[3]) - max(a[2], b[2]) > eps and
                    min(a[5], b[5]) - max(a[4], b[4]) > eps):
                cols += 1
    by = {slug(it["name"]): it for it in live}
    floats = 0
    for it in live:
        kind, _, ref = (it.get("place") or "floor").partition(":")
        if kind == "on" and slug(ref) in by:
            p = by[slug(ref)]
            want = p["target"][2] + (p["bbox"][1][2] - p["bbox"][0][2])
            if abs(it["target"][2] - want) > 0.02:
                floats += 1
        elif it["target"][2] < -0.01:
            floats += 1
    return cols, floats


def stage_refine(items, workdir, model, cam, max_rounds=3):
    """Build -> render -> the relay model looks at it -> apply CLAMPED deltas -> repeat.
    Keeps the best-scoring round and rebuilds it at the end."""
    objs, frame = [], None
    best = None  # (score, items_snapshot, cam_snapshot)
    for rnd in range(max_rounds + 1):
        objs, frame = stage_build(items, workdir, cam)
        sc = _defects(items)
        if best is None or sc < best[0]:
            best = (sc, json.loads(json.dumps(items)), dict(cam))
        print(f"[refine] round {rnd}: defects collisions={sc[0]} floating={sc[1]}")
        if rnd == max_rounds or sc == (0, 0):
            break
        try:
            from PIL import Image
            im = Image.open(os.path.join(workdir, "out/render.png")).convert("RGB")
            im.thumbnail((896, 896))
            small = os.path.join(workdir, "out", "review.jpg")
            im.save(small, "JPEG", quality=80)
            b64 = "data:image/jpeg;base64," + base64.b64encode(open(small, "rb").read()).decode()
        except Exception as e:
            print("[refine] review image failed:", e)
            break
        stats = []
        for it in items:
            if not it.get("bbox"):
                continue
            lo, hi = it["bbox"]
            stats.append({"name": it["name"], "source": it["status"],
                          "size_m": [round(hi[k] - lo[k], 3) for k in range(3)],
                          "position": [round(v, 3) for v in it["target"]],
                          "rot": it.get("rot") or 0.0})
        content = [{"type": "text", "text": "Scene: " + workdir.split("/")[-1] + "\nObjects:\n"
                    + json.dumps(stats) + f"\nCamera: az {cam['az']} el {cam['el']} mult {cam['mult']}"
                    + f"\nKnown defects: {sc[0]} overlapping pairs, {sc[1]} floating/sunk items"},
                   {"type": "image_url", "image_url": {"url": b64}}]
        try:
            ans = json_block(reply_text([{"role": "system", "content": REFINE_SYS},
                                         {"role": "user", "content": content}], model=model, max_tokens=900))
        except Exception as e:
            print("[refine] review call failed:", e)
            break
        print(f"[refine] answer: ok={ans.get('ok')} notes={ans.get('notes', '')!r} "
              f"fixes={len(ans.get('fixes') or [])} cam={ans.get('camera')}")
        with open(os.path.join(workdir, "refine.log"), "a") as f:
            f.write(json.dumps({"round": rnd, "defects": sc, "stats": stats, "answer": ans}) + "\n")
        if ans.get("ok"):
            break
        by = {slug(it["name"]): it for it in items}
        applied = 0
        for f in ans.get("fixes") or []:
            it = by.get(slug(str(f.get("name", ""))))
            if not it or not it.get("target"):
                continue
            dx = max(-0.35, min(0.35, float(f.get("dx") or 0)))
            dy = max(-0.35, min(0.35, float(f.get("dy") or 0)))
            t = it["target"]
            it["target"] = [t[0] + dx, t[1] + dy, t[2]]
            # rotation: snap to 15 degrees, clamp, max 45 degrees total drift from the slot pose
            if f.get("rot"):
                d = max(-45.0, min(45.0, float(f["rot"])))
                base = float(it.get("rot0", it.get("rot") or 0))
                it["rot"] = max(base - 45.0, min(base + 45.0,
                                                 round((float(it.get("rot") or 0) + d) / 15.0) * 15.0))
            applied += 1
        cm = ans.get("camera") or {}
        if cm.get("az") is not None:
            cam["az"] = float(cm["az"]) % 360
        if cm.get("el") is not None:
            cam["el"] = max(8.0, min(65.0, float(cm["el"])))
        if cm.get("mult") is not None:
            cam["mult"] = max(1.3, min(3.5, float(cm["mult"])))
        json.dump(items, open(os.path.join(workdir, "shopping.json"), "w"), indent=2)
        if applied == 0 and not cm:
            break
    # rebuild the best round we saw if the last one was worse
    if best and _defects(items) > best[0]:
        items[:] = best[1]
        cam.clear()
        cam.update(best[2])
        json.dump(items, open(os.path.join(workdir, "shopping.json"), "w"), indent=2)
        print(f"[refine] restoring best round: defects={best[0]}")
        objs, frame = stage_build(items, workdir, cam)
    print(f"[refine] final defects={_defects(items)} cam={cam}")
    return objs, frame


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("goal")
    ap.add_argument("--dir", default=os.getcwd())
    ap.add_argument("--model", default=DEFAULT_MODEL)
    ap.add_argument("--rounds", type=int, default=3)
    a = ap.parse_args()
    wd = os.path.abspath(a.dir)
    os.makedirs(wd, exist_ok=True)
    sp = os.path.join(wd, "shopping.json")
    t0 = time.time()
    items = json.load(open(sp)) if os.path.exists(sp) else stage_list(a.goal, a.model, wd)
    print("items:", [(i["name"], i["query"], i["place"]) for i in items])
    items = stage_search(items, wd, {})
    print("candidates:", {i["name"]: len(i.get("cands") or []) for i in items})
    items = stage_pick(items, wd, a.model, a.goal)
    print("picks:", {i["name"]: i.get("pick") for i in items})
    items = stage_fetch(items, wd)
    print("fetched:", {i["name"]: i.get("status") for i in items})
    items = stage_gaps(items, wd, a.model)
    print("gaps:", {i["name"]: i.get("status") for i in items})
    cam = {"az": 55.0, "el": 24.0, "mult": 1.9, "lens": 35}
    objs, frame = stage_refine(items, wd, a.model, cam, max_rounds=a.rounds)
    print(f"built {len(objs)} objects in {time.time() - t0:.0f} s -> {wd}")


if __name__ == "__main__":
    main()

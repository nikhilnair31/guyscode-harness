#!/usr/bin/env python3
"""Shelfwright — layered, Shelf-first scene pipeline.

Goal -> relay model writes a shopping list -> harness searches Shelf -> previews
are sent back to the model to pick (it sees the thumbnails) -> harness pulls and
places the chosen models -> the model only models what Shelf lacks -> render ->
scene.blend.  Only three places need the model; everything between is code.

usage: shelfwright "goal" [--dir DIR] [--steps 40] [--model gpt-6.3-astra]
                      [--stage list|search|pick|fetch|build|all]
"""
import argparse, base64, hashlib, json, os, re, shutil, subprocess, sys, time, urllib.parse, urllib.request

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
LIST_SYS = (
    "You plan 3D scenes. Reply with ONLY a JSON array. Each entry: "
    '{"name": short_slug, "query": "2-4 word Shelf search query", "count": 1, '
    '"place": "floor" | "on:<other name>" | "front:<other name>", '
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
    "You pick assets for a 3D scene from preview images. Answer ONLY with JSON: "
    '{"pick": <0-based index>} or {"pick": "model"} when none of them fit the item. '
    "Prefer a clean, modern, photoreal asset that matches the scene's style, and drop "
    ".b3d/.skp sources. Judge from the pictures."
)


def _img_b64(workdir, rel):
    return "data:image/jpeg;base64," + base64.b64encode(
        open(os.path.join(workdir, rel), "rb").read()).decode()


def stage_pick(items, workdir, model, scene_notes):
    for it in items:
        cands = it.get("cands") or []
        if it.get("pick") or not cands:
            it["pick"] = it.get("pick") or "model"
            continue
        content = [{"type": "text", "text":
                    f"Scene: {scene_notes}\nItem: {it['name']} (search: {it['query']})"
                    + (f" size: {it['size_m']} m" if it.get("size_m") else "")
                    + f". note: {it.get('note', '')}\nCandidates:"}]
        for i, c in enumerate(cands):
            content.append({"type": "text",
                            "text": f"[{i}] {c['name']} ({c['id']}, {c['source']}, q={c.get('quality')})"})
            if c.get("preview"):
                content.append({"type": "image_url", "image_url": {"url": _img_b64(workdir, c["preview"])}})
        try:
            ans = json_block(reply_text([{"role": "system", "content": PICK_SYS},
                                         {"role": "user", "content": content}], model=model))
            p = ans.get("pick")
            if isinstance(p, int) and 0 <= p < len(cands):
                it["pick"] = cands[p]["id"]
                it["pick_name"] = cands[p]["name"]
            else:
                it["pick"] = "model"
        except Exception as e:
            it["pick"] = "model"
            it["pick_error"] = str(e)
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
    "You are a 3D modeller writing a Bob-Pipe script (Z up, metres, degrees). Read `bob spec`, "
    "`bob spec materials`, `bob spec scene` via the run tool. Model the asked object at the "
    "Model the asked object at the origin, at REAL size in metres (a mouse is about 0.06 x 0.11 x 0.04 m), "
    "sitting on z=0, with materials, and export it with "
    "`bob eval --out assets/<name>.glb <name>.bob`. No camera or render needed. Reply DONE."
)


def _run(cmd, cwd, allowed, timeout=300):
    argv = cmd.split()
    p = subprocess.run(argv, cwd=cwd, capture_output=True, text=True, timeout=timeout)
    return (p.stdout or "") + (p.stderr or ""), p.returncode


def stage_gaps(items, workdir, model, max_steps=8):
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
    """Deterministic placement: each asset sits on the floor or on its parent's top face."""
    by_name = {slug(it["name"]): it for it in items}
    boxes = {}
    for it in items:
        it["idx"] = items.index(it)
        if it.get("asset"):
            lo, hi = glb_bbox(os.path.join(workdir, it["asset"]))
            size = it.get("size_m")
            if size:
                got = max(hi[0] - lo[0], hi[1] - lo[1], hi[2] - lo[2])
                want = max(size)
                if got > want * 3 or got < want * 0.25:
                    it["status"] = "rejected_scale"
                    it["scale_problem"] = f"model is {got:.2f} m vs {want:.2f} m asked"
                    continue
            it["bbox"] = [list(lo), list(hi)]
            boxes[slug(it["name"])] = it
    placed = {}

    def place(it, depth=0):
        if it["name"] in placed or depth > 6:
            return placed.get(it["name"], (0, 0, 0))
        lo, hi = it["bbox"]
        place_txt = (it.get("place") or "floor").strip()
        kind, _, ref = place_txt.partition(":")
        ref = slug(ref.strip()) if ref else ""
        if kind in ("on", "front") and ref in boxes:
            plo, phi = boxes[ref]["bbox"]
            place(boxes[ref], depth + 1)
            if kind == "on":
                tx = (plo[0] + phi[0]) / 2 - (lo[0] + hi[0]) / 2
                ty = (plo[1] + phi[1]) / 2 - (lo[1] + hi[1]) / 2
                tz = phi[2] - lo[2]
            else:  # in front: on the floor, past the parent's -y face
                tx = (plo[0] + phi[0]) / 2 - (phi[0] - plo[0]) * 0.55 - (lo[0] + hi[0]) / 2
                ty = plo[1] - 0.06 - (hi[1] - lo[1]) / 2 - (lo[1] + hi[1]) / 2
                tz = -lo[2]
        else:
            tx = -(lo[0] + hi[0]) / 2
            ty = -(lo[1] + hi[1]) / 2
            tz = -lo[2]
        placed[it["name"]] = (tx, ty, tz)
        return placed[it["name"]]

    for it in items:
        if it.get("bbox"):
            place(it)
    # spread siblings that share the same parent's top face along x, left to right
    groups = {}
    for it in items:
        if it.get("bbox") and (it.get("place") or "").startswith("on:"):
            groups.setdefault(slug(it["place"].partition(":")[2]), []).append(it)
    for _parent, kids in groups.items():
        kids.sort(key=lambda k: (k.get("size_m") or [0])[0], reverse=True)
        total = sum(k["bbox"][1][0] - k["bbox"][0][0] for k in kids) + 0.04 * (len(kids) - 1)
        cur = -total / 2
        for k in kids:
            w = k["bbox"][1][0] - k["bbox"][0][0]
            cx_item = (k["bbox"][0][0] + k["bbox"][1][0]) / 2
            tx, ty, tz = placed[k["name"]]
            placed[k["name"]] = (cur + w / 2 - cx_item, ty, tz)
            cur += w + 0.04
    layout = []
    for it in items:
        if it.get("bbox"):
            it["at"] = list(placed[it["name"]])
            layout.append({"name": it["name"], "asset": it["asset"], "at": it["at"],
                           "source": it["status"], "shelf_id": it.get("pick") if it["status"] == "shelf" else None})
    json.dump(layout, open(os.path.join(workdir, "layout.json"), "w"), indent=2)
    return layout


# --------------------------------------------------------------- stage 6: build
ASSEMBLE_JS = r"""
const ASSETS = __ASSETS__;
const FRAME = __FRAME__;

function newObjects(fn) {
  const before = new Set(Array.from(bpy.data.objects).map(o => o.name));
  fn();
  return Array.from(bpy.data.objects).map(o => o.name).filter(n => !before.has(n));
}

for (const a of ASSETS) {
  const added = newObjects(() => bpy.ops.import_scene.gltf({filepath: a.asset}));
  for (const n of added) {
    const o = bpy.data.objects[n];
    if (o.parent === null) {
      o.location.x += a.at[0];
      o.location.y += a.at[1];
      o.location.z += a.at[2];
    }
  }
}

// floor
const gm = D.meshes.new("floor");
gm.from_pydata([[-8, -8, FRAME.zmin], [8, -8, FRAME.zmin], [8, 8, FRAME.zmin], [-8, 8, FRAME.zmin]],
               [], [[0, 1, 2, 3]]);
const go = D.objects.new("floor", gm);
C.collection.objects.link(go);
const gmat = D.materials.new("studio_floor");
gmat.use_nodes = true;
gmat.node_tree.nodes["Principled BSDF"].inputs["Base Color"].default_value = [0.32, 0.32, 0.33, 1];
gmat.node_tree.nodes["Principled BSDF"].inputs["Roughness"].default_value = 0.85;
gm.materials.append(gmat);

// lights
const LIGHTS = [
  {name: "key", at: [FRAME.cx + 2.6, FRAME.cy - 2.8, FRAME.zmax + 2.4], power: 900, size: 2.2},
  {name: "fill", at: [FRAME.cx - 3.2, FRAME.cy - 1.6, FRAME.zmax + 1.2], power: 320, size: 3.0},
  {name: "rim", at: [FRAME.cx - 0.8, FRAME.cy + 3.0, FRAME.zmax + 2.0], power: 500, size: 1.8},
];
for (const L of LIGHTS) {
  const ld = D.lights.new(L.name, "AREA");
  ld.energy = L.power;
  ld.size = L.size;
  const lo = D.objects.new(L.name, ld);
  C.collection.objects.link(lo);
  lo.location = L.at;
  const d = new Vector([FRAME.cx, FRAME.cy, (FRAME.zmin + FRAME.zmax) / 2]).sub(new Vector(L.at));
  lo.rotation_mode = "QUATERNION";
  lo.rotation_quaternion = d.to_track_quat("-Z", "Y");
}

// world
let w = C.scene.world || D.worlds.new("World");
C.scene.world = w;
w.use_nodes = true;
w.node_tree.nodes["Background"].inputs[0].default_value = [0.055, 0.06, 0.07, 1];
w.node_tree.nodes["Background"].inputs[1].default_value = 1.0;

// camera (perspective, three-quarter view)
const cd = D.cameras.new("Camera");
cd.lens = 35;
const co = D.objects.new("Camera", cd);
C.collection.objects.link(co);
const dist = FRAME.radius * 2.05;
co.location = [FRAME.cx + dist * 0.62, FRAME.cy - dist * 0.90, (FRAME.zmin + FRAME.zmax) / 2 + dist * 0.42];
const look = new Vector([FRAME.cx, FRAME.cy, (FRAME.zmin + FRAME.zmax) / 2]).sub(new Vector(co.location));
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


def stage_build(items, workdir):
    layout = stage_layout(items, workdir)
    xs, ys, zs = [], [], []
    for it in items:
        if it.get("bbox") and it.get("at"):
            (lo, hi), at = it["bbox"], it["at"]
            xs += [lo[0] + at[0], hi[0] + at[0]]
            ys += [lo[1] + at[1], hi[1] + at[1]]
            zs += [lo[2] + at[2], hi[2] + at[2]]
    if not xs:
        raise SystemExit("nothing to assemble")
    cx, cy = (min(xs) + max(xs)) / 2, (min(ys) + max(ys)) / 2
    zmin, zmax = min(zs), max(zs)
    radius = max(max(xs) - min(xs), max(ys) - min(ys), (zmax - zmin) * 1.6) / 2
    frame = {"cx": round(cx, 3), "cy": round(cy, 3), "zmin": round(zmin, 3),
             "zmax": round(zmax, 3), "radius": round(radius, 3)}
    js = ASSEMBLE_JS.replace("__ASSETS__", json.dumps(
        [{"asset": a["asset"], "at": [round(v, 4) for v in a["at"]]} for a in layout])).replace(
        "__FRAME__", json.dumps(frame))
    open(os.path.join(workdir, "assemble.js"), "w").write(js)
    os.makedirs(os.path.join(workdir, "out"), exist_ok=True)
    steps = ["ba session.reset --width 1280 --height 720",
             f"ba script.run --path assemble.js --root {workdir}",
             "ba session.save --path scene.blend",
             "ba render.frame --path out/render.png --preset scene --attach none"]
    env = dict(os.environ)
    for cmd in steps:
        t = time.time()
        p = subprocess.run(cmd.split(), cwd=workdir, capture_output=True, text=True,
                           timeout=900, env=env)
        out = (p.stdout or "") + (p.stderr or "")
        print(f"[build] {cmd[:52]:52s} {time.time() - t:6.1f}s exit {p.returncode} :: {out.strip()[-160:]}")
        if p.returncode != 0:
            raise SystemExit("build step failed: " + cmd)
    # scene.json from the glb files + layout
    objs = []
    for it in items:
        if not it.get("asset"):
            continue
        v, t, mats = glb_stats(os.path.join(workdir, it["asset"]))
        objs.append({"name": it["name"], "source": "shelf" if it["status"] == "shelf" else "modeled",
                     "shelf_id": it.get("pick") if it["status"] == "shelf" else None,
                     "url": _shelf_url(it["pick"]) if it["status"] == "shelf" else None,
                     "verts": v, "tris": t, "materials": mats, "asset": it["asset"],
                     "at": [round(x, 3) for x in it.get("at", [0, 0, 0])]})
    json.dump(objs, open(os.path.join(workdir, "scene.json"), "w"), indent=2)
    report_md(workdir, items, objs, frame)
    return objs


def _shelf_url(aid):
    try:
        d = shelf_json("/api/fileinfo/" + urllib.parse.quote(aid, safe=""))
        return d.get("page_url") or ""
    except Exception:
        return ""


def report_md(workdir, items, objs, frame):
    tv = sum(o["verts"] for o in objs)
    tt = sum(o["tris"] for o in objs)
    sn = sum(1 for o in objs if o["source"] == "shelf")
    lines = ["# Scene report", "",
             f"- Objects: {len(objs)} ({sn} pulled from Shelf, {len(objs) - sn} modeled)",
             f"- Geometry: {tv} verts, {tt} tris",
             f"- Camera: perspective, frame {frame}", "",
             "## Objects", "",
             "| name | source | shelf id | url | verts | tris | materials |",
             "| --- | --- | --- | --- | --- | --- | --- |"]
    for o in objs:
        lines.append(f"| {o['name']} | {o['source']} | {o.get('shelf_id') or ''} | "
                     f"{o.get('url') or ''} | {o['verts']} | {o['tris']} | "
                     f"{', '.join(o['materials'])} |")
    lines += ["", "## Items", ""]
    for it in items:
        lines.append(f"- {it['name']} — pick: {it.get('pick')} — status: {it.get('status')}")
    open(os.path.join(workdir, "scene-report.md"), "w").write("\n".join(lines) + "\n")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("goal")
    ap.add_argument("--dir", default=os.getcwd())
    ap.add_argument("--model", default=DEFAULT_MODEL)
    ap.add_argument("--stage", default="all")
    a = ap.parse_args()
    wd = os.path.abspath(a.dir)
    os.makedirs(wd, exist_ok=True)
    sp = os.path.join(wd, "shopping.json")
    t0 = time.time()
    items = stage_list(a.goal, a.model, wd) if not os.path.exists(sp) or a.stage == "list" \
        else json.load(open(sp))
    print("items:", [(i["name"], i["query"], i["place"]) for i in items])
    cache = {}
    items = stage_search(items, wd, cache)
    print("candidates:", {i["name"]: len(i.get("cands") or []) for i in items})
    items = stage_pick(items, wd, a.model, a.goal)
    print("picks:", {i["name"]: i.get("pick") for i in items})
    items = stage_fetch(items, wd)
    print("fetched:", {i["name"]: i.get("status") for i in items})
    if a.stage == "all":
        items = stage_gaps(items, wd, a.model)
        print("gaps:", {i["name"]: i.get("status") for i in items})
        stage_build(items, wd)
        print("built:", wd)
    print(f"done in {time.time() - t0:.0f} s")

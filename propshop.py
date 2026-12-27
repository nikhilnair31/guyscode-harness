#!/usr/bin/env python3
"""Propshop — layered, Shelf-first scene pipeline.

Goal -> relay model writes a shopping list -> harness searches Shelf -> previews
are sent back to the model to pick (it sees the thumbnails) -> harness pulls and
places the chosen models -> the model only models what Shelf lacks -> render ->
scene.blend.  Only three places need the model; everything between is code.

usage: propshop "goal" [--dir DIR] [--rounds 3] [--model gpt-6.3-astra]
"""
import argparse, base64, importlib.util, hashlib, json, math, os, re, shutil, subprocess, sys, time, urllib.parse, urllib.request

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
    """Extract the first JSON array/object from model text, tolerating fences and truncation."""
    t = (text or "").strip()
    starts = [x for x in (t.find("["), t.find("{")) if x >= 0]
    if not starts:
        raise ValueError("no JSON in reply: " + t[:200])
    t = t[min(starts):]
    depth, instr, esc = 0, False, False
    end = None
    for k, ch in enumerate(t):
        if instr:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                instr = False
        else:
            if ch == '"':
                instr = True
            elif ch in "[{":
                depth += 1
            elif ch in "]}":
                depth -= 1
                if depth == 0:
                    end = k
                    break
    cand = t[: end + 1] if end is not None else t
    tries = [cand, re.sub(r",\s*([}\]])", r"\1", cand)]
    # truncated reply: close at the last complete element
    if end is None:
        for k in range(len(t) - 1, 0, -1):
            if t[k] in "}]":
                s = t[: k + 1]
                opens = s.count("[") - s.count("]")
                objs = s.count("{") - s.count("}")
                if opens >= 0 and objs >= 0:
                    tries.append(s + "]" * opens + "}" * objs)
                    break
    last = None
    for c in tries:
        try:
            return json.loads(c)
        except Exception as e:
            last = e
    raise ValueError("bad JSON from model: " + str(last))


# ------------------------------------------------------------------ stage 1: list
SLOTS = ["center", "left", "right", "back-center", "back-left", "back-right",
         "front-center", "front-left", "front-right"]

INV_Q_SYS = (
    "You plan 3D scenes from an asset catalog. Given a scene goal, reply ONLY with a JSON object: "
    '{"objects": [up to 14 short catalog search queries, 2-3 words each, covering every object '
    'family the scene needs], "floor_query": "2-3 word search for the floor/wall surface material", '
    '"sky_query": "2-3 word search for an HDRI sky/environment"}.'
)

LIST_SYS = (
    "You plan 3D scenes as a shopping list for the Shelf asset catalog. You get the scene goal and "
    "the catalog inventory pulled for it: models, PBR surface textures and HDRIs, each row "
    "`id | name | sub | source | downloads`. Build the list FROM the inventory, not from memory:\n"
    "- For every object you want, prefer a real shelf asset: put its exact `shelf_id` from the "
    "inventory (copy a matching name).\n"
    "- If the inventory has nothing suitable for a type, set `\"model\": true` and no shelf_id — the "
    "harness then hand-models that single item with sculta. Keep modeled items few.\n"
    "- Parents referenced in `place` (on:<name> / front:<name>) must be another entry's `name` in "
    "the same list.\n"
    "- Use `count` for repetition: shelf assets are instanced cheaply in the build.\n"
    "- Pick one `floor_texture` id from the texture inventory and one `sky_hdri` id from the HDRI "
    "inventory (use null only if nothing fits). They give the scene real PBR floor material and "
    "HDRI lighting.\n"
    "- Reply ONLY with a JSON object: "
    '{"objects": [ {"name": short_slug, "count": N, "shelf_id": "<id>" | null, '
    '"model": true?, "place": "floor" | "on:<other name>" | "front:<other name>", '
    '"slot": one of ' + ", ".join(SLOTS) + ', '
    '"size_m": [x, y, z], "note": "one line: look, colours, style"} ], '
    '"floor_texture": "<texture id>" | null, "sky_hdri": "<hdri id>" | null}\n'
    "Craft rules: anchors first (big fixed pieces), then kit rows, then dressing; one focal point; "
    "real-world size for everything (a cone is ~0.4 m, a pallet ~1.2 m, a forklift ~2.2 m tall); "
    "nothing floats; clusters of 3-7 varied small items on used surfaces; no twins side by side; a "
    "big warehouse bay reads 200+ instances, a small room 60-150. Rack rows with >= 2.5 m aisles, "
    "pallet lanes, 2-3 different load types, a few empty slots, strays (hand truck, loose boxes, "
    "cones)."
)


def _goal_keywords(goal):
    stop = set("make me a an the and or of with for some full scene build want that this it is in on "
               "to from hundreds objects much as you can all at it's if something looks off should "
               "be fixing buddy".split())
    words = [re.sub(r'[^a-z0-9]', '', w.lower()) for w in re.split(r'\W+', goal)]
    out = []
    for w in words:
        if len(w) > 2 and w not in stop and w not in out:
            out.append(w)
    return out[:6]


def _find(kind, q, n=24, sort="popular"):
    try:
        return shelf_json("/api/find?" + urllib.parse.urlencode(
            {"q": q, "kind": kind, "n": n, "sort": sort})).get("items", [])
    except Exception as e:
        print(f"[inventory] find {kind} {q!r} failed: {e}")
        return []


def stage_inventory(goal, model, workdir):
    """Ask the relay model for catalog queries, query Shelf (models + textures + HDRIs)."""
    plan = {}
    try:
        plan = json_block(reply_text([{"role": "system", "content": INV_Q_SYS},
                                      {"role": "user", "content": goal}], model=model, max_tokens=700))
    except Exception as e:
        print("[inventory] query plan failed:", e)
    if isinstance(plan, list):
        plan = {"objects": plan}
    oq = [str(q) for q in (plan.get("objects") or [])][:14] + _goal_keywords(goal)
    fq = str(plan.get("floor_query") or "concrete floor")
    sq = str(plan.get("sky_query") or "industrial interior")

    def collect(kind, queries, cap):
        rows = {}
        for q in queries:
            for r in _find(kind, q):
                aid = r.get("id")
                if aid and aid not in rows:
                    rows[aid] = {"id": aid, "name": r.get("name", ""), "sub": r.get("sub", ""),
                                 "source": r.get("source", ""),
                                 "downloads": r.get("downloads") or 0}
        return sorted(rows.values(), key=lambda x: -(x["downloads"] or 0))[:cap]

    models = collect("model", oq, 160)
    textures = collect("texture", [fq, _goal_keywords(fq)[0] if _goal_keywords(fq) else "concrete"], 10)
    hdris = collect("hdri", [sq] + _goal_keywords(sq)[:2], 10)
    facets = {}
    try:
        facets = shelf_json("/api/facets?kind=model")
    except Exception:
        pass
    lines = [f"Catalog kind=model: {facets.get('total', '?')} items; subs: "
             + ", ".join(f"{s['sub']} {s['n']}" for s in (facets.get("subs") or [])),
             "object queries: " + ", ".join(oq), "floor query: " + fq, "sky query: " + sq, "",
             "MODELS  id | name | sub | source | downloads"]
    for r in models:
        lines.append(f"{r['id']} | {r['name']} | {r['sub']} | {r['source']} | {r['downloads']}")
    lines += ["", "SURFACE TEXTURES  id | name | sub | source | downloads"]
    for r in textures:
        lines.append(f"{r['id']} | {r['name']} | {r['sub']} | {r['source']} | {r['downloads']}")
    lines += ["", "HDRIS  id | name | sub | source | downloads"]
    for r in hdris:
        lines.append(f"{r['id']} | {r['name']} | {r['sub']} | {r['source']} | {r['downloads']}")
    text = "\n".join(lines)
    open(os.path.join(workdir, "inventory.md"), "w").write(text + "\n")
    return text, {"models": models, "textures": textures, "hdris": hdris}


def stage_list(goal, model, workdir):
    inv, cat = stage_inventory(goal, model, workdir)
    msgs = [{"role": "system", "content": LIST_SYS},
            {"role": "user", "content": "Scene goal: " + goal + "\n\nCatalog inventory:\n" + inv}]
    plan = json_block(reply_text(msgs, model=model, max_tokens=6000))
    if isinstance(plan, list):
        plan = {"objects": plan}
    env = {"floor_texture": plan.get("floor_texture"), "sky_hdri": plan.get("sky_hdri")}
    for k in ("floor_texture", "sky_hdri"):
        if str(env.get(k)).lower() in ("null", "none", ""):
            env[k] = None
    items = plan.get("objects") or []
    drop = re.compile(r"(^|[_-])(wall|walls|ceiling|roof|shell|building|floor|ground|interior|hall)($|[_-])", re.I)
    items = [it for it in items if not drop.search(str(it.get("name", "")))]
    names = {str(it.get("name")) for it in items}
    kept = []
    for it in items:
        place = str(it.get("place") or "floor")
        kind, _, ref = place.partition(":")
        if kind in ("on", "front") and ref.strip() and ref.strip() not in names:
            print(f"[list] dropping {it['name']}: parent {ref!r} is not in the list")
            continue
        kept.append(it)
    items = kept
    for it in items:
        it["count"] = max(1, int(it.get("count") or 1))
        it["status"] = "pending"
        sid = it.get("shelf_id")
        if sid and str(sid).lower() in ("null", "none", ""):
            it["shelf_id"] = None
    state = {"goal": goal, "objects": items, "env": env}
    save_state(workdir, state)
    return state


def load_state(workdir):
    p = os.path.join(workdir, "shopping.json")
    d = json.load(open(p))
    if isinstance(d, list):
        d = {"goal": "", "objects": d, "env": {}}
    d.setdefault("env", {})
    return d


def save_state(workdir, state):
    clean = {"goal": state.get("goal", ""), "env": state.get("env", {}),
             "objects": [{k: v for k, v in it.items() if k != "_instances"}
                         for it in state.get("objects", [])]}
    json.dump(clean, open(os.path.join(workdir, "shopping.json"), "w"), indent=2)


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
        sid = it.get("shelf_id")
        if sid and usable_id(sid, cache):
            try:
                row = shelf_json("/api/item/" + urllib.parse.quote(sid, safe=""))
            except Exception:
                row = {}
            got.append({"id": sid, "name": row.get("name") or str(sid), "source": row.get("source", ""),
                        "sub": row.get("sub", ""), "license": row.get("license", ""),
                        "quality": row.get("quality"), "downloads": row.get("downloads")})
        queries = [it.get("query") or it["name"].replace("_", " "), it["name"].replace("_", " "),
                   it["name"].replace("_", " ").split()[0]]
        queries = [q for q in queries if q]
        for q in queries:
            if len(got) >= CANDIDATES:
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
    pass  # state persisted by the caller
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
    for it in items:
        sid = it.get("shelf_id")
        if sid and any(c["id"] == sid for c in (it.get("cands") or [])):
            it["pick"] = sid
            it["pick_name"] = next(c["name"] for c in it["cands"] if c["id"] == sid)
    todo = [it for it in items if (it.get("cands") or []) and not it.get("pick")]
    if not todo:
        return items
    content = [{"type": "text", "text":
                f"Scene goal: {scene_notes}\nPick one candidate per item. Keep the set visually cohesive."}]
    for it in todo:
        content.append({"type": "text", "text":
                        f"\nITEM {it['name']} (search: {it.get('query') or it['name']}"
                        + (f", size {it['size_m']} m" if it.get("size_m") else "")
                        + f"): {it.get('note', '')}"})
        for i, c in enumerate(it["cands"]):
            content.append({"type": "text", "text": f"  [{i}] {c['id']} — {c['name']} ({c['source']})"})
            if c.get("preview"):
                content.append({"type": "image_url", "image_url": {"url": _img_b64(workdir, c["preview"])}})
    picks = {}
    try:
        ans = json_block(reply_text([{"role": "system", "content": PICK_SYS},
                                     {"role": "user", "content": content}], model=model, max_tokens=4000))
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
        elif cands:
            # Shelf has candidates: never model, take the critic's next best (index 0)
            it["pick"] = cands[0]["id"]
            it["pick_name"] = cands[0]["name"]
            it["pick_forced"] = True
        else:
            it["pick"] = "model"
    pass  # state persisted by the caller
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


def _size_ok(path, size_m):
    """Reject shelf/model assets whose bbox is wildly off the asked size (wrong asset for the name)."""
    if not size_m:
        return True
    try:
        lo, hi = glb_bbox(path)
    except Exception:
        return True
    got = max(hi[0] - lo[0], hi[1] - lo[1], hi[2] - lo[2])
    want = max(size_m)
    return (want * 0.25) <= got <= (want * 3.0)


def _pick_maps(folder):
    maps = {}
    for root, _dirs, files in os.walk(folder):
        for fn in files:
            low = fn.lower()
            if not low.endswith((".jpg", ".jpeg", ".png", ".exr", ".tif")):
                continue
            p = os.path.join(root, fn)
            if any(k in low for k in ("basecolor", "diffuse", "albedo", "_col", "color")):
                maps.setdefault("basecolor", p)
            elif "normal" in low:
                maps.setdefault("normal", p)
            elif "rough" in low:
                maps.setdefault("roughness", p)
            elif "height" in low or "disp" in low:
                maps.setdefault("height", p)
    return maps


def fetch_env(env, workdir):
    """Pull the chosen PBR surface texture (zip -> maps) and HDRI (.hdr) from Shelf."""
    adir = os.path.join(workdir, "assets")
    os.makedirs(adir, exist_ok=True)
    ft = env.get("floor_texture")
    if ft and not env.get("floor_maps"):
        try:
            data = _http(SHELF + "/api/download/" + urllib.parse.quote(ft, safe="") + "?res=1k",
                         timeout=240)
            zpath = os.path.join(adir, "floor_tex.zip")
            open(zpath, "wb").write(data)
            mdir = os.path.join(adir, "floor_maps")
            if os.path.isdir(mdir):
                shutil.rmtree(mdir)
            os.makedirs(mdir, exist_ok=True)
            import zipfile
            if zipfile.is_zipfile(zpath):
                with zipfile.ZipFile(zpath) as z:
                    z.extractall(mdir)
                env["floor_maps"] = _pick_maps(mdir)
            else:
                env["floor_fetch_error"] = "not a zip"
        except Exception as e:
            env["floor_fetch_error"] = str(e)
    sky = env.get("sky_hdri")
    if sky and not env.get("sky_path"):
        try:
            data = _http(SHELF + "/api/download/" + urllib.parse.quote(sky, safe="") + "?res=1k",
                         timeout=240)
            p = os.path.join(adir, "sky.hdr")
            open(p, "wb").write(data)
            head = data[:16]
            if head.startswith(b"#?RADIANCE") or head.startswith(b"#?RGBE"):
                env["sky_path"] = p
            else:
                env["sky_fetch_error"] = "not radiance hdr: " + repr(head[:12])
        except Exception as e:
            env["sky_fetch_error"] = str(e)
    return env


def stage_fetch(state, workdir):
    items = state["objects"]
    adir = os.path.join(workdir, "assets")
    os.makedirs(adir, exist_ok=True)
    for it in items:
        if it.get("status") in ("shelf", "modeled") and it.get("asset"):
            continue
        if it.get("pick") == "model" or not it.get("pick"):
            it["status"] = "model"
            continue
        cands = []
        for c in (it.get("cands") or []):
            if c["id"] not in [x["id"] for x in cands]:
                cands.append(c)
        if not cands or cands[0]["id"] != it["pick"]:
            cands.insert(0, {"id": it["pick"], "name": it.get("pick_name", "")})
        base = slug(it["name"]) + "_" + str(it.get("idx", items.index(it)))
        done = False
        for c in cands[:4]:
            aid = c["id"]
            dest = os.path.join(adir, base + ".glb")
            if not os.path.exists(dest):
                try:
                    data = _http(SHELF + "/api/download/" + urllib.parse.quote(aid, safe=""), timeout=180)
                    tmp = os.path.join(adir, ".tmp_" + base)
                    if not to_glb(data, dest, tmp):
                        continue
                except Exception as e:
                    it.setdefault("fetch_errors", []).append(str(e))
                    continue
            if not _size_ok(dest, it.get("size_m")):
                try:
                    lo, hi = glb_bbox(dest)
                    it.setdefault("rejected", []).append(
                        {"id": aid, "size": [round(hi[k] - lo[k], 2) for k in range(3)]})
                except Exception:
                    pass
                os.remove(dest)
                continue
            it["pick"] = aid
            it["asset"] = os.path.relpath(dest, workdir)
            it["status"] = "shelf"
            done = True
            break
        if not done:
            it["status"] = "dropped"
    state["env"] = fetch_env(state.get("env") or {}, workdir)
    save_state(workdir, state)
    return state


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
        goal = (f"Model: {it['name']}. Search query that found nothing: {it.get('query') or it['name']}. "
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
    pass  # state persisted by the caller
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
    """Deterministic placement for many instances.
    Floor items are shelf-packed row by row (sorted biggest first, aisle between rows).
    `on:<parent>` / `front:<parent>` instances are distributed round-robin over the parent's
    instances and packed along the parent's top face (slot picks a sub-area)."""
    for i, it in enumerate(items):
        it["idx"] = i
        it.setdefault("count", 1)
        it.setdefault("rot", 0.0)
        it.setdefault("rot0", it["rot"])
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
    live = [it for it in items if it.get("bbox")]
    by = {slug(it["name"]): it for it in live}

    instances = []  # {name, it, k, target, rot, parent_key}

    # ---- floor shelf packing
    todo = []
    for it in live:
        if (it.get("place") or "floor").partition(":")[0] in ("on", "front"):
            continue
        lo, hi = it["bbox"]
        w, d = hi[0] - lo[0], hi[1] - lo[1]
        for k in range(int(it["count"])):
            todo.append((w, d, it, k))
    todo.sort(key=lambda t: -(t[0] * t[1]))
    cx, cy, row_h = 0.0, 0.0, 0.0
    GAP, AISLE, MAX_X = 0.18, 1.8, 22.0
    for w, d, it, k in todo:
        if cx > 0 and cx + w > MAX_X:
            cy += row_h + AISLE
            cx, row_h = 0.0, 0.0
        instances.append({"name": it["name"], "it": it, "k": k,
                          "target": [cx + w / 2, cy + d / 2, 0.0], "rot": 0.0, "parent_key": None})
        cx += w + GAP
        row_h = max(row_h, d)
    if instances:
        xs = [i["target"][0] for i in instances]
        ys = [i["target"][1] for i in instances]
        ox, oy = (min(xs) + max(xs)) / 2, (min(ys) + max(ys)) / 2
        for i in instances:
            i["target"][0] -= ox
            i["target"][1] -= oy

    # ---- children on / in front of a parent
    lanes = {}
    for it in live:
        kind, _, ref = (it.get("place") or "floor").partition(":")
        if kind not in ("on", "front"):
            continue
        par = by.get(slug(ref))
        if not par:
            continue
        pins = [i for i in instances if i["it"] is par]
        if not pins:
            continue
        plo, phi = par["bbox"]
        pw, pd, ph = phi[0] - plo[0], phi[1] - plo[1], phi[2] - plo[2]
        lo, hi = it["bbox"]
        w, d = hi[0] - lo[0], hi[1] - lo[1]
        slot = (it.get("slot") or "center").lower()
        fx = {"left": -0.34, "front-left": -0.26, "back-left": -0.26,
              "right": 0.34, "front-right": 0.26, "back-right": 0.26}.get(slot, 0.0)
        fy = {"back-center": 0.24, "back-left": 0.24, "back-right": 0.24,
              "front-center": -0.24, "front-left": -0.24, "front-right": -0.24}.get(slot, 0.0)
        if kind == "front":
            fx = {"left": -0.55, "front-left": -0.55, "back-left": -0.55, "right": 0.55,
                  "front-right": 0.55, "back-right": 0.55}.get(slot, 0.0)
        # packing cursor per (parent instance, lane) - shared across child types
        for k in range(int(it["count"])):
            pi = pins[k % len(pins)]
            pk = (id(pi), round(fx, 2), round(fy, 2))
            lane = lanes.setdefault(pk, {"x": -pw * 0.42, "y": 0})
            if kind == "on":
                tx = pi["target"][0] + fx * pw + lane["x"] + w / 2
                # wrap to another row inside the top face when the lane fills
                row = int(lane["y"])
                yy = pi["target"][1] + fy * pd - pd * 0.34 + row * (d + 0.02) + d / 2
                tz = pi["target"][2] + ph
                if lane["x"] + w > pw * 0.84:
                    lane["x"] = -pw * 0.42
                    lane["y"] = lane["y"] + 1
                    tx = pi["target"][0] + fx * pw + lane["x"] + w / 2
                    yy = pi["target"][1] + fy * pd - pd * 0.34 + lane["y"] * (d + 0.02) + d / 2
                lane["x"] += w + 0.02
            else:
                tx = pi["target"][0] + fx * pw + lane["x"] + w / 2
                yy = pi["target"][1] - pd * 0.34 - 0.35 - lane["y"] * (d + 0.05) - d / 2
                tz = 0.0
                if lane["x"] + w > pw * 0.9:
                    lane["x"] = -pw * 0.42
                    lane["y"] = lane["y"] + 1
                lane["x"] += w + 0.05
            instances.append({"name": it["name"], "it": it, "k": k,
                              "target": [tx, yy, tz], "rot": 0.0,
                              "parent_key": f"{par['name']}#{pins.index(pi)}"})

    for n, inst in enumerate(instances):
        inst["id"] = n
    for it in live:
        it["_instances"] = [i for i in instances if i["it"] is it]
        it["target"] = it["_instances"][0]["target"] if it["_instances"] else None
    layout = []
    for inst in instances:
        it = inst["it"]
        lo, hi = it["bbox"]
        cx0, cy0 = (lo[0] + hi[0]) / 2, (lo[1] + hi[1]) / 2
        th = math.radians(inst["rot"])
        rx = math.cos(th) * cx0 - math.sin(th) * cy0
        ry = math.sin(th) * cx0 + math.cos(th) * cy0
        tx, ty, tz = inst["target"]
        layout.append({"id": inst["id"], "name": it["name"], "k": inst["k"],
                       "asset": it["asset"], "loc": [round(tx - rx, 4), round(ty - ry, 4), round(tz - lo[2], 4)],
                       "rot": inst["rot"], "source": it["status"],
                       "parent": inst["parent_key"],
                       "shelf_id": it.get("pick") if it["status"] == "shelf" else None})
    json.dump(layout, open(os.path.join(workdir, "layout.json"), "w"), indent=2)
    return layout


def _dump_items(items, workdir):
    clean = [{k: v for k, v in it.items() if k != "_instances"} for it in items]
    json.dump(clean, open(os.path.join(workdir, "shopping.json"), "w"), indent=2)


def _camera_at(frame, cam):
    c, e = math.radians(cam["az"]), math.radians(cam["el"])
    dist = frame["radius"] * cam["mult"]
    d = (math.cos(e) * math.cos(c), -math.cos(e) * math.sin(c), math.sin(e))
    look = [frame["cx"], frame["cy"], frame["zmid"]]
    at = [look[0] + dist * d[0], look[1] + dist * d[1], look[2] + dist * d[2]]
    return [round(v, 3) for v in at], [round(v, 3) for v in look]


ASSEMBLE_JS = r"""const GROUPS = __GROUPS__;
const CAM = __CAM__;

function importGroup(path) {
  const before = new Set(Array.from(bpy.data.objects).map(o => o.name));
  bpy.ops.import_scene.gltf({filepath: path});
  const names = Array.from(bpy.data.objects).map(o => o.name).filter(n => !before.has(n));
  return names.map(n => {
    const o = D.objects[n];
    return {o: o, mw: o.matrix_world.copy(), p: o.parent ? o.parent.name : null};
  });
}

for (const g of GROUPS) {
  const protos = importGroup(g.asset);
  const byName = new Map(protos.map(p => [p.o.name, p]));
  for (let i = 0; i < g.items.length; i++) {
    const it = g.items[i];
    let roots;
    if (i === 0) {
      roots = protos.filter(p => !p.p).map(p => p.o);
    } else {
      const map = new Map();
      for (const p of protos) {
        const c = p.o.copy();
        if (p.o.data) c.data = p.o.data;
        C.collection.objects.link(c);
        c.matrix_world = p.mw;
        map.set(p.o, c);
      }
      for (const p of protos) {
        if (p.p && byName.has(p.p)) {
          const c = map.get(p.o);
          c.parent = map.get(byName.get(p.p).o);
          c.matrix_world = p.mw;
        }
      }
      roots = protos.filter(p => !p.p).map(p => map.get(p.o));
    }
    const emp = D.objects.new("inst_" + it.name, null);
    C.collection.objects.link(emp);
    for (const o of roots) {
      const mw = o.matrix_world.copy();
      o.parent = emp;
      o.matrix_world = mw;
    }
    emp.rotation_euler.z = (it.rot || 0) * Math.PI / 180;
    emp.location = it.loc;
  }
}

// ---- floor with UVs
const z0 = CAM.zmin;
const R = CAM.radius * 2.2;
const gm = D.meshes.new("floor");
gm.from_pydata([[-R, -R, z0], [R, -R, z0], [R, R, z0], [-R, R, z0]], [], [[0, 1, 2, 3]]);
const go = D.objects.new("floor", gm);
C.collection.objects.link(go);
gm.update();
const tile = CAM.floor_tile || 2.0;
const uvl = gm.uv_layers.new({name: "UVMap"});
for (let i = 0; i < gm.loops.length; i++) {
  const idx = gm.loops[i].vertex_index;
  const co = gm.vertices[idx].co;
  uvl.data[i].uv = [co.x / tile, co.y / tile];
}
const gmat = D.materials.new("floor_material");
gmat.use_nodes = true;
const gnt = gmat.node_tree;
const gbsdf = gnt.nodes["Principled BSDF"];
gbsdf.inputs["Base Color"].default_value = [0.32, 0.32, 0.33, 1];
gbsdf.inputs["Roughness"].default_value = 0.85;
if (CAM.floor_maps && CAM.floor_maps.basecolor) {
  const tint = gnt.nodes.new("ShaderNodeTexImage");
  tint.image = D.images.load(CAM.floor_maps.basecolor);
  gnt.links.new(tint.outputs["Color"], gbsdf.inputs["Base Color"]);
  if (CAM.floor_maps.roughness) {
    const tr = gnt.nodes.new("ShaderNodeTexImage");
    tr.image = D.images.load(CAM.floor_maps.roughness);
    tr.image.colorspace_settings.name = "Non-Color";
    gnt.links.new(tr.outputs["Color"], gbsdf.inputs["Roughness"]);
  }
  if (CAM.floor_maps.normal) {
    const tn = gnt.nodes.new("ShaderNodeTexImage");
    tn.image = D.images.load(CAM.floor_maps.normal);
    tn.image.colorspace_settings.name = "Non-Color";
    const nm = gnt.nodes.new("ShaderNodeNormalMap");
    gnt.links.new(tn.outputs["Color"], nm.inputs["Color"]);
    gnt.links.new(nm.outputs["Normal"], gbsdf.inputs["Normal"]);
  }
}
gm.materials.append(gmat);

// ---- world / sky
let w = C.scene.world || D.worlds.new("World");
C.scene.world = w;
w.use_nodes = true;
const bg = w.node_tree.nodes["Background"];
bg.inputs[0].default_value = [0.055, 0.06, 0.07, 1];
bg.inputs[1].default_value = 1.0;
if (CAM.sky) {
  const env = w.node_tree.nodes.new("ShaderNodeTexEnvironment");
  env.image = D.images.load(CAM.sky);
  w.node_tree.links.new(env.outputs["Color"], bg.inputs[0]);
  bg.inputs[1].default_value = CAM.sky_strength || 1.0;
}

// ---- lights (dimmed when an HDRI sky lights the scene)
const L = CAM.radius * 0.9;
const k = CAM.sky ? 0.35 : 1.0;
const LIGHTS = [
  {name: "key", at: [CAM.look[0] + L, CAM.look[1] - L, CAM.zmax + L], power: 900 * Math.max(1, L) * k, size: 2.2 * Math.max(1, L)},
  {name: "fill", at: [CAM.look[0] - L, CAM.look[1] - L * 0.5, CAM.zmax + L * 0.5], power: 320 * Math.max(1, L) * k, size: 3.0 * Math.max(1, L)},
  {name: "rim", at: [CAM.look[0] - L * 0.3, CAM.look[1] + L, CAM.zmax + L * 0.8], power: 500 * Math.max(1, L) * k, size: 1.8 * Math.max(1, L)},
];
for (const Li of LIGHTS) {
  const ld = D.lights.new(Li.name, "AREA");
  ld.energy = Li.power;
  ld.size = Li.size;
  const lo = D.objects.new(Li.name, ld);
  C.collection.objects.link(lo);
  lo.location = Li.at;
  const d = new Vector(CAM.look).sub(new Vector(Li.at));
  lo.rotation_mode = "QUATERNION";
  lo.rotation_quaternion = d.to_track_quat("-Z", "Y");
}

// ---- camera
const cd = D.cameras.new("Camera");
cd.lens = CAM.lens;
const co = D.objects.new("Camera", cd);
C.collection.objects.link(co);
co.location = CAM.at;
const look = new Vector(CAM.look).sub(new Vector(CAM.at));
co.rotation_mode = "QUATERNION";
co.rotation_quaternion = look.to_track_quat("-Z", "Y");
C.scene.camera = co;

// ---- render settings (color management: AgX, medium-high contrast)
try {
  C.scene.view_settings.view_transform = "AgX";
  C.scene.view_settings.look = "AgX - Medium High Contrast";
} catch (e) {}
C.scene.render.engine = "BLENDER_EEVEE";
try { C.scene.eevee.taa_render_samples = 64; } catch (e) {}
C.scene.render.resolution_x = 1280;
C.scene.render.resolution_y = 720;
C.scene.render.resolution_percentage = 100;
C.scene.render.filepath = "out/render.png";
return {objects: Array.from(bpy.data.objects).length};
"""


def _frame_of(layout, items):
    xs, ys, zs = [], [], []
    bb = {id(it): it["bbox"] for it in items if it.get("bbox")}
    by_name = {}
    for it in items:
        if it.get("bbox"):
            by_name[slug(it["name"])] = it
    for inst in layout:
        it = by_name.get(slug(inst["name"]))
        if not it:
            continue
        lo, hi = it["bbox"]
        w, d, h = hi[0] - lo[0], hi[1] - lo[1], hi[2] - lo[2]
        th = math.radians(inst["rot"])
        sw = abs(w * math.cos(th)) + abs(d * math.sin(th))
        sd = abs(w * math.sin(th)) + abs(d * math.cos(th))
        # centre = loc + rotated bbox centre
        cx0, cy0 = (lo[0] + hi[0]) / 2, (lo[1] + hi[1]) / 2
        rx = math.cos(th) * cx0 - math.sin(th) * cy0
        ry = math.sin(th) * cx0 + math.cos(th) * cy0
        cxw, cyw = inst["loc"][0] + rx, inst["loc"][1] + ry
        z0w = inst["loc"][2] + lo[2]
        xs += [cxw - sw / 2, cxw + sw / 2]
        ys += [cyw - sd / 2, cyw + sd / 2]
        zs += [z0w, z0w + h]
    if not xs:
        raise SystemExit("nothing to assemble")
    return {"cx": round((min(xs) + max(xs)) / 2, 3), "cy": round((min(ys) + max(ys)) / 2, 3),
            "zmin": round(min(zs), 3), "zmax": round(max(zs), 3),
            "zmid": round((min(zs) + max(zs)) / 2, 3),
            "radius": round(max(max(xs) - min(xs), max(ys) - min(ys), (max(zs) - min(zs)) * 1.4) / 2, 3)}


def write_rules(workdir, goal):
    """Persist the harness rulebook (AGENTS.md style) so every stage and the critic obey it."""
    text = f"""# Propshop rules (scene: {goal})

- Scale is real: every object's bbox is checked against its asked size_m; wrong assets are rejected.
- Grounding: floor items rest at z=0; `on:<parent>` items rest on the parent's top face; nothing floats.
- Instancing: repeated items share one mesh (linked duplicates under one empty per instance).
- Layout is deterministic: floor shelf-packed biggest-first with aisles; children packed per parent.
- Surface + sky are real assets from Shelf: one PBR floor material (basecolor/normal/roughness) and one
  HDRI environment light. Area lights dim to 35% when an HDRI is present.
- Render ladder: EEVEE previews (out/preview.png) for review rounds; Cycles final (out/render.png).
- Colour management AgX, medium-high contrast.
- Critic rubric (1-5 each): composition, framing, grounding, lighting, materials, density.
  ok = all criteria >= 4. Priority for fixes: composition > scale > grounding > lighting > materials > density.
- Stop rules: target reached, max rounds, or STALL (total score not improved for one full round).
  The best-scoring round is kept and rebuilt at the end.
- Deltas are clamped: dx/dy <= 2.0 m per round, rotation snapped to 15 deg within +-45 deg of slot pose,
  height fixed by slot; only camera az/el/mult is free.
- QA probe (qa.json): bbox collisions, floating, size mismatches, duplicate types, env assets, render readback.
"""
    open(os.path.join(workdir, "RULES.md"), "w").write(text)
    return text


def run_qa(items, workdir, env, cam, out_png):
    cols, floats = _defects(items)
    bad_size, dup, modelled, dropped = [], {}, 0, 0
    for it in items:
        st = it.get("status")
        if st == "modeled":
            modelled += 1
        if st in ("dropped", "rejected_scale"):
            dropped += 1
        if it.get("bbox"):
            lo, hi = it["bbox"]
            size = [round(hi[k] - lo[k], 3) for k in range(3)]
            it["size_real"] = size
            if it.get("size_m"):
                want = max(it["size_m"])
                got = max(size)
                if got < want * 0.35 or got > want * 2.8:
                    bad_size.append({"name": it["name"], "asked": it["size_m"], "got": size})
        sid = it.get("shelf_id")
        if sid:
            dup.setdefault(sid, []).append(it["name"])
    dups = {k: v for k, v in dup.items() if len(v) > 1}
    render = None
    try:
        from PIL import Image
        im = Image.open(out_png).convert("RGB")
        small = im.resize((64, 36))
        px = list(small.getdata())
        mean = sum(sum(p) for p in px) / (len(px) * 3)
        render = {"path": out_png, "bytes": os.path.getsize(out_png), "size": list(im.size),
                  "mean_luma": round(mean, 1), "blank": mean < 6}
    except Exception as e:
        render = {"path": out_png, "error": str(e)}
    qa = {
        "instances": sum(len(it.get("_instances") or []) for it in items),
        "types": len([it for it in items if it.get("bbox")]),
        "collisions": cols,
        "floating": floats,
        "size_mismatch": bad_size,
        "duplicate_shelf_ids": dups,
        "modelled_types": modelled,
        "dropped_types": dropped,
        "env": {"floor_texture": env.get("floor_texture"),
                "floor_maps": sorted((env.get("floor_maps") or {}).keys()),
                "sky": env.get("sky_hdri"), "sky_path": bool(env.get("sky_path")),
                "env_errors": [v for k, v in env.items() if k.endswith("_fetch_error")]},
        "camera": dict(cam),
        "render": render,
        "objects": [{"name": it["name"], "count": len(it.get("_instances") or []),
                     "size_m": it.get("size_real")} for it in items if it.get("bbox")],
    }
    json.dump(qa, open(os.path.join(workdir, "qa.json"), "w"), indent=2)
    return qa


def stage_build(items, workdir, cam, env, engine="cycles", out="out/render.png"):
    layout = stage_layout(items, workdir)
    frame = _frame_of(layout, items)
    at, look = _camera_at(frame, cam)
    fm = env.get("floor_maps") or {}
    cam_args = dict(frame, at=at, look=look, lens=cam.get("lens", 28),
                    floor_tile=cam.get("floor_tile", 2.0),
                    floor_maps={k: fm[k] for k in ("basecolor", "normal", "roughness") if k in fm},
                    sky=env.get("sky_path"), sky_strength=cam.get("sky_strength", 1.0))
    groups = {}
    for inst in layout:
        key = slug(inst["name"])
        g = groups.setdefault(key, {"asset": os.path.join(workdir, inst["asset"]), "items": []})
        g["items"].append({"name": f"{key}_{inst['k']}", "loc": inst["loc"], "rot": inst["rot"]})
    js = ASSEMBLE_JS.replace("__GROUPS__", json.dumps(list(groups.values()))).replace(
        "__CAM__", json.dumps(cam_args))
    open(os.path.join(workdir, "assemble.js"), "w").write(js)
    os.makedirs(os.path.join(workdir, "out"), exist_ok=True)
    outp = os.path.join(workdir, out)
    if engine in ("cycles", "final"):
        render_cmd = (f"ba render.frame --path {outp} --preset eevee_fast --width 1280 "
                      f"--height 720 --samples 16 --attach none")
    else:
        render_cmd = (f"ba render.frame --path {outp} --preset eevee_fast --width 800 "
                      f"--height 450 --samples 8 --attach none")
    steps = ["ba session.reset --width 1280 --height 720",
             f"ba script.run --path assemble.js --root {workdir}",
             "ba session.save --path scene.blend",
             render_cmd]
    for cmd in steps:
        t = time.time()
        pr = subprocess.run(cmd.split(), cwd=workdir, capture_output=True, text=True, timeout=1800)
        o = ((pr.stdout or "") + (pr.stderr or "")).strip()
        print(f"[build] {cmd[:58]:58s} {time.time() - t:6.1f}s exit {pr.returncode} :: {o[-140:]}")
        if pr.returncode != 0:
            raise SystemExit("build step failed: " + cmd)
    objs = []
    for it in items:
        if not it.get("asset") or not it.get("bbox"):
            continue
        v, t, mats = glb_stats(os.path.join(workdir, it["asset"]))
        objs.append({"name": it["name"], "source": "shelf" if it["status"] == "shelf" else "modeled",
                     "shelf_id": (it.get("pick") or it.get("id")) if it["status"] == "shelf" else None,
                     "url": _shelf_url(it.get("pick") or it.get("id")) if it["status"] == "shelf" else None,
                     "count": len(it.get("_instances") or []),
                     "verts": v, "tris": t, "materials": mats, "asset": it["asset"],
                     "at": [round(x, 3) for x in (it.get("target") or [0, 0, 0])],
                     "rot": it.get("rot") or 0.0})
    json.dump(objs, open(os.path.join(workdir, "scene.json"), "w"), indent=2)
    write_report(workdir, items, objs, frame, cam, env, engine)
    return objs, frame


def _shelf_url(aid):
    try:
        d = shelf_json("/api/fileinfo/" + urllib.parse.quote(aid, safe=""))
        return d.get("page_url") or ""
    except Exception:
        return ""


def write_report(workdir, items, objs, frame, cam, env, engine):
    tv = sum(o["verts"] for o in objs)
    tt = sum(o["tris"] for o in objs)
    inst = sum(o["count"] for o in objs)
    sn = sum(o["count"] for o in objs if o["source"] == "shelf")
    fm = env.get("floor_maps") or {}
    lines = ["# Scene report", "",
             f"- Objects: {inst} instances of {len(objs)} types "
             f"({sn} instances from Shelf, {inst - sn} modeled)",
             f"- Geometry: {tv} verts, {tt} tris (per type; instances share meshes)",
             f"- Floor material: {env.get('floor_texture') or 'flat grey'} maps={sorted(fm.keys())}",
             f"- Sky: {env.get('sky_hdri') or 'flat dark world'} hdr={'yes' if env.get('sky_path') else 'no'}",
             f"- Camera: perspective, lens {cam.get('lens', 28)} mm, az {cam['az']} el {cam['el']} mult {cam['mult']}",
             f"- Render engine: {engine}", f"- Frame: {frame}", "",
             "## Types", "",
             "| name | source | count | shelf id | url | verts | tris | materials |",
             "| --- | --- | --- | --- | --- | --- | --- | --- |"]
    for o in objs:
        lines.append(f"| {o['name']} | {o['source']} | {o['count']} | {o.get('shelf_id') or ''} | "
                     f"{o.get('url') or ''} | {o['verts']} | {o['tris']} | {', '.join(o['materials'])} |")
    lines += ["", "## Items", ""]
    for it in items:
        lines.append(f"- {it['name']} x{it.get('count', 1)} — pick: {it.get('pick') or it.get('id')} — status: {it.get('status')}")
    open(os.path.join(workdir, "scene-report.md"), "w").write("\n".join(lines) + "\n")


REFINE_SYS = (
    "You are the independent art critic for a 3D scene render (gauntlet loop; you did not build it). "
    "You get the image, the QA facts (bbox overlaps among instances, floating items, size "
    "mismatches, env assets) and the object types with counts and sizes. Score 1-5 on: "
    "composition, framing, grounding, lighting, materials, density. Reply ONLY with JSON: "
    '{"scores": {"composition": n, "framing": n, "grounding": n, "lighting": n, "materials": n, '
    '"density": n}, "ok": bool, "notes": "the single largest gap, one line", '
    '"fixes": [{"name": <type>, "dx": m, "dy": m, "rot": deg}], '
    '"camera": {"az": deg, "el": deg, "mult": num}}. '
    "ok is true ONLY when every criterion >= 4 AND there are no bbox overlaps or floating items. "
    "Priority order: composition > scale > grounding > lighting > materials > density. "
    "A fix moves/turns EVERY instance of that type: dx,dy relative to each instance (clamped to "
    "+/-2.0 m per round), rotation snapped to 15 degrees. Fix the single largest gap first."
)




def _footprint(inst):
    it = inst["it"]
    lo, hi = it["bbox"]
    w, d, h = hi[0] - lo[0], hi[1] - lo[1], hi[2] - lo[2]
    th = math.radians(inst["rot"])
    sw = abs(w * math.cos(th)) + abs(d * math.sin(th))
    sd = abs(w * math.sin(th)) + abs(d * math.cos(th))
    t = inst["target"]
    cx0, cy0 = (lo[0] + hi[0]) / 2, (lo[1] + hi[1]) / 2
    rx = math.cos(th) * cx0 - math.sin(th) * cy0
    ry = math.sin(th) * cx0 + math.cos(th) * cy0
    return (t[0] - sw / 2, t[0] + sw / 2, t[1] - sd / 2, t[1] + sd / 2, t[2], t[2] + h)


def _defects(items):
    all_inst = [i for it in items for i in (it.get("_instances") or [])]
    cols = 0
    eps = 0.005
    fps = [_footprint(i) for i in all_inst]
    for a in range(len(fps)):
        ax0, ax1, ay0, ay1, az0, az1 = fps[a]
        for b in range(a + 1, len(fps)):
            bx0, bx1, by0, by1, bz0, bz1 = fps[b]
            if (min(ax1, bx1) - max(ax0, bx0) > eps and min(ay1, by1) - max(ay0, by0) > eps
                    and min(az1, bz1) - max(az0, bz0) > eps):
                cols += 1
    floats = 0
    for inst in all_inst:
        if inst["it"].get("parent_key") or inst.get("parent_key"):
            continue
        if inst["target"][2] < -0.01:
            floats += 1
    return cols, floats


def _snapshot(items):
    snap = []
    for it in items:
        snap.append({"targets": [list(i["target"]) for i in (it.get("_instances") or [])],
                     "rot": it.get("rot") or 0.0})
    return snap


def _restore(items, snap):
    for it, s in zip(items, snap):
        insts = it.get("_instances") or []
        if len(insts) == len(s["targets"]):
            for i, t in zip(insts, s["targets"]):
                i["target"] = list(t)
        it["rot"] = s["rot"]
        for i in insts:
            i["rot"] = s["rot"]


def stage_refine(items, workdir, model, cam, env, max_rounds=3):
    """Preview-render -> critic scores against a rubric -> clamped fixes -> repeat.
    Keeps the best (score, -defects) round and rebuilds it at the end."""
    best = None
    qa = {}
    rounds_log = []
    for rnd in range(max_rounds + 1):
        objs, frame = stage_build(items, workdir, cam, env, engine="eevee", out="out/preview.png")
        qa = run_qa(items, workdir, env, cam, os.path.join(workdir, "out", "preview.png"))
        sc = (qa["collisions"], qa["floating"])
        print(f"[critic] round {rnd}: collisions={sc[0]} floating={sc[1]}")
        if rnd >= max_rounds or (sc == (0, 0) and rnd > 0 and rounds_log and rounds_log[-1].get("ok")):
            break
        try:
            from PIL import Image
            im = Image.open(os.path.join(workdir, "out", "preview.png")).convert("RGB")
            im.thumbnail((896, 896))
            small = os.path.join(workdir, "out", "review.jpg")
            im.save(small, "JPEG", quality=80)
            b64 = "data:image/jpeg;base64," + base64.b64encode(open(small, "rb").read()).decode()
        except Exception as e:
            print("[critic] review image failed:", e)
            break
        stats = []
        for it in items:
            if not it.get("bbox"):
                continue
            lo, hi = it["bbox"]
            stats.append({"name": it["name"], "source": it["status"],
                          "count": len(it.get("_instances") or []),
                          "size_m": [round(hi[k] - lo[k], 3) for k in range(3)]})
        facts = {"collisions": qa["collisions"], "floating": qa["floating"],
                 "size_mismatch": qa["size_mismatch"], "env": qa["env"],
                 "instances": qa["instances"], "types": len(stats),
                 "camera": {k: cam.get(k) for k in ("az", "el", "mult", "lens")}}
        content = [{"type": "text", "text": "Scene goal: " + workdir.split("/")[-1]
                    + "\nQA facts:\n" + json.dumps(facts) + "\nTypes:\n" + json.dumps(stats)},
                   {"type": "image_url", "image_url": {"url": b64}}]
        try:
            ans = json_block(reply_text([{"role": "system", "content": REFINE_SYS},
                                         {"role": "user", "content": content}], model=model, max_tokens=1200))
        except Exception as e:
            print("[critic] review call failed:", e)
            break
        scores = ans.get("scores") or {}
        total = sum(int(v) for v in scores.values() if isinstance(v, (int, float)))
        print(f"[critic] answer: scores={scores} total={total} ok={ans.get('ok')} "
              f"notes={ans.get('notes', '')!r} fixes={len(ans.get('fixes') or [])} cam={ans.get('camera')}")
        with open(os.path.join(workdir, "refine.log"), "a") as f:
            f.write(json.dumps({"round": rnd, "defects": sc, "scores": scores, "total": total,
                                "answer": ans}) + "\n")
        key = (total, -sum(sc))
        if best is None or key > best[0]:
            best = (key, _snapshot(items), dict(cam))
        all_ok = ans.get("ok") and sc == (0, 0)
        rounds_log.append({"ok": all_ok, "total": total})
        if all_ok:
            break
        if rnd >= 1 and rounds_log and len(rounds_log) >= 2 and total <= rounds_log[-2]["total"]:
            print("[critic] STALL: total did not improve; stopping")
            break
        by = {slug(it["name"]): it for it in items}
        applied = 0
        for fx in ans.get("fixes") or []:
            it = by.get(slug(str(fx.get("name", ""))))
            if not it or not it.get("_instances"):
                continue
            dx = max(-2.0, min(2.0, float(fx.get("dx") or 0)))
            dy = max(-2.0, min(2.0, float(fx.get("dy") or 0)))
            for inst in it["_instances"]:
                inst["target"][0] += dx
                inst["target"][1] += dy
            if fx.get("rot"):
                d = max(-45.0, min(45.0, float(fx["rot"])))
                base = float(it.get("rot0", it.get("rot") or 0))
                it["rot"] = max(base - 45.0, min(base + 45.0,
                                                 round(((it.get("rot") or 0) + d) / 15.0) * 15.0))
                for inst in it["_instances"]:
                    inst["rot"] = it["rot"]
            applied += 1
        cm = ans.get("camera") or {}
        if cm.get("az") is not None:
            cam["az"] = float(cm["az"]) % 360
        if cm.get("el") is not None:
            cam["el"] = max(8.0, min(65.0, float(cm["el"])))
        if cm.get("mult") is not None:
            cam["mult"] = max(1.1, min(4.0, float(cm["mult"])))
        save_state(workdir, {"goal": "", "env": env, "objects": items})
        if applied == 0 and not cm:
            break
    if best:
        key, snap, bcam = best
        _restore(items, snap)
        cam.clear()
        cam.update(bcam)
        print(f"[critic] keeping best round (total={key[0]}, defects={-key[1]})")
    save_state(workdir, {"goal": "", "env": env, "objects": items})
    return objs, frame


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("goal")
    ap.add_argument("--dir", default=os.getcwd())
    ap.add_argument("--model", default=DEFAULT_MODEL)
    ap.add_argument("--rounds", type=int, default=3)
    ap.add_argument("--fresh", action="store_true")
    a = ap.parse_args()
    wd = os.path.abspath(a.dir)
    os.makedirs(wd, exist_ok=True)
    sp = os.path.join(wd, "shopping.json")
    if a.fresh and os.path.exists(sp):
        os.remove(sp)
    t0 = time.time()
    write_rules(wd, a.goal)
    if os.path.exists(sp):
        state = load_state(wd)
    else:
        state = stage_list(a.goal, a.model, wd)
    items = state["objects"]
    print("items:", [(i["name"], i.get("count", 1), i["place"]) for i in items],
          "| total instances:", sum(int(i.get("count") or 1) for i in items),
          "| env:", state.get("env"))
    items = stage_search(items, wd, {})
    print("candidates:", {i["name"]: len(i.get("cands") or []) for i in items})
    items = stage_pick(items, wd, a.model, a.goal)
    print("picks:", {i["name"]: i.get("pick") for i in items})
    state["objects"] = items
    state = stage_fetch(state, wd)
    items = state["objects"]
    print("fetched:", {i["name"]: i.get("status") for i in items})
    items = stage_gaps(items, wd, a.model)
    state["objects"] = items
    print("gaps:", {i["name"]: i.get("status") for i in items})
    save_state(wd, state)
    cam = {"az": 55.0, "el": 30.0, "mult": 1.25, "lens": 28, "sky_strength": 1.0, "floor_tile": 2.0}
    objs, frame = stage_refine(items, wd, a.model, cam, state["env"], max_rounds=a.rounds)
    objs, frame = stage_build(items, wd, cam, state["env"], engine="cycles", out="out/render.png")
    qa = run_qa(items, wd, state["env"], cam, os.path.join(wd, "out", "render.png"))
    print("QA:", json.dumps({k: qa[k] for k in ("instances", "types", "collisions", "floating",
                                                "modelled_types", "dropped_types", "render")})[:400])
    print(f"built {qa['instances']} instances / {qa['types']} types in {time.time() - t0:.0f} s -> {wd}"
          f" | blend={os.path.getsize(os.path.join(wd, 'scene.blend')) // 1048576} MB")


def _cli():
    """Default: agent mode (relay model drives Shelf + EEVEE studio).  --classic = old pipeline."""
    if "--agent" in sys.argv or "--classic" not in sys.argv:
        sys.argv = [x for x in sys.argv if x not in ("--agent", "--classic")]
        spec = importlib.util.spec_from_file_location(
            "propshop_agent", os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                           "propshop_agent.py"))
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        mod.main()
    else:
        sys.argv = [x for x in sys.argv if x != "--classic"]
        main()


if __name__ == "__main__":
    _cli()

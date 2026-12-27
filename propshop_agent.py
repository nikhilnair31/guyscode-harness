#!/usr/bin/env python3
"""Propshop agent mode — the relay model drives Shelf + a fast EEVEE preview studio.

The model gets tools: search the catalog (19,945 models, textures, HDRIs), look at
thumbnails, build a plan, set floor material + HDRI, fetch assets, render a preview,
look at the render, fix, repeat.  It decides what the scene is; the harness only executes.
"""
import argparse, base64, json, os, sys, time
import importlib.util as _ilu

_HERE = os.path.dirname(os.path.abspath(__file__))
_spec = _ilu.spec_from_file_location("propshop_lib", os.path.join(_HERE, "propshop.py"))
ps = _ilu.module_from_spec(_spec)
_spec.loader.exec_module(ps)

AGENT_SYS = (
    "You are Propshop: you build 3D scenes in Blender from a local asset catalog (Shelf) and a fast "
    "EEVEE preview studio. Catalog: 19,945 models, 3,878 PBR textures, 1,445 HDRIs.\n"
    "How to work:\n"
    "1. shelf_search first. The catalog has COMPLETE multi-object scene kits / cut-away building "
    "interiors (e.g. 'warehouse 80x40 m cut-away interior', 'warehouse with pallet racking') as well "
    "as individual props. If a kit matches the goal, use it as the shell; then dress it. Never fake a "
    "warehouse out of scattered props in rows.\n"
    "2. shelf_previews on candidates you are unsure about; you will get the thumbnails as images.\n"
    "3. plan(add=[...]) with {name, id, count, place, rot, slot, note}. place is 'floor' (world "
    "position is automatic) or 'on:<other name>' / 'front:<other name>'. Keep counts sensible; a "
    "catalog item already containing many objects counts as one.\n"
    "4. set_env(floor_texture=<texture id>, sky_hdri=<hdri id>).\n"
    "5. fetch_assets() downloads the plan's assets into the work dir and reports real dimensions, "
    "tri counts and any failures — read it and drop/replace what failed.\n"
    "6. build_preview(camera=...) renders EEVEE and you GET THE IMAGE plus QA facts (collisions, "
    "floating, size mismatches). LOOK at it, compare with the goal, fix plan/env/camera, repeat. "
    "Iterate until it reads as the goal.\n"
    "7. finalize() renders the final Cycles image, saves scene.blend and the report.\n"
    "Be decisive: few tool calls, real assets, real kit when one exists. Reply with one short line "
    "of reasoning per step."
)

TOOLS = [
    {"type": "function", "function": {
        "name": "shelf_search",
        "description": "Search Shelf catalog. kind: model|texture|hdri. sort: relevance|popular|quality.",
        "parameters": {"type": "object", "properties": {
            "q": {"type": "string"}, "kind": {"type": "string"},
            "n": {"type": "integer"}, "sort": {"type": "string"}}, "required": ["q"]}}},
    {"type": "function", "function": {
        "name": "shelf_item",
        "description": "Full record(s) for shelf ids (desc, tags, meta, file extension).",
        "parameters": {"type": "object", "properties": {
            "ids": {"type": "array", "items": {"type": "string"}}}, "required": ["ids"]}}},
    {"type": "function", "function": {
        "name": "shelf_previews",
        "description": "Get thumbnail images for shelf ids so you can see them.",
        "parameters": {"type": "object", "properties": {
            "ids": {"type": "array", "items": {"type": "string"}}}, "required": ["ids"]}}},
    {"type": "function", "function": {
        "name": "plan",
        "description": "Edit the scene plan. add: [{name,id,count,place,rot,slot,note}]; "
                       "update: [{name,count?,place?,rot?}]; remove: [names]; clear: true.",
        "parameters": {"type": "object", "properties": {
            "add": {"type": "array", "items": {"type": "object"}},
            "update": {"type": "array", "items": {"type": "object"}},
            "remove": {"type": "array", "items": {"type": "string"}},
            "clear": {"type": "boolean"}}}}},
    {"type": "function", "function": {
        "name": "set_env",
        "description": "Pick the PBR floor texture id and the HDRI sky id from Shelf.",
        "parameters": {"type": "object", "properties": {
            "floor_texture": {"type": ["string", "null"]},
            "sky_hdri": {"type": ["string", "null"]}}}}},
    {"type": "function", "function": {
        "name": "fetch_assets",
        "description": "Download every plan asset from Shelf; returns dims, tris and failures.",
        "parameters": {"type": "object", "properties": {}}}},
    {"type": "function", "function": {
        "name": "build_preview",
        "description": "Assemble the plan and render an EEVEE preview; returns the image + QA facts.",
        "parameters": {"type": "object", "properties": {
            "camera": {"type": "object", "description": "{az, el, mult, lens}"}}}}},
    {"type": "function", "function": {
        "name": "finalize",
        "description": "Final Cycles render + scene.blend + report. Call when the preview looks right.",
        "parameters": {"type": "object", "properties": {
            "camera": {"type": "object"}}}}},
]


def _fmt_rows(rows, limit=None):
    out = []
    for r in rows[:limit]:
        tags = ",".join((r.get("tags") or [])[:6])
        ext = (r.get("meta") or {}).get("ext") or ""
        out.append(f"{r['id']} | {r.get('name')} | sub={r.get('sub')} | src={r.get('source')} "
                   f"| dl={r.get('downloads')} | ext={ext} | tags={tags}")
    return "\n".join(out)


def _img_block(label, path, maxpx=900):
    try:
        from PIL import Image
        im = Image.open(path).convert("RGB")
        im.thumbnail((maxpx, maxpx))
        p2 = path + ".view.jpg"
        im.save(p2, "JPEG", quality=80)
        b64 = base64.b64encode(open(p2, "rb").read()).decode()
        return {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64," + b64}}
    except Exception as e:
        return {"type": "text", "text": f"[image {label} failed: {e}]"}


class Ctx:
    def __init__(self, wd, cam=None):
        self.wd = wd
        self.goal = ""
        self.plan = []
        self.env = {"floor_texture": None, "sky_hdri": None}
        self.cam = {"az": 55.0, "el": 30.0, "mult": 1.25, "lens": 28,
                    "sky_strength": 1.0, "floor_tile": 2.0}
        if cam:
            self.cam.update(cam)
        self.done = False
        self.previews = 0
        self.asset_rows = {}

    def save(self):
        clean = [{k: v for k, v in it.items() if k not in ("_instances", "bbox")} for it in self.plan]
        d = {"plan": clean, "env": {k: v for k, v in self.env.items()
                                    if k in ("floor_texture", "sky_hdri")}, "cam": self.cam}
        try:
            json.dump(d, open(os.path.join(self.wd, "plan.json"), "w"), indent=2)
        except Exception as e:
            print("[agent] save failed:", e)

    def item(self, name):
        s = ps.slug(name)
        for it in self.plan:
            if ps.slug(it["name"]) == s:
                return it
        return None


def tool_shelf_search(ctx, a):
    q, kind = a.get("q", ""), a.get("kind", "model")
    n = int(a.get("n") or 12)
    sort = a.get("sort") or ("relevance" if kind == "model" else "popular")
    try:
        d = ps.shelf_json("/api/find?" + ps.urllib.parse.urlencode(
            {"q": q, "kind": kind, "n": n, "sort": sort}))
    except Exception as e:
        return "search failed: " + str(e), []
    rows = d.get("items") or []
    return (f"total={d.get('total')} ({kind})\n" + _fmt_rows(rows) + "\n"
            "download works for glb/gltf/zip packs (ext column); other formats will fail"), []


def tool_shelf_item(ctx, a):
    out = []
    for sid in (a.get("ids") or [])[:8]:
        try:
            it = ps.shelf_json("/api/item/" + ps.urllib.parse.quote(sid, safe=""))
            out.append(f"{sid}\n  name={it.get('name')} sub={it.get('sub')} src={it.get('source')} "
                       f"dl={it.get('downloads')} meta={json.dumps(it.get('meta'))}\n  "
                       f"desc={str(it.get('desc') or '')[:300]}\n  tags={','.join((it.get('tags') or [])[:12])}")
        except Exception as e:
            out.append(f"{sid}: error {e}")
    return "\n".join(out), []


def tool_shelf_previews(ctx, a):
    ids = (a.get("ids") or [])[:12]
    imgs = []
    pdir = os.path.join(ctx.wd, "previews")
    os.makedirs(pdir, exist_ok=True)
    for sid in ids:
        try:
            data = ps._http(ps.SHELF + "/api/thumb/" + ps.urllib.parse.quote(sid, safe=""), timeout=60)
            p = os.path.join(pdir, ps.slug(sid) + "_thumb.webp")
            open(p, "wb").write(data)
            imgs.append((sid, p))
        except Exception as e:
            print("[agent] thumb failed", sid, e)
    return "previews attached in this order: " + ", ".join(s for s, _ in imgs), imgs


def tool_plan(ctx, a):
    if a.get("clear"):
        ctx.plan.clear()
    for name in (a.get("remove") or []):
        it = ctx.item(name)
        if it:
            ctx.plan.remove(it)
    for up in (a.get("update") or []):
        it = ctx.item(up.get("name", ""))
        if it:
            for k in ("count", "place", "rot", "slot", "note"):
                if k in up:
                    it[k] = up[k]
    for ad in (a.get("add") or []):
        name = ps.slug(str(ad.get("name") or ad.get("id") or "item"))
        it = ctx.item(name)
        rec = {"name": name, "id": ad.get("id") or ad.get("shelf_id") or (it or {}).get("id"),
               "count": max(1, int(ad.get("count") or 1)),
               "place": ad.get("place") or "floor", "rot": float(ad.get("rot") or 0.0),
               "slot": ad.get("slot") or "center", "note": ad.get("note") or "",
               "status": "pending"}
        if it:
            it.update(rec)
        else:
            ctx.plan.append(rec)
    ctx.save()
    rows = [f"{it['name']} x{it['count']} place={it['place']} id={it.get('id')} "
            f"{'asset=ok' if it.get('asset') else ''}" for it in ctx.plan]
    return f"plan ({len(ctx.plan)} types, {sum(i['count'] for i in ctx.plan)} instances):\n" + "\n".join(rows), []


def tool_set_env(ctx, a):
    prev = dict(ctx.env)
    for k in ("floor_texture", "sky_hdri"):
        if k in a and a[k] is not None:
            ctx.env[k] = a[k]
    ctx.env = ps.fetch_env(ctx.env, ctx.wd)
    if ctx.env.get("floor_fetch_error"):
        ctx.env["floor_texture"] = prev.get("floor_texture")
        ctx.env["floor_maps"] = prev.get("floor_maps") or {}
        ctx.env["floor_fetch_error"] = (ctx.env.get("floor_fetch_error", "") +
                                        " (reverted to previous floor texture — pick another)")
    if ctx.env.get("sky_fetch_error"):
        ctx.env["sky_hdri"] = prev.get("sky_hdri")
        ctx.env["sky_path"] = prev.get("sky_path")
        ctx.env["sky_fetch_error"] = (ctx.env.get("sky_fetch_error", "") +
                                      " (reverted to previous sky — pick another)")
    ctx.save()
    fm = ctx.env.get("floor_maps") or {}
    return (f"env: floor_texture={ctx.env.get('floor_texture')} maps={sorted(fm.keys())} "
            f"err={ctx.env.get('floor_fetch_error')} | sky_hdri={ctx.env.get('sky_hdri')} "
            f"hdr_file={'yes' if ctx.env.get('sky_path') else 'no'} "
            f"err={ctx.env.get('sky_fetch_error')}"), []


def tool_fetch(ctx, a):
    if not ctx.plan:
        return "plan is empty — call plan(add=[...]) first", []
    adir = os.path.join(ctx.wd, "assets")
    os.makedirs(adir, exist_ok=True)
    lines = []
    for it in ctx.plan:
        if it.get("asset"):
            continue
        sid = it.get("id")
        if not sid:
            lines.append(f"{it['name']}: NO ID — set id in plan add/update")
            continue
        dest = os.path.join(adir, ps.slug(it["name"]) + ".glb")
        if not os.path.exists(dest):
            try:
                data = ps._http(ps.SHELF + "/api/download/" + ps.urllib.parse.quote(sid, safe=""),
                                timeout=300)
                tmp = os.path.join(adir, ".tmp_" + ps.slug(it["name"]))
                if not ps.to_glb(data, dest, tmp):
                    lines.append(f"{it['name']} ({sid}): download is not a glb/gltf/zip (failed to convert)")
                    it["fetch_error"] = "not convertible"
                    continue
            except Exception as e:
                lines.append(f"{it['name']} ({sid}): download failed: {e}")
                it["fetch_error"] = str(e)
                continue
        try:
            lo, hi = ps.glb_bbox(dest)
            v, t, mats = ps.glb_stats(dest)
            size = [round(hi[k] - lo[k], 2) for k in range(3)]
            it["asset"] = os.path.relpath(dest, ctx.wd)
            it["status"] = "shelf"
            it["bbox"] = [list(lo), list(hi)]
            it["size_real"] = size
            ctx.asset_rows[it["name"]] = {"size": size, "tris": t, "mats": mats}
            big = " ** HUGE (whole building/scene kit) **" if max(size) > 25 else ""
            lines.append(f"{it['name']} ({sid}): ok {size[0]}x{size[1]}x{size[2]} m, {t} tris, "
                         f"{mats} materials{big}")
        except Exception as e:
            lines.append(f"{it['name']}: bbox failed {e}")
    ctx.save()
    return "\n".join(lines), []


def tool_build(ctx, a, engine="eevee", out="out/preview.png"):
    if a and a.get("camera"):
        for k, v in a["camera"].items():
            if v is not None:
                ctx.cam[k] = v
    ctx.cam["lens"] = max(18.0, min(35.0, float(ctx.cam.get("lens") or 28)))
    ctx.cam["mult"] = max(1.25, min(4.0, float(ctx.cam.get("mult") or 1.25)))
    ctx.cam["el"] = max(8.0, min(65.0, float(ctx.cam.get("el") or 30)))
    items = [it for it in ctx.plan if it.get("asset")]
    if not items:
        return "no fetched assets in plan — call fetch_assets()", []
    if ctx.previews >= 10:
        return "preview budget (10) used up — finalize or fix the plan without more previews", []
    if (ctx.env.get("floor_texture") and not ctx.env.get("floor_maps")) or \
            (ctx.env.get("sky_hdri") and not ctx.env.get("sky_path")):
        ctx.env = ps.fetch_env(ctx.env, ctx.wd)
    obstacles = [it["name"] for it in ctx.plan if not it.get("asset")]
    try:
        objs, frame = ps.stage_build(items, ctx.wd, ctx.cam, ctx.env, engine=engine, out=out)
    except SystemExit as e:
        return f"build failed: {e}", []
    png = os.path.join(ctx.wd, out)
    qa = ps.run_qa(items, ctx.wd, ctx.env, ctx.cam, png)
    ctx.previews += 1
    lines = [f"built {qa['instances']} instances / {qa['types']} types; collisions={qa['collisions']} "
             f"floating={qa['floating']}; instances={qa['instances']}; camera={ctx.cam}",
             "objects (name xcount size_m): " + "; ".join(
                 f"{o['name']}x{o['count']} {o['size_m']}" for o in qa.get("objects") or [])[:1500],
             "size_mismatch: " + json.dumps(qa["size_mismatch"])[:400]]
    if obstacles:
        lines.append("plan items with no asset (skipped): " + ", ".join(obstacles))
    if engine == "cycles":
        lines.append(f"render: {png}")
    return "\n".join(lines), [(out, png)]


def run(goal, wd, model=None, max_steps=70, seed_plan=True):
    model = model or ps.DEFAULT_MODEL
    os.makedirs(wd, exist_ok=True)
    ctx = Ctx(wd)
    ctx.goal = goal
    pj = os.path.join(wd, "plan.json")
    if seed_plan and os.path.exists(pj):
        try:
            d = json.load(open(pj))
            ctx.plan = d.get("plan") or []
            ctx.env.update(d.get("env") or {})
            ctx.cam.update(d.get("cam") or {})
        except Exception:
            pass
    msgs = [{"role": "system", "content": AGENT_SYS},
            {"role": "user", "content": "Goal: " + goal + "\nBuild it now. Work dir: " + wd}]
    t0 = time.time()
    for step in range(max_steps):
        d = ps.relay(msgs, tools=TOOLS, model=model, max_tokens=1400, timeout=300)
        m = d["choices"][0]["message"]
        text = (m.get("content") or "").strip()
        if text:
            print(f"[agent {step}] {text[:200]}")
        msgs.append({k: v for k, v in m.items() if k in ("role", "content", "tool_calls")})
        tcs = m.get("tool_calls") or []
        if not tcs:
            if ctx.done:
                break
            msgs.append({"role": "user", "content": "Continue with tool calls; call finalize() when done."})
            continue
        imgs = []
        for tc in tcs:
            name = tc["function"]["name"]
            try:
                args = json.loads(tc["function"].get("arguments") or "{}")
            except Exception:
                args = {}
            print(f"[agent {step}] -> {name} {json.dumps(args)[:180]}")
            try:
                if name == "shelf_search":
                    out, im = tool_shelf_search(ctx, args)
                elif name == "shelf_item":
                    out, im = tool_shelf_item(ctx, args)
                elif name == "shelf_previews":
                    out, im = tool_shelf_previews(ctx, args)
                elif name == "plan":
                    out, im = tool_plan(ctx, args)
                elif name == "set_env":
                    out, im = tool_set_env(ctx, args)
                elif name == "fetch_assets":
                    out, im = tool_fetch(ctx, args)
                elif name == "build_preview":
                    out, im = tool_build(ctx, args, engine="eevee", out="out/preview.png")
                elif name == "finalize":
                    out, im = tool_build(ctx, args, engine="final", out="out/render.png")
                    ctx.done = True
                else:
                    out, im = "unknown tool " + name, []
            except Exception as e:
                out, im = f"tool {name} failed: {e}", []
                print(f"[agent {step}] !! {name}: {e}")
            msgs.append({"role": "tool", "tool_call_id": tc["id"], "content": out[:6000]})
            imgs += im
        if imgs:
            content = [{"type": "text", "text": "Attached images: " + ", ".join(l for l, _ in imgs)}]
            for lbl, p in imgs:
                content.append({"type": "text", "text": lbl})
                content.append(_img_block(lbl, p))
            msgs.append({"role": "user", "content": content})
        if ctx.done:
            break
    ctx.save()
    json.dump([{"step": i, "role": m.get("role"), "name": (m.get("tool_calls") or [{}])[0].get("function", {}).get("name") if m.get("tool_calls") else None,
                "text": (m.get("content") or "")[:400]} for i, m in enumerate(msgs)],
              open(os.path.join(wd, "agent_log.json"), "w"), indent=1)
    print(f"[agent] done in {time.time() - t0:.0f}s, {len(msgs)} messages, previews={ctx.previews}")
    return ctx


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("goal")
    ap.add_argument("--dir", default=os.getcwd())
    ap.add_argument("--model", default=None)
    ap.add_argument("--max-steps", type=int, default=70)
    ap.add_argument("--fresh", action="store_true")
    a = ap.parse_args()
    wd = os.path.abspath(a.dir)
    if a.fresh and os.path.exists(os.path.join(wd, "plan.json")):
        os.remove(os.path.join(wd, "plan.json"))
    run(a.goal, wd, model=a.model, max_steps=a.max_steps)


if __name__ == "__main__":
    main()

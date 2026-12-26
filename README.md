# guyscode-harness

A thin, isolated harness. Pass a goal. The Guyscode relay model (`gpt-6.3-astra`) drives the shell in one directory and builds the thing: Baku (headless Blender), Sculta (CAD parts), Bob (renders), Shelf (marketplace assets), python3.

The harness is for 3D work. Hermes Agent (or you) writes the goal. The relay model does the modelling.

## Isolation

The relay sees only three things:

1. A short fixed system prompt (~500 characters, in `SYS`).
2. Your goal text.
3. The output of the commands it asked for.

The relay does not see Hermes memory, the Hermes system prompt, Hermes tool schemas, or any other file.

### Sandbox (kernel-enforced)

Each command runs in a forked child that applies a [Landlock](https://landlock.io/) ruleset before `exec`. Landlock is unprivileged and cannot be undone by the process.

| Access | Where |
| --- | --- |
| Read + write | the work directory only (plus `.harness/home` and `.harness/tmp`, which become `$HOME` and `$TMPDIR`) |
| Read-only | `/usr /bin /sbin /lib* /etc /opt /proc /sys /run`, `/dev` (rw, for the GPU), `~/.local/bin`, `~/.local/share/sculta`, `~/.local/share/baku`, `~/Projects/shelf`, `~/.hermes/tools/python-*` |
| Denied | everything else in `/home`, including `~/.hermes`, `~/Wiki`, `~/Projects`, other users' files |

- TCP connect is restricted to port `8041` only (the local Shelf API). No other outbound network.
- The child gets a clean environment: no `GUYSCODE_API_KEY`, no Hermes variables. The API key stays in the parent.
- No shell. The command line is split with `shlex` into argv and exec'd directly, so `;`, `|`, `>`, `$()` are not interpreted.
- argv[0] must be one of the allowed programs (`--tools`, default: `sculta bob ba shelf python3 ls cat head mkdir cp mv unzip`).
- Any argument starting with `/` or `~`, or containing `..`, is refused before execution.
- Each command has a 600 s timeout. Tool output is cut at 4000 characters.

The harness refuses to run at all if Landlock is missing or older than ABI 4 (no TCP rule support).

## Requirements

- Linux kernel with Landlock ABI 4+ (kernel 6.7+; this host: 6.17, ABI 7).
- Python 3 (standard library only).
- `GUYSCODE_API_KEY` in the environment, or a `GUYSCODE_API_KEY=` line in `~/.hermes/.env`.
- Optional, for 3D work: `ba`, `sculta`, `bob`, `shelf` on `PATH` (or `~/.local/bin`).

## Install

```sh
mkdir -p ~/.hermes/scripts ~/.local/bin
cp guyscode_harness.py ~/.hermes/scripts/guyscode_harness.py
cp guysc ~/.local/bin/guysc
chmod +x ~/.local/bin/guysc
```

## Use

```sh
guysc "Model a 80x40x4 mm plate with two 4.4 mm through holes, 28 mm apart. Export out/bracket.stl and render out/bracket.png." --dir ~/Projects/bracket --steps 20
```

Flags:

| Flag | Default | Meaning |
| --- | --- | --- |
| `--dir` | current directory | Work directory. Created when missing. The only writable tree. |
| `--steps` | 40 | Maximum model turns. |
| `--model` | `gpt-6.3-astra` | Relay model. |
| `--tools` | see above | Comma list of allowed argv[0] names. |
| `--quiet` | off | Print only the final line and the result block. |

## Reading the result

At the end the harness prints a manifest of every file created or changed in the work directory, largest first, then one of:

- `DONE VERIFIED: n output file(s)` — the model replied `DONE` and at least one model/render file (`.stl .glb .gltf .fbx .blend .obj .usdz .step .3mf .png .jpg .exr .hdr .mp4`) was written.
- `WARNING: model said DONE but no model/render file was created`.
- `INCOMPLETE: model never replied DONE`.

The same data goes to `<workdir>/.harness/manifest.json` (`goal`, `model`, `steps`, `done`, `files`). Exit code is `0` when verified, `2` otherwise.

The harness also writes `<workdir>/scene-report.md`: the object table the model wrote to `scene.json` (name, source `shelf`/`modeled`, shelf id, url, verts, tris, materials, totals), every `shelf pull` with its id and duration, a per-command timeline (step, seconds, exit), the file manifest, and `plan.md`. `DONE` without `scene.json` is a warning, not verified.

## Known limits

- **System prompt length.** The relay answers HTTP 503 when the system prompt is longer than about 700 characters and tools are attached. Keep `SYS` short; put details in the goal.
- **Random 503.** The relay also returns 503 at random. `call()` retries 10 times with a 3 s to 20 s backoff.
- **Shelf models.** `shelf pull` on an innerscene (`isrc:`) id gets the real viewer GLB (textured, tens of thousands of tris); Shelf's `/api/download` mirrors it instead of InnerScene's placeholder slab. So pull Shelf models first and model only the gaps.
- **External files.** To model from a file outside the work directory, copy it into the work directory first.
- **Baku paths.** `ba script file.js --root .` makes relative paths in the script work from the work directory. Without `--root .`, use a path relative to the cwd inside the script.
- **UDP is not restricted** by Landlock; only TCP connect/bind is. DNS lookups still work, nothing else.
- **New toolchain paths.** If a tool is installed somewhere new, add that path to `_readable_paths()` or the sandbox blocks it.

## Files

- `guyscode_harness.py` — the harness. One file, no dependencies.
- `guysc` — shell wrapper. Runs the harness from `~/.hermes/scripts/`.

## License

MIT


## Propshop pipeline (Shelf-first)

`~/.local/bin/propshop "goal" --dir DIR [--rounds 3]`

The relay model makes four small judgement calls; everything between is code.

1. **list** — goal -> JSON shopping list (`name`, `query`, `place` = `floor` / `on:<item>` / `front:<item>`, `slot` = center/left/right/back-*/front-*, `size_m`, `note`) -> `shopping.json`.
2. **search** — harness queries Shelf (`/api/find`, kind=model), keeps ids whose file is `.glb`/`.gltf`, grabs `/api/thumb` previews.
3. **pick** — ALL candidates for every item go to the relay model in ONE call as images; it returns a visually cohesive set (`{"picks": {name: index | "model"}}`).
4. **fetch** — harness downloads picks (`/api/download`), converts `.gltf` packs to a single `.glb` with `npx @gltf-transform/cli copy`.
5. **gaps** — only for `"model"` items: a short relay loop writes a bob script (one plain command per call, no pipes); harness runs `bob eval --out assets/<name>.glb` itself if needed.
6. **build + refine** — deterministic: glb bounding boxes (glTF Y-up -> Z-up), slot placement on parent top faces, generated `assemble.js` (imports each asset under a parent empty, rotation about Z, floor, 3 area lights, perspective camera), `ba session.save` -> `scene.blend`, Cycles CPU -> `out/render.png`, `scene.json`, `scene-report.md`. Then the relay model looks at the render plus object stats and returns JSON deltas (`fixes`: dx/dy/dz/rot per object, optional `camera` az/el/mult) — rebuild and repeat, up to `--rounds` (3) times, `refine.log` records each round.

`--stack bob` on `guysc` is the older one-shot sculta+bob contract (no Shelf, no .blend).

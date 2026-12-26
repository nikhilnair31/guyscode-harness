# guyscode-harness

A thin, isolated harness. Pass a goal. The Guyscode relay model (`gpt-6.3-astra`) drives the shell in one directory and builds the thing: Baku (headless Blender), Sculta (CAD parts), Bob (renders), Shelf (marketplace assets), python3.

The harness is for 3D work. Hermes Agent (or you) writes the goal. The relay model does the modelling.

## Isolation

The relay sees only three things:

1. A short fixed system prompt (~470 characters, in `SYS`).
2. Your goal text.
3. The output of the commands it asked for.

The relay does not see Hermes memory, the Hermes system prompt, Hermes tool schemas, or any other file.

The model gets one tool: `run`. `run` takes one shell command and starts it inside the work directory.

- Commands must start with an allowed program (`--tools`, default: `sculta bob ba shelf python3 ls cat head mkdir cp mv unzip`).
- Commands must not contain `..`, `~`, `$`, `/home`, or `/root`. The model stays inside the work directory.
- Each command has a 600 s timeout. The tool output is cut at 4000 characters.

## Requirements

- Python 3 (standard library only).
- `GUYSCODE_API_KEY` in the environment, or a `GUYSCODE_API_KEY=` line in `~/.hermes/.env`.
- Optional, for 3D work: `ba`, `sculta`, `bob`, `shelf` on `PATH`.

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
| `--dir` | current directory | Work directory. Created when missing. All commands start here. |
| `--steps` | 40 | Maximum model turns. |
| `--model` | `gpt-6.3-astra` | Relay model. |
| `--tools` | see above | Comma list of allowed command prefixes. |
| `--quiet` | off | Print only the final line. |

The harness prints each step, each command, and the start of its output. It ends with `FINAL:` and the model's last message. The model must reply `DONE` after it checks the output files.

## Known limits

- **System prompt length.** The relay answers HTTP 503 when the system prompt is longer than about 700 characters and tools are attached. Keep `SYS` short. Put details in the goal.
- **Random 503.** The relay also returns 503 at random. `call()` retries 10 times with a 3 s to 20 s backoff.
- **External files.** The model cannot leave the work directory by command. To reference a file outside it, run the tool from that directory or copy the file in.
- **Baku paths.** `ba script file.js --root .` makes relative paths in the script work from the work directory. Without `--root .`, use an absolute path inside the script.

## Files

- `guyscode_harness.py` — the harness. One file, no dependencies.
- `guysc` — shell wrapper. Runs the harness from `~/.hermes/scripts/`.

## License

MIT

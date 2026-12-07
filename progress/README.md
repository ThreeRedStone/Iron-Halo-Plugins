# progress

A **progress bar in the un REPL** that any source can feed. A source reports a key, how much is done and the total, and every live key is drawn in the screen's `progress` cell. The plugin ships no source of its own: code inside un fires `Progress`, and anything else is a hook run under the shipped helper (see Writing a source).

An **aftermarket** plugin: a separate distribution that declares the `un.plugins` entry-point group. Installing it is not enough to run it — un loads it only once `.un/config.toml` names it in `enable_plugin`.

How the events, the bar and the polling work is set out in [the progress plugin](../../../docs/wiki/un/progress.md).

## Install

With any Python 3.11 or later, on Windows, Linux or macOS:

```sh
python /path/to/progress/install.py <project>
```

`<project>` defaults to the current directory. The script finds the runtime (the un_home path its `un_home` key names, else the project when it holds un's runtime, else `~/.local/share/un`; `--runtime PATH` overrides, and a chosen path that holds no runtime stops the script, naming it), copies this folder to `<runtime>/src/un/plugins/progress`, pins it there, runs `pixi install`, runs `un plugins enable progress`, and then copies `progress_helper.py` into `<project>/.un/hooks/progress/`, made executable. Each step stops the script if it fails, so a failed install enables nothing and copies no helper. A helper already there is kept, and the script names it. A helper or source hook from before the plugin read published stdout writes a `.un/progress/` file the plugin no longer reads, so its bar stays empty: replace that helper with this folder's `progress_helper.py`, add `publish: progress` to each source hook, and delete the old `.un/progress/` folder.

A project deployed with `un deploy` can also list this folder in `<project>/deploy/plugins.txt`, one line; every `python install.py` in `<project>/deploy/` then copies and pins it with this script's `stage`, reinstalls the container's environment, and enables it, so a rebuild keeps it.

To do it by hand instead:

1. Copy this folder to `<runtime>/src/un/plugins/progress`.
2. Under `[pypi-dependencies]` in `<runtime>/pixi.toml` (not `[dependencies]`, which is conda's table and refuses `editable`), add `un-progress = { path = "src/un/plugins/progress", editable = true }`.
3. Install: `pixi install` in the runtime, or on the container route `python install.py` in `<project>/deploy/`.
4. Enable: `python run.py plugins enable progress` on the container route, else `un plugins enable progress` in the project.
5. Copy `progress_helper.py` into `<project>/.un/hooks/progress/` and run `chmod +x` on it; the hooks plugin runs only an executable script.

### Out of process

On the native and development routes the plugin can instead run in its own process, from an environment of its own. Build the environment, install this folder into it, then add and enable it:

```sh
python -m venv /abs/path/progress-env
/abs/path/progress-env/bin/pip install /abs/path/to/progress
un plugins add /abs/path/to/progress --environment /abs/path/progress-env
un plugins enable progress
```

`--environment` names the environment's own directory, the one holding `bin/python`. An environment built inside this folder, at `.venv` or `.pixi/envs/default`, is found without it, `.venv` first. `un plugins add` also copies `progress_helper.py` into the project's `.un/hooks/progress/`, made executable, keeping one already there.

With its `[progress]` entry in `.un/plugins.toml`, and no install of it in un's own environment, it runs out of process and draws the same bar from the same sources, fires the same `ProgressStart` and `ProgressEnd`, and takes the same cell options; un serves the fires it makes while answering a hook as part of that hook's call, so a slow hook on its events does not stop it. Installed in un's environment as well, it runs in process. The entry, the plugin's log and what a stopped plugin does are in [Running a plugin out of process](../../../src/un/defaults/howto/howto-plugin.md#running-a-plugin-out-of-process).

## Configure

Place the cell in a skin's `[rows]`, and optionally style the `progress` role it publishes in, which draws plain otherwise:

```toml
[rows]
pulse = ["pulse", "progress 30%"]

[roles]
progress = "bold cyan"
```

That draws the default look, one 20-character segment per live key with the percent where the done part meets the rest, then the current step and the label: `██18%▒▒▒▒▒▒▒▒▒▒▒▒ S2`. Several live keys are joined by `  |  `.

To change the look, write the cell as an inline table with any of these options; an option left out keeps its default:

```toml
[rows]
pulse = ["pulse", {cell = "progress", share = 30, character_length = 24, full = "#", empty = "-", text = "{full}{percent}{empty} {step}", full_style = "#a3be8c", empty_style = "dim"}]
```

| Option | Default | What it sets |
|---|---|---|
| `character_length` | `20` | each key's whole segment, bar and text together; the bar takes what the text leaves |
| `full` | `█` | the done glyph |
| `empty` | `▒` | the to-do glyph |
| `text` | `{full}{percent}{empty} {step} {label}` | the format; its fields are `{full}`, `{empty}`, `{percent}`, `{step}`, `{label}`, `{done}` and `{total}` |
| `full_style`, `empty_style`, `text_style` | the `progress` role | what `{full}`, `{empty}` and the rest of the text, the `  \|  ` between keys included, are painted in: a skin role name or a rich style string |

A bad or unknown option is reported once and keeps its default; a style that is neither a role nor a rich style draws unstyled and is reported once. How the bar is measured from `text` is under "The bar in the REPL" in [the progress plugin](../../../docs/wiki/un/progress.md#the-bar-in-the-repl). On a terminal that draws `█` and `▒` two columns wide, an ASCII `full` and `empty` keeps the segment to its length.

The options are read when un starts: after editing them, quit un and start it again.

The helper can go into un_home's `.un/hooks/progress/` instead, to serve every project using that un_home. A copy does not follow the plugin: after upgrading it, delete the copy and run `install.py` again, or copy the file by hand.

## Writing a source

Code inside un reports with `fire("Progress", session=..., key=..., done=..., total=...)` and needs nothing from this section. Any other source is one markdown hook in `.un/hooks/` and one measuring script:

```markdown
---
name: import-progress
description: Feeds the nightly import to the progress bar.
trigger:
  event: ProgressSource
run: "@hooks/progress/progress_helper.py --key import --watch logs/import/*.log -- import-progress.py"
publish: progress
visibility: false
---
```

`publish: progress` is what hands the helper's stdout to the plugin: the hooks plugin broadcasts it as `HookPublished`, and a hook without the key reports nothing. With the hooks plugin disabled no hook runs, so the bar shows only reports fired from inside un.

`--watch` takes a glob relative to the project root and can be repeated. The measuring script after `--` is found beside the helper, or by a path relative to the helper's folder (`../../<dir>/script.py` from `.un/hooks/progress/`), so a source can keep its script with the code it measures. When a watched file changes, and every 30 seconds while the key is live, the helper runs the measuring script in the project root with the hook payload on stdin. The script prints one JSON object:

```json
{"done": 2, "total": 5, "label": "tables"}
```

`done` and `total` are integers. `label` is a string drawn as `{label}`, `steps` a list of short step names of which the current one, `steps[done]`, is drawn as `{step}`, and `end: true` ends the key before `done` reaches `total`. A script that exits non-zero, prints nothing or runs past 100 seconds is reported once, naming the key. Enable the hook with its own `[hooks.<name>]` table.

## Known limitations

**No config table of its own.** `.un/config.toml` refuses a table an aftermarket plugin would own (issue 454), so each source's watch list lives in its hook's `run:` line.

The plugin's other limits, with what to do about each, are under "Limits" in [the progress plugin](../../../docs/wiki/un/progress.md#limits):

- POSIX only: the hook scripts run by their shebang.
- The bar appears only after the first prompt, when the polling thread starts.
- A source whose first report is already final is never drawn, so work that finished before launch does not show.
- A `publish: progress` hook on an event the plugin fires (`Progress`, `ProgressStart`, `ProgressEnd`) has its report acted on, but un does not run that hook again from within its own run, and says so once per session.
- A `progress` cell is dropped at launch while the plugin is off, and a `/reload` that enables it needs a restart to bring the cell back.
- A `/reload` that drops the plugin and enables it again draws the default look until un restarts.

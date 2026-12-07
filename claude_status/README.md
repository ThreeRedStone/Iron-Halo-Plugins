# claude_status

Shows the **Claude API's state** from [status.claude.com](https://status.claude.com) in the REPL's `claude_status` cell, as a `●` in one colour:

| Skin role | Default | The "Claude API (api.anthropic.com)" component is |
|---|---|---|
| `claude_status_ok` | green `#3fb950` | `operational` |
| `claude_status_degraded` | yellow `#d29922` | `degraded_performance` or `under_maintenance` |
| `claude_status_partial` | orange `#db6d28` | `partial_outage` |
| `claude_status_major` | red `#f85149` | `major_outage` |
| `claude_status_unknown` | grey `#6e7681` | unknown: not read yet, the page could not be read, or no un has refreshed it for 3 minutes |

The defaults are exact colours, so the terminal's palette does not repaint them. A theme recolours any state by naming its role under `[roles]`, for example `claude_status_ok = "#a3be8c"`; a theme that names none draws the defaults.

It updates while the REPL sits idle, with no turn running, so a REPL left open shows the current state when you come back.

An **aftermarket** plugin: ün loads it only once `.un/config.toml` names it in `enable_plugin`.

## Install

```sh
python /path/to/claude_status/install.py <project>
```

The script works as the other aftermarket plugins' `install.py` does: it copies this folder into the runtime, pins it, runs `pixi install`, then runs `un plugins enable claude_status`. Installed into a un_home, enable it in each project with `un plugins enable claude_status`.

## Place the cell

Name the cell in a skin's `[rows]`, for example beside the status bar:

```toml
[rows]
status_bar = ["status_bar 85%", "claude_status 15%"]
```

As an inline table it takes one option, `text`, the string drawn in the status colour (default `●`):

```toml
status_bar = ["status_bar 85%", {cell = "claude_status", share = 15, text = "API ●"}]
```

A bad or unknown option is a launch line and keeps its default.

## How it works

Every un process that places the cell shares one file, `claude_status.json` in un_home's `.un/` (in the project's `.un/` when the project sets `un_home = false`). Each process re-reads it every 5 seconds and draws it. Once the saved status is 60 seconds old, the one process that takes the lock on `claude_status.lock` beside it reads `https://status.claude.com/api/v2/components.json` and rewrites the file; the others keep drawing the file. However many REPLs are open, the status page is read about once a minute, and a REPL opened after a while away reads it at once.

The interval, the re-read tick and the component id are constants in `un_claude_status.py`; the cli refuses a top-level config table an aftermarket plugin would own (issue 454), so there is no config key for them yet.

## Known limitations

- In process only; it has no out-of-process mode.
- On Windows, which has no `fcntl`, each process fetches on its own schedule.
- A container whose un_home mount is read-only keeps its status to itself, and fetches once a minute on its own.
- The cell is filled only by a REPL that places it; `un run` never polls.

## Remove

Run `un plugins disable claude_status`, take the cell out of the skin, and delete `claude_status.json` and `claude_status.lock` from un_home's `.un/`.

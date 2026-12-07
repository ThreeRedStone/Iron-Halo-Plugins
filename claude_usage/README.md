# claude_usage

Shows the Claude subscription's **weekly (7-day) usage** in the REPL's `claude_usage` cell: a bar, the percent used, and the day you would run out if you keep the average rate you have had since the week started. A day after the reset shows as the reset's day, so the reset's weekday in the cell means the limit lasts the week.

```
██████▒▒▒▒▒▒ 55% Sat     at this rate the limit runs out on Saturday
███▒▒▒▒▒▒▒▒▒ 30% Tue     at this rate the limit lasts until the reset on Tuesday
```

An **aftermarket** plugin: ün loads it only once `.un/config.toml` names it in `enable_plugin`. It needs the `claude_subscription` plugin enabled, because that plugin's OAuth login (`un login`) supplies the token.

## Install

```sh
python /path/to/claude_usage/install.py <project>
```

The script works as the other aftermarket plugins' `install.py` does: it copies this folder into the runtime, pins it, runs `pixi install`, then runs `un plugins enable claude_usage`.

### Out of process

On the native and development routes the plugin can instead run in its own process, from an environment of its own. Build the environment, install this folder into it, then add and enable it:

```sh
python -m venv /abs/path/claude-usage-env
/abs/path/claude-usage-env/bin/pip install /abs/path/to/claude_usage
un plugins add /abs/path/to/claude_usage --environment /abs/path/claude-usage-env
un plugins enable claude_usage
```

`--environment` names the environment's own directory, the one holding `bin/python`. An environment built inside this folder, at `.venv` or `.pixi/envs/default`, is found without it, `.venv` first.

With its `[claude_usage]` entry in `.un/plugins.toml`, and no install of it in un's own environment, it runs out of process, its fetch on a thread of its own process, and draws the same cell; installed in un's environment as well, it runs in process. The entry, the plugin's log and what a stopped plugin does are in [Running a plugin out of process](../../../src/un/defaults/howto/howto-plugin.md#running-a-plugin-out-of-process).

## Place the cell

Name the cell in a skin's `[rows]`. As a bare name, it uses the defaults:

```toml
[rows]
pulse = ["pulse", "claude_usage 20%", "tips"]
```

As an inline table, it takes these options:

```toml
pulse = ["pulse", {cell = "claude_usage", share = 20, character_length = 20, full = "█", empty = "░"}, "tips"]
```

| Option | Default | Meaning |
|---|---|---|
| `character_length` | `20` | Columns the whole text takes; the bar gets what the other text leaves. |
| `full`, `empty` | `"█"`, `"▒"` | The bar's glyphs. |
| `text` | `"{full}{empty} {percent} {out}"` | The layout. `{percent}` is the percent used. `{out}` is the projected lockout day, the reset's day when that comes later, and empty before any usage or at 100%. `{reset}` is the reset day. |
| `full_style`, `empty_style`, `text_style` | the cell's | A skin role or a rich style for each part. |

A bad or unknown option is reported once and keeps its default.

## How it works

At session start and at each turn, the plugin redraws the saved value and compares the host clock with the `checked_at` time saved in `<project>/.un/claude_usage.json`. Once `INTERVAL_HOURS` (2) have passed, it calls `GET https://api.anthropic.com/api/oauth/usage` on a background thread, so the turn never waits on the network, and saves the `weekly_all` limit's percent and reset time. The time is saved before the fetch, so a failing endpoint is retried once per interval and is reported once. A saved value with no measurement time is fetched once at launch whatever the interval.

The projection takes the week's start as the reset minus 7 days, and uses the rate up to the last successful fetch. Early in the week it rests on only a few hours of use, so expect it to swing until a day or two has passed.

The endpoint is the one Claude Code's `/usage` reads. It is undocumented, so a change to its answer shows up as this plugin's reported error rather than as a wrong number.

## Configure

`INTERVAL_HOURS` is a constant in `un_claude_usage.py`. The cli refuses an unknown top-level table in `.un/config.toml`, so there is no config key for it yet.

## Remove

Run `un plugins disable claude_usage`, take the cell out of the skin, and delete `.un/claude_usage.json`.

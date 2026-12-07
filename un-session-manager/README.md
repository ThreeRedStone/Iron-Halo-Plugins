# un-session-manager

A send-time rolling window over un's message list, for a model whose context is small.

## What it is for

un sends the whole conversation on every provider call. Against a small model the endpoint truncates that itself. Oldest messages get cut silently, and the first thing off the front is the user's original request. The session degrades rather than failing, and the only trace is `prompt_eval_count` refusing to rise.

**The record on disk is untouched.** What the filter returns is a projection applied on the way out. `session.messages` keeps every message, so the transcript, `/resume` and un's cache invariant all still describe the whole conversation whatever one turn happened to send.

## Install

With any Python 3.11 or later, on Windows, Linux or macOS:

```sh
python /path/to/aftermarket/plugins/un-session-manager/install.py <project>
```

`<project>` defaults to the current directory. The script finds the runtime (the un_home path its `un_home` key names, else the project when it holds un's runtime, else `~/.local/share/un`; `--runtime PATH` overrides, and a chosen path that holds no runtime stops the script, naming it), copies this folder to `<runtime>/src/un/plugins/un-session-manager`, pins it there, runs `pixi install`, and only then names it in `enable_plugin`.

A project deployed with `un deploy` can also list this folder in `<project>/deploy/plugins.txt`, one line; every `python install.py` in `<project>/deploy/` then copies and pins it with this script's `stage`, reinstalls the container's environment, and enables it, so a rebuild keeps it.

To do it by hand instead: copy this folder to `<runtime>/src/un/plugins/un-session-manager`; under `[pypi-dependencies]` in `<runtime>/pixi.toml` (not `[dependencies]`, conda's table, which refuses `editable`) add `un-session-manager = { path = "src/un/plugins/un-session-manager", editable = true }`; install with `pixi install` in the runtime, or on the container route `python install.py` in `<project>/deploy/`; then run `un plugins enable un-session-manager` (`python run.py plugins enable un-session-manager` on the container route). Installing and enabling are two different things, and neither of them turns the filter on: nothing changes until a session names it.

The filter is called `rolling`, and it is selected with `--history`, which is un's flag for a send-time filter whatever plugin supplies one. The distribution's name does not appear here.

```sh
un chat --history rolling
```

Or, for any provider in `.un/config.toml`:

```toml
options.history = "rolling"
```

Or for one subagent only, in its `.un/agents/<name>.md` frontmatter — which is usually what you want, since a small model is normally a delegate rather than the main session:

```yaml
name: summariser
description: Condenses a long file
provider: local
history: rolling
```

### Out of process

On the native and development routes the plugin can instead run in its own process, from an environment of its own. Build the environment, install this folder into it, then add and enable it:

```sh
python -m venv /abs/path/session-manager-env
/abs/path/session-manager-env/bin/pip install /abs/path/to/un-session-manager
un plugins add /abs/path/to/un-session-manager --environment /abs/path/session-manager-env
un plugins enable un-session-manager
```

`--environment` names the environment's own directory, the one holding `bin/python`. An environment built inside this folder, at `.venv` or `.pixi/envs/default`, is found without it, `.venv` first.

With its `[un-session-manager]` entry in `.un/plugins.toml`, and no install of it in un's own environment, it runs out of process, and `--history rolling`, `options.history` and the `rolling` knobs below work as in process; each provider call sends the conversation to the plugin's process and takes the filtered list back. Installed in un's environment as well, it runs in process. The entry, the plugin's log and what a stopped plugin does are in [Running a plugin out of process](../../../src/un/defaults/howto/howto-plugin.md#running-a-plugin-out-of-process).

## Configure

Knobs live on the **provider**, under `[providers.<name>.options.rolling]` in `.un/config.toml`. `options` is the free-form per-profile table un already carries. There is no second config file, and there is no global setting: a context window belongs to an endpoint and its model, so a session or an agent that selects a small provider gets that provider's budget and nothing else needs saying.

```toml
[providers.local]
adaptor = "openai"
url = "http://localhost:11434/v1"
model = "qwen2.5:7b"

[providers.local.options.rolling]
budget = 24000          # tokens this send may spend. Unset: ask the endpoint.
reserve = 2048          # room left for the reply, subtracted from a probed window.
chars_per_token = 3.0   # the estimate's divisor. Lower estimates higher.
keep_spans = 1          # exchanges kept whatever the budget says.
```

Every key is optional and falls back on its own, so one mistyped value does not discard the rest. A provider with no `rolling` table gets the defaults, which means a probe if its adaptor registers one.

**`budget` wins outright and skips the probe.** A number you typed is a decision. Leave it unset and the plugin asks the endpoint what window the model runs in, through whatever `probe:` the provider's adaptor registers, then subtracts `reserve`. A budget is a window minus what the answer needs, which is why the two are different numbers.

Not every adaptor registers a probe. Of un's stock adaptors, `anthropic` does: it reads `max_input_tokens` from Anthropic's Models API. `openai` does not, because OpenAI's models endpoint reports no window, so the `local` profile above gets no probe. With no `budget` key and no probe, the plugin can size nothing, so it does nothing and says so once per session rather than guessing.

**`chars_per_token` is deliberately low.** English averages about four characters per token and code is denser. Three overestimates, which is the safe direction: an over-tight estimate drops more than it needed to, which the model works around, where an over-loose one is the silent truncation this exists to prevent. Measure your own and set it if you care.

## What it keeps

The original request, always. Then as many of the newest exchanges as fit, with a marker standing where the rest were.

The unit it drops is a **span** — one assistant message together with everything up to the next assistant message. That is what keeps the result legal: the `tool_result` blocks answering an assistant's `tool_use` blocks live in the message after it, and an operator `system` message has to be followed by an assistant turn. Cutting anywhere else orphans a call or strands operator text, and the API refuses both.

`keep_spans` is a floor rather than a target. Under a budget too small for even one exchange the filter still returns the newest one, because a model told only that its own last turn was dropped cannot act.

## What it does not do

- **It does not summarise the dropped span.** Dropping is deterministic and testable; summarising spends a turn on the model already short of context. This is the obvious next version.
- **It does not calibrate against `prompt_eval_count`.** The estimate is a fixed ratio and a reserve. Feeding the previous turn's real count back in is the second obvious version.
- **It does not tokenise.** A real tokenizer is a dependency and a model download for a number that only has to be conservative.
- **It does not fire on its own.** Enabling the plugin changes nothing until a session names the filter.

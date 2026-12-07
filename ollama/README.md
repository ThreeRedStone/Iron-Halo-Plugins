# ollama

Talk to a local **ollama** through its own `/api/chat`, rather than through its OpenAI compatibility layer. un already reaches ollama with `adaptor = "openai"`; this plugin exists for the three things that shim cannot carry.

1. **Context size.** Ollama's OpenAI API has no way to set it — their documentation directs you to bake a `Modelfile`. The native API takes `options.num_ctx` per request, which on a local model is the difference between a 4096-token truncation and the model's real ceiling.
2. **Thinking.** `openai_provider` drops `thinking` blocks because chat-completions has nowhere to put them. The native API carries `message.thinking` in both directions.
3. **Tool-call fidelity.** The shim serialises `function.arguments` to a JSON string that un parses back, so a model emitting slightly malformed JSON fails the turn. The native API sends `arguments` as an object already.

An **aftermarket** plugin: a separate distribution declaring the `un.plugins` entry-point group. Installing it is not enough to run it — un loads it only once `.un/config.toml` names it in `enable_plugin`.

## Requirements

A running ollama and a pulled model. No credential: ollama authenticates nobody, so `un login` is irrelevant here and a profile naming `api_key` is ignored.

## Install

With any Python 3.11 or later, on Windows, Linux or macOS:

```sh
python /path/to/ollama/install.py <project>
```

`<project>` defaults to the current directory. The script finds the runtime (the un_home path its `un_home` key names, else the project when it holds un's runtime, else `~/.local/share/un`; `--runtime PATH` overrides, and a chosen path that holds no runtime stops the script, naming it), copies this folder to `<runtime>/src/un/plugins/ollama`, pins it there, runs `pixi install`, and only then runs `un plugins enable ollama`. It stops before enabling if the install fails, because a name in `enable_plugin` that reaches nothing stops un starting at all.

A project deployed with `un deploy` can also list this folder in `<project>/deploy/plugins.txt`, one line; every `python install.py` in `<project>/deploy/` then copies and pins it with this script's `stage`, reinstalls the container's environment, and enables it, so a rebuild keeps it.

To do it by hand instead:

1. Copy this folder to `<runtime>/src/un/plugins/ollama`.
2. Under `[pypi-dependencies]` in `<runtime>/pixi.toml` (not `[dependencies]`, which is conda's table and refuses `editable`), add `un-ollama = { path = "src/un/plugins/ollama", editable = true }`.
3. Install: `pixi install` in the runtime, or on the container route `python install.py` in `<project>/deploy/`.
4. Enable: `python run.py plugins enable ollama` on the container route, else `un plugins enable ollama` in the project. The plugin name is `ollama`; the distribution is `un-ollama`.

### Out of process

On the native and development routes the plugin can instead run in its own process, from an environment holding its own `pypdf`. Build the environment, install this folder into it, then add and enable it:

```sh
python -m venv /abs/path/ollama-env
/abs/path/ollama-env/bin/pip install /abs/path/to/ollama
un plugins add /abs/path/to/ollama --environment /abs/path/ollama-env
un plugins enable ollama
```

`--environment` names the environment's own directory, the one holding `bin/python`. Without it, `add` uses an environment built inside the bundle, at `.venv` and then `.pixi/envs/default`.

With its `[ollama]` entry in `.un/plugins.toml`, and no install of it in un's own environment, it runs out of process and serves the same providers and `probe:ollama`; installed in un's environment as well, it runs in process. The entry, the plugin's log and what a stopped plugin does are in [Running a plugin out of process](../../../src/un/defaults/howto/howto-plugin.md#running-a-plugin-out-of-process).

## Configure

```toml
[providers.local]
adaptor = "ollama"
url     = "http://localhost:11434"
model   = "qwen2.5-coder:7b"
main    = true
options = { num_ctx = 32768 }
```

`url` carries scheme, host and port only — **no `/v1`**, which is the compatibility layer's path. The plugin appends `/api/chat` itself. `adaptor = "ollama"` is what this plugin claims and nothing else answers to it, so a profile still naming `adaptor = "openai"` keeps going through the stock shim, unchanged.

Drop `main = true` if another provider is your default and select this one per run with `--provider local`.

### `options`

A table passed to ollama as the request's `options`, so every model option ollama's API documents is reachable: `num_ctx`, `temperature`, `num_predict`, `top_k`, and the rest. The one exception is `think`, which ollama reads only at the top level of the request: the plugin takes it out of `options` and sends it there (see [What a turn does](#what-a-turn-does)). Either spelling works — `options = { num_ctx = 32768 }` inline, or a `[providers.local.options]` table below the entry.

**Nothing validates what is in it past its type.** un checks that `options` is a table and passes it on; a typo like `num_ctxx` is accepted by un and ignored by ollama, silently. That is deliberate — validating it would mean un learning one endpoint's vocabulary — and it is the one place to look when a setting seems to have had no effect.

**A profile naming no `num_ctx` gets ollama's default window**, which silently truncates the oldest turns of a long agent session with no error. `options.num_ctx` is the lever, and the model's own ceiling is what `ollama show <model>` reports as `context length`. Un cannot read ollama's default, so a profile that states no `num_ctx` is warned about once at launch rather than sized — see below.

## Reading the window back

The plugin registers `probe:ollama` beside its providers. un's [model meter](../../../docs/wiki/un/context.md) calls it once per session and uses the answer to report context fullness, so a model you have pulled but never written into `.un/models.toml` still gets a percentage.

Two numbers describe an ollama session's window and the probe reconciles them, because the session runs in the smaller of the two.

| | what it is | where it comes from |
|---|---|---|
| `num_ctx` | what this profile asks ollama to allocate | `options.num_ctx` on the profile |
| the ceiling | what the model was trained to hold | `POST <url>/api/show`, the `<architecture>.context_length` key the manifest's own `general.architecture` names |

The probe answers `num_ctx`, clamped to the ceiling where it asks for more, and warns on the clamp. Five second timeout: it reads a manifest rather than loading a model, and it runs on a session's first turn.

**A profile stating no `num_ctx` is answered `None`, not the ceiling.** Ollama picks its own default and nothing here can read it, so un does not know that session's window — and the meter omits a percentage it cannot state rather than printing one against a window the session does not have. You get one line on stderr at launch naming `options.num_ctx` as the fix.

That warning is specific for a reason. The stock meter reports the same absence as "nothing states a context window — add a `[models."<model>"]` block", and taking that advice fixes the *percentage* while leaving the truncation exactly where it was:

```toml
[models."qwen2.5-coder:7b"]
context = 32768
```

An entry like that wins over the probe, so use it to correct a ceiling the manifest gets wrong — not to silence the missing-`num_ctx` warning. Delete the line to go back to whatever the endpoint reports.

A manifest stating no usable window is not a failure: a profile naming `num_ctx` is sized by it alone. An endpoint that cannot be reached, or a model it does not hold, is one line at launch naming the reason.

## What a turn does

`POST <url>/api/chat` with `"stream": false`, one JSON object back. un's canonical Anthropic-shaped messages are translated out — text, thinking and tool calls on the way, tool results returned as `role: "tool"` messages keyed by the tool's name — and the reply comes back as content blocks. Token counts arrive as `prompt_eval_count` and `eval_count` and are reported as un's usage kinds `input` / `output`. No cache counters: ollama reports none, and inventing a zero would tell un a cache was consulted and missed.

**It does not stream.** un's interactive surface already discards text deltas — a half-arrived code fence is not valid markdown — so streaming buys nothing there. What it gives up is live text on the headless path and a tool announcement painted mid-turn rather than after the fact.

`--effort` maps onto ollama's `think` level: `low` and `medium` as themselves, `high`, `xhigh` and `max` all onto `high`, which is the most this API expresses. With no effort, `think` is left out and the model's default applies.

`options.think` on the profile overrides the effort and is sent as ollama takes it: `false` turns thinking off, `true` turns it on, and a string such as `"low"` names a level. This is how a profile turns thinking off, including for a subagent that would otherwise inherit its parent's effort:

```toml
options = { num_ctx = 32768, think = false }
```

## When it breaks

**Nothing answering at that URL** reaches you as one line naming the URL. Ollama is not running, or the port is wrong.

**A model that is not pulled** is a 404, reported with the `ollama pull <model>` that fixes it.

**A model that does not support thinking** — `granite3.3:8b` is one — is not an error. The turn is reissued once without `think`, you are warned once for that profile, naming `--effort` or `options.think` as whichever set it, and every later turn omits it.

Any other refusal is raised carrying the status and whatever the endpoint said. There are no retries: the SDK-backed providers retry because a metered remote endpoint rate-limits and drops, and a local endpoint that fails, fails for a reason worth seeing.

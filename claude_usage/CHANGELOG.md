# Changelog

## Unreleased

### Features
- Names the un call it is answering in `cause` on every request it sends un while answering it, so un serves each in that call's context and its markdown hook re-entry guard reaches them (plan 514, issue 1145).

### Fixes
- A plain dict whose keys include `$path`, `$session`, `$type` or `$callback` crosses the plugin's channel to and from un exactly as written when it runs out of process, instead of arriving as a path, session, record or callback (issue 1128, plan 511).

### Other changes
- The README names the plugin's integration entry as its `[<name>]` table in `.un/plugins.toml`, and says that installed in un's own environment as well, it runs in process (plan 550, issue 1229).

## 1.0.0 - 2026-12-02

### Features
- Runs out of process from its own environment once `un plugins integrate` writes its `[plugins.claude_usage]` entry, serving its hooks and REPL cell as it does in process (plan 488, issue 983).

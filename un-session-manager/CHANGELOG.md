# Changelog

## Unreleased

### Features
- Names the un call it is answering in `cause` on every request it sends un while answering it, so un serves each in that call's context and its markdown hook re-entry guard reaches them (plan 514, issue 1145).
- Runs out of process from its own environment once added with `un plugins add BUNDLE [--environment DIR]` and enabled; `--history rolling`, `options.history` and the `rolling` knobs work as in process (plan 506, issue 983).

### Other changes
- Moved from the private plugins tree into the public Iron-Halo-Plugins repository, `EXTENSIONS/plugins/public/un-session-manager` in a un checkout; reinstall from there.
- The README names the plugin's integration entry as its `[<name>]` table in `.un/plugins.toml`, and says that installed in un's own environment as well, it runs in process (plan 550, issue 1229).

## 1.0.0 - 2026-12-02

### Other changes
- First versioned release; no changes are recorded before it.

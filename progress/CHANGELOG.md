# Changelog

## Unreleased

### Features
- Runs out of process from its own environment once added with `un plugins add BUNDLE [--environment DIR]` and enabled, drawing the same bar from the same sources, firing the same `ProgressStart` and `ProgressEnd` and taking the same cell options as in process (plan 512, issue 983).
- Names the un call it is answering in `cause` on every request it sends un while answering it, so a markdown hook slower than un's hook bound on `Progress`, `ProgressStart` or `ProgressEnd` no longer stops it out of process (plan 512).

### Other changes
- A `publish: progress` hook on `Progress`, `ProgressStart` or `ProgressEnd` has its report acted on, and un's hook re-entry guard, not the plugin, refuses its run from within itself and says so once per session; the plugin no longer blanks the `progress` cell itself when it is dropped, which the REPL now does (plan 512).
- The README names the plugin's integration entry as its `[<name>]` table in `.un/plugins.toml`, and says that installed in un's own environment as well, it runs in process (plan 550, issue 1229).

## 1.0.0 - 2026-12-02

### Other changes
- First versioned release; no changes are recorded before it.

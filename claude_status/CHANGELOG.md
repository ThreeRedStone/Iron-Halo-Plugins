# Changelog

## Unreleased

### Features
- Draws the Claude API component's state from status.claude.com in the REPL's `claude_status` cell, green, yellow, orange or red, grey while unknown, refreshed while the REPL is idle; each state is a skin role (`claude_status_ok`, `_degraded`, `_partial`, `_major`, `_unknown`) with a hex default a theme's `[roles]` overrides; every un process shares one status file in un_home's `.un/`, and only the one holding its lock reads the status page, about once a minute.

# Changelog

## Unreleased

### Features
- Names the un call it is answering in `cause` on every request it sends un while answering it, so un serves each in that call's context and its markdown hook re-entry guard reaches them (plan 514, issue 1145).

## 1.0.0 - 2026-12-02

### Features
- Offers `socket:send(session, endpoint, message)`, which sends one line `{"un": <stamp>, "message": <message>}` to an endpoint listed in `endpoints.toml` over one AF_UNIX connection and returns the listener's one-JSON-object reply, the stamp naming the calling session, agent, run, project, pid, uid and whether it is confined (plan 416).
- A send is refused before connecting for malformed arguments, an unknown endpoint, an agent or project the endpoint does not list, a socket the confined session's jail binds, an envelope over 1 MiB, or a listener owned by another uid, so a subagent's drop-in in a confined mode 2 jail reaches only listeners the operator listed (plan 416).

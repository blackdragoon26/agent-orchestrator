# agent-orchestrator

## Goals
- A personal multi-model coding fleet: a Claude Boss plans and judges, worker CLIs (Vibe, Antigravity) build, every patch gets a review from a different model, and a human applies and commits.
- Spend plan quota that would otherwise expire on real backlog only, never filler work.
- One shared queue across a few personal machines, some always-on and some on demand, visible on a private dashboard.

## Conventions
- Python standard library only unless a task says otherwise. Small patches; each task touches its own files.
- Every change ships with a behavioral test. "It compiles" is never acceptance.
- Clear names, short functions, comments only where the intent is not obvious. Plain English in docs, no em dashes.

## Never
- Never push, publish, deploy or call GitHub. Never use sudo.
- Never touch paths or processes listed in config/exclusions.json.
- Never put secrets (tokens, keys, .env contents) in code, logs, tests or patches.
- Never edit a test you were given as the acceptance check.

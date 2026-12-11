# Frankenstein

**A modular, local-first, multi-model and multi-harness AI orchestration platform.**

Frankenstein coordinates AI models, coding agents, tools, project knowledge and development workflows into one configurable system.

## Core idea

Frankenstein owns orchestration. Existing AI harnesses retain their execution loops.

The system assigns models and harnesses to roles, delegates tasks, manages execution, validates results and escalates difficult work when necessary.

## Core principles

- Local-first execution; cloud models when justified.
- Model-independent and harness-independent architecture.
- Role-based model and harness assignment.
- Isolated, independently configurable projects.
- Versioned project instructions, workflows and skills.
- Progressive context loading and token efficiency.
- Evidence-based execution and validation.
- Explicit permissions and execution safety.
- Reuse existing tools instead of unnecessarily rebuilding them.

## Initial ecosystem

Coding harnesses:
- Codex
- Claude Code
- Pi
- Antigravity
- Hermes (under evaluation)

Integrations:
- Hindsight
- OpenWiki
- BMAD-METHOD
- Instructify
- OpenSpec
- Existing shared agent skills

OpenCode is not part of the planned integration set.

## Development status

Initial repository foundation. Architecture and integrations are not yet implemented.

See [ARCHITECTURE.md](ARCHITECTURE.md) and [ROADMAP.md](ROADMAP.md).

## Development setup

Requires Python 3.12 or newer.

```powershell
py -3.13 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -e ".[dev]"
python -m pytest -q
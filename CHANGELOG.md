# Changelog

## 3.0.0 - In Progress

- Streamline architecture for overseas Linux VPS deployments with direct official upstream installations (`openai-codex==0.173.0` from PyPI and Claude Code `stable 2.1.332` from Anthropic official channel).
- Remove legacy proxy tooling, offline dependency archives, standalone search bridge, and local HTTP request-rewriting shim; restore native WebSocket transport for Codex and full project/user settings loading for Claude Code.
- Establish unified engineering quality gates (`pyproject.toml` with `ruff`, strict `mypy` on core modules, `pytest` + coverage) and clean dependency manifests.
- Establish a single authoritative configuration template source and unified `AgentEngine` protocol contract.

> Earlier v1.x and v2.x release histories remain preserved in Git history (see tags `baseline-v2.3.4`, `v2.4.0`, and `v2.4.1`).

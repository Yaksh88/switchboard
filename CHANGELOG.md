# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the project uses
[Semantic Versioning](https://semver.org/).

## [Unreleased]

### Added

- Tool calling through the Anthropic adapter: OpenAI `tools` and `tool_choice` are converted to
  Anthropic's format, assistant `tool_calls` and `tool` messages become `tool_use` and `tool_result`
  blocks (merged into valid alternating turns), and `tool_use` responses, streamed ones included,
  come back as OpenAI `tool_calls`. The OpenAI adapter passes tool fields through.
- The mock provider calls the first tool it is offered, so tool calling can be tried without keys.

### Changed

- Cache keys now include `tools` and `tool_choice`, so requests with different tools never share a
  cached answer. Existing cache entries are not reused after upgrading.
- Streamed tool calls are assembled and cached like any other answer, and a cached tool call can be
  replayed as a stream.

### Fixed

- A malformed `tool_calls[].function.arguments` in the conversation history is a 400 error rather
  than a failed upstream request.

## [0.1.0] - 2026-11-19

First release.

### Added

- OpenAI-compatible `/v1/chat/completions` (streaming and non-streaming) and `/v1/models`, with
  provider adapters for OpenAI (and any OpenAI-compatible server), Anthropic and a mock provider.
- Routing with ordered fallback targets, retries with exponential backoff, and per-target circuit
  breakers. Fallback happens only before the first streamed chunk.
- Redis exact cache and an optional embedding-based semantic cache, with streaming replay.
- Virtual API keys stored as SHA-256 hashes, with model allowlists, per-minute request and token
  limits (atomic Redis token buckets), and monthly spend budgets.
- Cost tracking from per-target token prices, a Postgres request log written by a batching
  background task, Prometheus metrics, and JSON access logs.
- Admin API and CLI (`serve`, `db upgrade`, `keys`, `eval`).
- Eval harness: YAML suites, eight assertion types including LLM-as-judge, baseline comparison,
  critical cases, Markdown summaries, and stored run history.
- React dashboard: traffic, request explorer, eval trends and a provider patch panel, in light
  and dark themes.
- Docker image, Compose stack with an optional Prometheus and Grafana profile, GitHub Actions
  workflows, and a gateway overhead benchmark.

### Known limitations

- The Anthropic adapter translates text chat only (no tool calls or images). Tool calls are added in the next release.
- Circuit breaker state is per process.

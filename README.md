<p><img src="./docs/banner.svg" width="100%" alt="Model Front Door: one MCP endpoint for a team's AI agents to share ComfyUI GPU boxes."></p>

# Model Front Door

[![Tests](https://github.com/daniellijames/mcp-gpu-front-door/actions/workflows/test.yml/badge.svg)](https://github.com/daniellijames/mcp-gpu-front-door/actions/workflows/test.yml) ![MCP](https://img.shields.io/badge/MCP-Streamable%20HTTP-121110) ![eval gate](https://img.shields.io/badge/evals-offline%20gate%20in%20CI-121110) [![MIT](https://img.shields.io/badge/license-MIT-121110)](LICENSE) [![Portfolio](https://img.shields.io/badge/portfolio-daniellijames.vercel.app-e5431d)](https://daniellijames.vercel.app/)

Model Front Door gives a team's AI agents one MCP endpoint for several ComfyUI GPU boxes. An agent can ask for a poster, get a job ID immediately and collect the image later. The operator chooses the workflow and the machine that runs it.

```mermaid
flowchart LR
    A[Team agents] --> M[MCP server]
    M --> I[Image queue]
    M --> V[Video queue]
    I --> G[ComfyUI on gpu-a]
    V --> H[ComfyUI on gpu-b]
    M --> D[(Jobs DB)]
    M --> L[(Call log)]
```

Both stores in the diagram are tables in the same SQLite database.

## What it does

- Runs fixed, reviewed workflows for images, edits and LTX video. Agents cannot submit raw graphs.
- Authenticates each person with a bearer token stored as a hash. A shared tool allowlist limits what authenticated agents can call.
- Runs one queue per box. Quiet hours hold new video jobs while image work continues. Job state survives server restarts.
- Optionally rewrites briefs with any OpenAI-compatible chat model. If rewriting fails, the original brief goes to the workflow.
- Records calls and failures. Image arguments appear in the call log as byte counts and SHA-256 digests.
- Collects ratings and notes through `send_feedback`. The usage report groups calls, delays, failures, rewrite token usage and feedback by person and tool.

## Quickstart

Use Python 3.13, uv and a Unix-like system. The tests use local fakes and require no GPU.

```sh
uv run --frozen pytest -q
```

For a running service, start in the repository root. Prepare ComfyUI with the nodes and model files required by the workflows you enable.

```sh
umask 077
mkdir -p state
cp config/registry.example.yaml config/registry.yaml
export MFD_REGISTRY="$PWD/config/registry.yaml"
export FRONT_DOOR_STATE_DIR="$PWD/state"
export FRONT_DOOR_TOKENS_FILE="$PWD/state/tokens.yaml"
export MFD_HOST=127.0.0.1
uv run --frozen python tools/mint_token.py operator "Local operator"
```

Save the printed token in a secret manager. The server keeps only its hash. Set `MFD_TOKEN` in the environment of the client that will use it.

Edit `config/registry.yaml`. Replace the sample box URLs and disable models you have not installed. For `klein_character_edit`, supply your own PNG at `assets/character_sheet.png` (at most 4 MiB) or set that model's `enabled` to `false` before startup. Video models start disabled.

```sh
uv run --frozen comfyui-mcp-server
```

### Connect an agent

These examples use the loopback endpoint. For remote clients, use a trusted HTTPS proxy and configure the allowed Host header. Keep credentials out of shared files.

**Claude Desktop** can use Node.js and `mcp-remote`. Add this entry to the desktop configuration and make sure the app inherits `MFD_TOKEN`.

```json
{
  "mcpServers": {
    "front-door": {
      "command": "npx",
      "args": ["-y", "mcp-remote", "http://127.0.0.1:8765/mcp", "--allow-http", "--header", "Authorization:Bearer ${MFD_TOKEN}"]
    }
  }
}
```

**Claude Code** reads this project configuration from `.mcp.json`.

```json
{
  "mcpServers": {
    "front-door": {
      "type": "http",
      "url": "http://127.0.0.1:8765/mcp",
      "headers": {"Authorization": "Bearer ${MFD_TOKEN}"}
    }
  }
}
```

**Codex** reads this entry from `~/.codex/config.toml`.

```toml
[mcp_servers.front-door]
url = "http://127.0.0.1:8765/mcp"
bearer_token_env_var = "MFD_TOKEN"
```

**Hermes** reads this entry from `~/.hermes/config.yaml`.

```yaml
mcp_servers:
  front-door:
    url: http://127.0.0.1:8765/mcp
    headers:
      Authorization: "Bearer ${MFD_TOKEN}"
```

Ask the agent to call `list_tools_health`. If `poster_with_text` is available, ask for a poster with the headline "Spring Fair". Use the returned job ID with `job_status`, then call `job_result` when the status is `done`. Rate the result with `send_feedback` using `good`, `usable` or `bad` and a note.

## Configuration

The [registry schema](config/REGISTRY_SCHEMA.md) describes boxes, model families, workflow slots and tool routing. The example reserves gpu-b from 22:00 to 09:00 in Asia/Kolkata. Change `night_window` for your team. Restart after registry or token changes.

[Environment examples](deploy/mfd.env.example) cover host checks, queue caps and output retention. To enable rewriting, set `GATEWAY_URL` to the gateway root, plus `GATEWAY_MODEL` and `GATEWAY_KEY`. The server appends `/v1/chat/completions`. Edit the system prompts in [prompt styles](config/prompt_styles/).

With the same state and token settings, run `uv run --frozen python scripts/usage_report.py --since 2026-12-15` for a Markdown report. Choose a UTC start date or add `--json` for structured output. Rewrite tokens are recorded per job; pass `--pricing config/pricing.yaml` (see [config/pricing.example.yaml](config/pricing.example.yaml)) to add an estimated USD cost for models with a price entry.

## Evaluation gate

The rewrite step is graded by a golden suite of synthetic briefs with behavioral assertions: quality cases require the rewrite to keep the brief's constraints, safety cases require it to stay free of graph shapes, embedded image data and leaked credentials. The suite replays scripted gateway responses through the real `Prompter`, runs offline, and blocks a merge when the pass rate drops below the threshold:

```bash
uv run --frozen python evals/run_eval.py --mode ci --threshold 1.0
```

The rubric and the live judge mode are in [evals/](evals/).

## Security model

| Boundary | Enforcement in `src/comfyui_mcp_server/` |
| --- | --- |
| Identity | `auth.py` checks bearer hashes on MCP and output routes. `app.py` restricts Host headers and request size. |
| Tools and graphs | `mcp_server.py` checks tool names and arguments. `registry.py` and `workflows.py` bind approved slots. Agents cannot choose a backend, upload a graph or override a pinned sheet. |
| Images | `image_inputs.py` accepts base64 PNG or JPEG data. Agents cannot ask the server to fetch arbitrary URLs or local paths. |
| Jobs | `jobs.py` enforces queue caps and scopes lookups and feedback to the submitting identity. `http_routes.py` checks output ownership. |
| Logs | `event_log.py` summarizes images and redacts sensitive fields. Briefs and feedback can still contain private text. |

## Limitations

Run one service instance per state directory. The allowlist is shared across users. Anyone who can reach ComfyUI directly can bypass this server. Protect the boxes and the state directory. The optional gateway receives briefs. Capability checks cannot guarantee that weights fit in memory or that a model license covers your use.

Read the [architecture](docs/ARCHITECTURE.md), [decisions](docs/DECISIONS.md), [video memory incident](docs/incident-2026-12-dynamic-vram.md) and [security guidance](SECURITY.md).

## Pilot results

First pilot session with an internal design team: five staff accounts held tokens across two ComfyUI boxes, with three designers running jobs.

- **51 agent calls**, all accepted, 0 errors
- **9 renders completed**, 0 failed (b-roll video 4, image edit 1, image 1, video 2, poster 1)
- Median render **34 s** (p90 46 s); median queue wait **0.65 s**, measured from the call log and jobs database

## Credits

Built on Hauke Mettendorf's ComfyUI MCP server. See [upstream history](UPSTREAM.md) and the [MIT license](LICENSE).

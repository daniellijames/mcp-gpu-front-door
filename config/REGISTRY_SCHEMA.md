# Registry schema

Documents every field of `config/registry.example.yaml`. The registry is the only place
models are described: code reads it; adding a model is a config change plus a workflow
file, never a code change.

Conventions:
- `null` means "not known / not applicable yet". Some entries include a
  comment describing what to verify.
- Types: string, int, float, bool, image, list, map, or `X | null`.

## Top level

| Field | Type | Required | Meaning | Example |
|---|---|---|---|---|
| `version` | int | yes | Schema version of this file. Currently `1`. | `version: 1` |
| `boxes` | map | yes | id -> box entry. Each ComfyUI server the front door may submit to. | `boxes: {gpu-a: ...}` |
| `night_window` | map | yes | hours the scheduled workload owns a box. Designer video jobs on those boxes are accepted but held queued until the window ends; image jobs on other boxes keep running. | see below |
| `families` | map | yes | family id -> family entry. Models in one family share weights in memory; the queue groups jobs by family so switches are rare. | `families: {klein: ...}` |
| `models` | map | yes | model id -> model entry. One entry per model the front door can route to. | see below |
| `tools` | map | yes | job-named tool -> routing entry. Designers never pick a box or model file. | see below |

## `boxes.<id>`

| Field | Type | Required | Meaning | Example |
|---|---|---|---|---|
| `url` | string | yes | ComfyUI base URL of the box. | `http://gpu-a.internal:8188` |
| `name` | string | yes | Human-readable box name / container. | `Image box` |
| `ram_gb` | int | yes | Box RAM budget in GB. A job fits when family RAM is ≤ box RAM + VRAM. At most one family is resident. | `48` |
| `vram_gb` | int | yes | GPU VRAM in GB. The fit check uses family RAM ≤ box RAM + VRAM with one resident family. | `12` |
| `free_on_workflow_change` | bool | no | Defaults to false. Enable when box RAM is below family RAM + 8 GB to call `/free` before switching workflow files even within a family. | `true` |
| `comfyui_version_observed` | string | yes | ComfyUI version last observed on the box (read-only check, not a promise). | `0.44.0` |
| `notes` | string | no | Operational notes: change policy, memory facts, risks. | free text |

## `night_window`

| Field | Type | Required | Meaning | Example |
|---|---|---|---|---|
| `start` | string | yes | Window start, local time in `timezone`. | `"22:00"` |
| `end` | string | yes | Window end (next day if it wraps past midnight). | `"09:00"` |
| `timezone` | string | yes | IANA timezone for the window. | `Asia/Kolkata` |
| `applies_to_boxes` | list[string] | yes | Box ids the window applies to. | `[gpu-b]` |
| `action` | string | yes | What to do with designer video jobs on those boxes during the window. | `hold_queued` |

## `families.<id>`

| Field | Type | Required | Meaning | Example |
|---|---|---|---|---|
| `ram_gb` | float | yes | Total RAM footprint of the family (weights + text encoder), in GB. A job fits when family RAM is ≤ box RAM + VRAM. At most one family is resident. | `10.5` |
| `vram_gb` | float \| null | yes | VRAM footprint, in GB. `null` + UNKNOWN comment until measured. | `null` |
| `members` | list[string] | yes | Model files / components that make up the family (names as loaded by ComfyUI). | `[flux3-image-klein-nvfp4.safetensors, ...]` |
| `note` | string | no | Why the family is separate, if non-obvious. | `separate from klein because the Qwen3-VL-8B encoder differs` |

## `models.<id>`

| Field | Type | Required | Meaning | Example |
|---|---|---|---|---|
| `box` | string | yes | Box id (key in `boxes`) this model runs on. | `gpu-a` |
| `family` | string | yes | Family id (key in `families`). | `klein` |
| `workflow` | string \| null | yes | Path, relative to the project root, of the API-format ComfyUI graph the tool fills. `null` + UNKNOWN until authored - a `null` workflow **hides** the model (probe cannot pass). | `workflows/klein/t2i.api.json` |
| `slots` | map \| null | yes | Slot name -> slot entry (below). `null` hides the model and prevents workflow generation. | see below |
| `requires` | map | yes | Capability probe data. At startup and on a timer, a model whose `requires` are not met on its box is hidden from the tool list, not left to fail. | see below |
| `requires.comfyui_min` | string \| null | yes | Minimum ComfyUI version on the box; **`null` = version check skipped**. `null` + UNKNOWN until documented. | `0.48.0` |
| `requires.node_classes` | list[string] \| null | yes | Node `class_type` names that must appear in the box's `/object_info`; **`null` or empty = model hidden** (probe cannot pass). | `[KSampler, ReferenceMultiLatent, ...]` |
| `prompt_style` | string | yes | Path to the Qwen system-prompt file used for this model's prompt-optimisation step. On-box prompt rewriters (Ideogram magic prompt, LTX enhancer) stay off; Qwen does the prompting. | `config/prompt_styles/klein.md` |
| `timeout_s` | int | yes | Per-model job timeout in seconds. The convention is `900` for image models and `3600` for video models. No `/history` completion after `timeout_s` → job `failed` with `error='timeout'`. | `900` |
| `licence` | map | yes | `commercial_ok`: `true`, `false` or `conditional`; `note`: string \| null explaining the condition. | `{commercial_ok: conditional, note: ...}` |
| `licence.commercial_ok` | bool \| string \| null | yes | See above. `null` + UNKNOWN until the licence is verified. | `true` / `false` / `conditional` |
| `licence.note` | string \| null | yes | Condition or source of the licence claim. | free text |
| `enabled` | bool | yes | Master switch. `false` entries stay hidden even if `requires` are met (e.g. Ideogram text-to-image). | `true` |
| `encoder_box` | null | no | reserved field for a separate text-encoder host. `null` in v1; unused. | `null` |
| `character_reference` | string \| null | yes | Path to the character sheet image wired into the workflow, or `null` for models with no character reference. Supplies the reference_image slot at submit time. The slot default is ignored and the slot is excluded from the generated tool input schema. The reference file is limited to 4 MB (4 × 1024² bytes). Downscale larger sheets before use. | `assets/character_sheet.png` |

### `models.<id>.slots.<name>`

| Field | Type | Required | Meaning | Example |
|---|---|---|---|---|
| `node` | string | yes | Node id (string key) in the API-format workflow graph that holds this input. | `"8"` |
| `input` | string | yes | Input field name on that node. | `seed` |
| `type` | string | yes | Value type: `string`, `int`, or `image`. | `int` |
| `default` | any \| null | yes | Value used when the caller omits the slot. A non-null default must match the slot type (a string for `string` or `image`, an integer for `int`). | `512` |
| `max` | any \| null | yes | Integer upper bound for an integer slot, or `null` + UNKNOWN until documented. | `null` |

## `tools.<name>`

| Field | Type | Required | Meaning | Example |
|---|---|---|---|---|
| `model` | string | one of | Single model id (key in `models`) this tool routes to. Mutually exclusive with `models`. | `klein_t2i` |
| `models` | list[string] | one of | Ordered model preference list; the first entry that is `enabled` and whose `requires` are met on its box wins. Mutually exclusive with `model`. | `[ideogram46_edit, klein_edit]` |
| `description` | string | yes | Designer-facing description of the job the tool does. | free text |
| `prompt_style` | string | no | Prompt style Markdown path overriding the routed model’s style for this tool. | `config/prompt_styles/poster.md` |

Tool input schemas are **code-owned**: each tool's input
validation lives in the tool layer; the registry carries no `inputs` field.
Adding a MODEL is config-only (an entry here + a workflow file); adding a TOOL
is a code change.

Also shipped as tools but not model-routed (no registry entry needed): `job_status`,
`job_result`, `list_tools_health`, `send_feedback`.
For `animate_image`, the models list indicates which modes can make the tool visible. Submission requires ltx25_flf2v with last_image and ltx25_i2v without it.

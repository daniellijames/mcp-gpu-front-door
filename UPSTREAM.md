# Upstream

This project was forked from [hauke-cloud/comfyui-mcp-server](https://github.com/hauke-cloud/comfyui-mcp-server/tree/5e7aa6d14232eb104d0cb39b3c6113a4036dc46a)
at commit `5e7aa6d14232eb104d0cb39b3c6113a4036dc46a`.

It keeps the MCP transport, graph binding, ComfyUI client, example workflows
and adapted tests. The original REST runner, signed uploads and backend pool
were replaced with a registry of reviewed workflows, authenticated tools,
SQLite job tracking and a worker per box. This fork also adds prompt rewriting,
quiet hours, feedback and usage reports. Both projects use the MIT license.

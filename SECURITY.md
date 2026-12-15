# Security

Report vulnerabilities privately to the repository owner through GitHub's
**Report a vulnerability** option if available. Otherwise request a private
contact channel in an issue without posting exploit details. Include the
revision, expected behavior and a minimal reproduction with synthetic data.
Remove tokens, prompts, images and internal addresses.

This service assumes trusted operators, reviewed workflows and private
ComfyUI endpoints. Agents and their inputs are untrusted. Protect bearer
tokens in transit with TLS outside loopback. Restrict access to state,
reports and the optional prompt gateway. Disable a compromised token in
the token file and restart the service. Direct access to a GPU box bypasses
the MCP checks.

"""ASGI application serving the MCP endpoint."""

import asyncio
from contextlib import asynccontextmanager

from mcp.server.subscriptions import InMemorySubscriptionBus
from mcp.server.transport_security import TransportSecuritySettings

from .auth import BearerTokenMiddleware, load_tokens
from .config import Settings, setting
from .mcp_server import GENERATION, create_mcp_server, publish_availability
from .http_routes import routes, run_retention
from .services import Services
from .prompting import Prompter
from .scheduler import Dispatcher


def create_app(settings: Settings | None = None):
    settings = settings or Settings.from_env()
    rows = load_tokens(settings.tokens_file)
    services = Services.create(settings)
    bus = InMemorySubscriptionBus()
    server = create_mcp_server(services, bus)
    allowed_hosts = setting("ALLOWED_HOSTS", "127.0.0.1:*,localhost:*,front-door.internal:8765")
    app = server.streamable_http_app(
        streamable_http_path="/mcp",
        stateless_http=False,
        # Inline images can exceed the client's SSE event size limit.
        json_response=True,
        # Two base64-encoded 8 MiB guides plus JSON overhead.
        max_request_body_size=22 * 1024 * 1024,
        custom_starlette_routes=routes(services.jobs),
        transport_security=TransportSecuritySettings(
            allowed_hosts=[host.strip() for host in allowed_hosts.split(",") if host.strip()],
        ),
    )
    app.state.services = services
    app.state.model_registry = services.registry
    app.state.capability_probe = services.probe
    dispatcher = Dispatcher(services, Prompter(settings))
    app.state.dispatcher = dispatcher
    upstream_lifespan = app.router.lifespan_context

    @asynccontextmanager
    async def lifespan(application):
        async with upstream_lifespan(application) as state:
            await services.probe.refresh()
            await dispatcher.recover()
            available = {name for name in GENERATION if services.route(name)}
            tasks = [
                asyncio.create_task(publish_availability(services, bus, available)),
                asyncio.create_task(services.probe.run()),
                asyncio.create_task(run_retention(services, settings.output_retention_days)),
            ]
            tasks.extend(asyncio.create_task(dispatcher.run_box(box)) for box in dispatcher.clients)
            try:
                yield state
            finally:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
                await dispatcher.close()

    app.router.lifespan_context = lifespan
    app.add_middleware(BearerTokenMiddleware, rows=rows, jobs=services.jobs)
    return app

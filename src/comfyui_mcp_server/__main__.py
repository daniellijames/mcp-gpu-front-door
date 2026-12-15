"""Run the front door on Streamable HTTP."""

import uvicorn

from .app import create_app
from .config import Settings
from .event_log import configure, event


def main():
    configure()
    settings = Settings.from_env()
    app = create_app(settings)
    event("server_start", port=settings.port)
    uvicorn.run(app, host=settings.host, port=settings.port, access_log=False, log_config=None, proxy_headers=False)


if __name__ == "__main__":
    main()

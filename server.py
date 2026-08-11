#!/usr/bin/env python3
"""Compatibility entrypoint for the Virtuoso Web gateway."""

from virtuoso.configuration import Settings
from virtuoso.core.task_service import generate_project_slug
from virtuoso.gateways.web import app, create_app, get_active_projects

__all__ = ["app", "create_app", "generate_project_slug", "get_active_projects"]


def main() -> None:
    import uvicorn

    settings = Settings.from_environment()
    uvicorn.run(app, host=settings.web_host, port=settings.web_port)


if __name__ == "__main__":
    main()

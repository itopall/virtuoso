#!/usr/bin/env python3
"""Compatibility entrypoint for the Virtuoso Web gateway."""

import logging

from virtuoso.configuration import Settings
from virtuoso.core.task_service import generate_project_slug
from virtuoso.gateways.web import app, create_app, get_active_projects

__all__ = ["app", "create_app", "generate_project_slug", "get_active_projects"]


def main() -> None:
    import uvicorn

    settings = Settings.from_environment()
    if settings.web_bind == "unix":
        from virtuoso.gateways.peer_gate import serve_unix

        serve_unix(
            app,
            settings.web_socket_path,
            allow_daemon_uid=settings.web_allow_daemon_uid_operator,
        )
        return
    if not settings.web_legacy_tcp_principal:
        raise SystemExit(
            "Refusing to start: the TCP Web API has no identity proof. Use "
            "VIRTUOSO_WEB_BIND=unix with VIRTUOSO_WEB_ALLOWED_UIDS, or opt in to the "
            "unauthenticated legacy mode with VIRTUOSO_WEB_LEGACY_TCP_PRINCIPAL=true."
        )
    logging.getLogger("virtuoso.web").warning(
        "Legacy TCP mode: every Web API request acts as %s without authentication",
        settings.web_principal,
    )
    uvicorn.run(app, host=settings.web_host, port=settings.web_port)


if __name__ == "__main__":
    main()

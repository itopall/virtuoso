"""Deliberate test fixture: build the Web app in the unauthenticated legacy TCP mode.

Production refuses TCP without identity proof (P0.1). The pre-existing API tests
exercise route behaviour through Starlette's TestClient, which has no Unix peer
credentials, so they opt in to legacy mode here, explicitly and in one place.
Authentication itself is tested in test_control_api_auth.py without this fixture.
"""

import dataclasses

from virtuoso.configuration import Settings
from virtuoso.gateways.web import create_app as _create_app


def legacy_create_app(*, settings=None, service=None):
    settings = settings or Settings.from_environment()
    legacy = dataclasses.replace(settings, web_legacy_tcp_principal=True)
    # Starlette's TestClient sends ``Host: testserver``; trust it explicitly so
    # route tests pass the browser guard (tested in test_web_browser_guard.py).
    return _create_app(settings=legacy, service=service, trusted_hosts=("testserver",))

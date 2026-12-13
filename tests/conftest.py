"""pytest configuration for the Royal Mail test suite."""

import sys

import pytest
from pytest_homeassistant_custom_component.plugins import hass  # noqa: F401

from custom_components.royal_mail import api as api_module, parcels


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations):
    """Make ``custom_components.royal_mail`` loadable from config-flow / setup tests."""


@pytest.fixture(autouse=True)
def reset_one_shot_warnings():
    """Clear the module-level one-shot state between tests.

    The warned-sets and the shared login throttle are module-level, so
    without this a test's one-shot-warning (or sign-in) assertion would
    depend on which test already triggered that code, shape or login first.
    """
    parcels._unmapped_statuses_logged.clear()
    parcels._assumptions_logged.clear()
    api_module._shapes_logged.clear()
    api_module.SHARED_LOGIN_THROTTLE.reset()


if sys.platform == "win32":
    # pytest-homeassistant-custom-component blocks socket *creation*
    # (``disable_socket(allow_unix_socket=True)``) in its per-test setup hook.
    # That is fine on Linux, where asyncio's self-pipe is an AF_UNIX
    # socketpair — but Windows event loops build theirs from AF_INET sockets,
    # so every async test dies with ``SocketBlockedError`` while the event
    # loop fixture is being created. Neutralise the creation block on Windows
    # and keep the network guard as the plugin's connect-time allowlist
    # (``socket_allow_hosts(["127.0.0.1"])``, applied right before the
    # ``disable_socket`` call we swallow here).
    import pytest_socket

    pytest_socket.disable_socket = lambda allow_unix_socket=False: None

    # HA's aiohttp helper hardcodes aiohttp's AsyncResolver, whose aiodns
    # backend refuses the Proactor loop the suite runs on under Windows.
    # Swap in the threaded resolver for the tests — no test resolves DNS.
    from aiohttp.resolver import ThreadedResolver
    import homeassistant.helpers.aiohttp_client as _ha_aiohttp_client

    _ha_aiohttp_client.AsyncResolver = ThreadedResolver

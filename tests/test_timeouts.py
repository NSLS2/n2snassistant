"""The router waits at least as long as the calls it makes can take."""

from types import SimpleNamespace

import pytest

from n2snassistant.router.connection_handlers import Disconnect, Renew
from n2snassistant.router.handlers import Logout
from n2snassistant.router.hub import BROKER_CALL_TIMEOUT, HOLDER_TIMEOUT, HubClient
from n2snassistant.router.slack import AUTH_TEST_TIMEOUT
from n2snassistant.server.holder import CONNECTION_TIMEOUT, ENTRA_TIMEOUT


def hub_client():
    """A client that knows j's server has no host name of its own."""
    client = HubClient("http://hub/hub/api", "http://hub", "oc")
    client.server_hosts["j"] = ""
    return client


class FakeHTTP:
    def __init__(self):
        self.requests = []

    async def fetch(self, req):
        self.requests.append(req)
        return SimpleNamespace(body=b"")


async def test_a_hub_call_waits_30_seconds_unless_told_otherwise():
    client = hub_client()
    client.server_http = FakeHTTP()
    await client.server_api("j", "t", "/assistant/status")
    await client.server_api(
        "j", "t", "/assistant/auth/finish", method="POST", timeout=HOLDER_TIMEOUT
    )
    assert [r.request_timeout for r in client.server_http.requests] == [30, HOLDER_TIMEOUT]


def test_the_router_outwaits_what_the_server_can_take():
    # The server's call to the router: the Hub-token check (30 s) and Slack's calls: the
    # code or refresh (20 s), auth.test tried twice at most, and the revoke of a token
    # it refuses (20 s).
    assert CONNECTION_TIMEOUT > 30 + 20 + 2 * AUTH_TEST_TIMEOUT + 20
    assert BROKER_CALL_TIMEOUT == CONNECTION_TIMEOUT
    # A sign-in: a code and four more APIs, one Entra request each.
    assert HOLDER_TIMEOUT > CONNECTION_TIMEOUT and HOLDER_TIMEOUT >= 5 * ENTRA_TIMEOUT


class Hub:
    def __init__(self):
        self.calls = []

    async def server_api(
        self, name, token, path, method="GET", body=None, timeout=30, limited=True
    ):
        self.calls.append((path, timeout))


def handler(**extra):
    return SimpleNamespace(
        current_user={"name": "jdoe"},
        user_name="jdoe",
        user_token="t",
        hub=Hub(),
        conf=SimpleNamespace(signin=True, hub_url="https://hub.example"),
        settings={"signin_cache": {}, "connections": {}, "signed_out": {}, "open_requests": {}},
        hub_auth=SimpleNamespace(clear_cookie=lambda h: None),
        pop_state_cookie=lambda name: None,
        _cookie=lambda name: (name, False),
        end_open_requests=lambda: None,
        set_secure_cookie=lambda *a, **k: None,
        redirect=lambda url: None,
        page=lambda *a, **k: None,
        **extra,
    )


@pytest.mark.parametrize(
    ("cls", "method", "args", "path"),
    [
        (Logout, "post", (), "/assistant/auth/logout"),
        (Renew, "post", ("github",), "/assistant/connections/github/refresh"),
        (Disconnect, "post", ("github",), "/assistant/connections/github/logout"),
    ],
)
async def test_calls_that_wait_for_the_holder_wait_for_it(cls, method, args, path):
    h = handler()
    await getattr(cls, method)(h, *args)
    assert h.hub.calls == [(path, HOLDER_TIMEOUT)]


async def test_a_logout_waits_for_every_connection_to_be_revoked_in_turn():
    h = handler()
    h.settings["connections"] = {"github": object(), "slack": object()}
    await Logout.post(h)
    [(path, timeout)] = h.hub.calls
    assert path == "/assistant/auth/logout" and timeout >= 2 * CONNECTION_TIMEOUT


async def test_a_user_has_at_most_three_calls_to_their_server_in_flight():
    # A stalled server must not hold the router's connections for everyone.
    import asyncio

    from n2snassistant.router.hub import SERVER_CALLS_PER_USER, HubError

    gate = asyncio.Event()

    class Stalled:
        async def fetch(self, req):
            await gate.wait()
            return SimpleNamespace(body=b"")

    client = hub_client()
    client.server_http = Stalled()
    calls = [
        asyncio.ensure_future(client.server_api("j", "t", "/x"))
        for _ in range(SERVER_CALLS_PER_USER)
    ]
    await asyncio.sleep(0)
    with pytest.raises(HubError) as e:
        await client.server_api("j", "t", "/x")
    assert e.value.status == 429
    gate.set()
    await asyncio.gather(*calls)
    assert client.server_calls == {}


async def test_a_sign_out_is_counted_apart_one_at_a_time():
    import asyncio

    from n2snassistant.router.hub import HubError

    gate = asyncio.Event()

    class Stalled:
        async def fetch(self, req):
            await gate.wait()
            return SimpleNamespace(body=b"")

    client = hub_client()
    client.server_http = Stalled()
    busy = [asyncio.ensure_future(client.server_api("j", "t", "/x")) for _ in range(3)]
    out = asyncio.ensure_future(client.server_api("j", "t", "/logout", limited=False))
    await asyncio.sleep(0)
    with pytest.raises(HubError):
        await client.server_api("j", "t", "/logout", limited=False)
    gate.set()
    await asyncio.gather(*busy, out)
    assert client.server_calls == {}


async def test_an_unreachable_server_is_a_hub_error():
    from n2snassistant.router.hub import HubError

    class Refused:
        async def fetch(self, req):
            raise ConnectionRefusedError("refused")

    client = hub_client()
    client.server_http = Refused()
    with pytest.raises(HubError) as e:
        await client.server_api("j", "t", "/assistant/auth/logout", limited=False)
    assert e.value.status == 502

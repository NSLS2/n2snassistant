"""The broker takes only the Hub token of a user who holds the broker scope."""

import json
import time
from types import SimpleNamespace

import pytest
from tornado import web
from tornado.httputil import HTTPHeaders

from n2snassistant.router.connection_handlers import (
    BROKER_LIMIT,
    FIELD_MAX,
    BrokerBase,
    Refresh,
    Revoke,
)
from n2snassistant.router.hub import (
    BROKER_SCOPE,
    BROKER_VALIDATIONS,
    HubClient,
    HubError,
    NotPermitted,
)


class FakeHTTP:
    def __init__(self, model):
        self.model = model

    async def fetch(self, req):
        return SimpleNamespace(body=json.dumps(self.model).encode())


def hub(model):
    client = HubClient("http://hub/hub/api", "http://hub", "oc")
    client.broker_http = FakeHTTP(model)
    return client


async def test_a_token_with_the_broker_scope_names_its_user():
    model = {"kind": "user", "name": "jdoe", "scopes": ["users:activity!user", BROKER_SCOPE]}
    assert await hub(model).token_user("t") == "jdoe"


@pytest.mark.parametrize("scopes", [[], ["users:activity!user", "access:servers!server"]])
async def test_a_user_token_without_the_scope_is_not_permitted(scopes):
    with pytest.raises(NotPermitted):
        await hub({"kind": "user", "name": "jroe", "scopes": scopes}).token_user("t")


async def test_a_token_that_is_not_a_users_is_an_ordinary_hub_error():
    with pytest.raises(HubError) as e:
        await hub({"kind": "service", "name": "assistant", "scopes": [BROKER_SCOPE]}).token_user(
            "t"
        )
    assert not isinstance(e.value, NotPermitted)


class FakeHub:
    def __init__(self, error):
        self.error = error

    async def token_user(self, token):
        if self.error:
            raise self.error
        return "jdoe"


def prepare(error):
    handler = SimpleNamespace(
        path_args=["github"],
        settings={
            "connections": {"github": SimpleNamespace(brokered=True)},
            "hub": FakeHub(error),
            "broker_calls": {},
            "broker_revokes": {},
            "broker_validating": 0,
        },
        request=SimpleNamespace(headers=HTTPHeaders({"Authorization": "token t"}), body=b"{}"),
    )
    return BrokerBase.prepare(handler)


async def test_the_broker_says_403_to_a_user_who_may_not_use_it_and_401_to_a_bad_token():
    with pytest.raises(web.HTTPError) as e:
        await prepare(NotPermitted(403, "no scope"))
    assert e.value.status_code == 403
    with pytest.raises(web.HTTPError) as e:
        await prepare(HubError(403, "bad token"))
    assert e.value.status_code == 401
    await prepare(None)


def broker(cls, calls=0, revokes=0, body=b"{}"):
    handler = object.__new__(cls)
    handler.path_args = ["slack"]
    handler.application = SimpleNamespace(
        settings={
            "connections": {"slack": SimpleNamespace(brokered=True)},
            "hub": FakeHub(None),
            "broker_calls": {"jdoe": [time.monotonic()] * calls},
            "broker_revokes": {"jdoe": [time.monotonic()] * revokes},
            "broker_validating": 0,
        }
    )
    handler.request = SimpleNamespace(headers=HTTPHeaders({"Authorization": "token t"}), body=body)
    return handler


@pytest.mark.parametrize(("cls", "limited"), [(Refresh, True), (Revoke, False)])
async def test_a_revoke_is_never_refused_because_of_other_calls(cls, limited):
    # A revoke refused after a refresh would leave the old token valid.
    handler = broker(cls, calls=BROKER_LIMIT)
    if limited:
        with pytest.raises(web.HTTPError) as e:
            await cls.prepare(handler)
        assert e.value.status_code == 429
    else:
        await cls.prepare(handler)


async def test_revokes_have_a_limit_of_their_own():
    handler = broker(Revoke, revokes=BROKER_LIMIT - 1)
    await Revoke.prepare(handler)
    with pytest.raises(web.HTTPError) as e:
        await Revoke.prepare(handler)
    assert e.value.status_code == 429
    await Refresh.prepare(broker(Refresh, revokes=BROKER_LIMIT))


@pytest.mark.parametrize(
    "value", ["\U0001f600" * (FIELD_MAX // 4 + 1), "\ud800"], ids=["utf8-bytes", "surrogate"]
)
async def test_a_field_is_measured_in_utf8_bytes(value):
    handler = broker(Revoke, body=json.dumps({"access_token": value}).encode())
    await Revoke.prepare(handler)
    with pytest.raises(web.HTTPError) as e:
        handler.field("access_token")
    assert e.value.status_code == 400


async def test_a_token_longer_than_any_real_one_is_refused():
    handler = broker(Revoke, body=json.dumps({"access_token": "x" * (FIELD_MAX + 1)}).encode())
    await Revoke.prepare(handler)
    with pytest.raises(web.HTTPError) as e:
        handler.field("access_token")
    assert e.value.status_code == 400


async def test_the_token_is_checked_on_a_client_of_its_own():
    # A flood of tokens that are not valid must not take the Hub client's slots.
    class Other:
        async def fetch(self, req):
            raise AssertionError("the shared client was used")

    client = hub({"kind": "user", "name": "jdoe", "scopes": [BROKER_SCOPE]})
    client.http = Other()
    assert await client.token_user("t") == "jdoe"


@pytest.mark.parametrize("error", [None, NotPermitted(403, "no scope"), HubError(401, "bad")])
async def test_a_check_in_flight_is_counted_until_it_ends(error):
    handler = broker(Refresh)
    seen = []

    async def token_user(token):
        seen.append(handler.application.settings["broker_validating"])
        if error:
            raise error
        return "jdoe"

    handler.application.settings["hub"].token_user = token_user
    try:
        await Refresh.prepare(handler)
    except web.HTTPError:
        pass
    assert seen == [1] and handler.application.settings["broker_validating"] == 0


async def test_too_many_checks_in_flight_are_refused_before_the_hub_is_asked():
    handler = broker(Refresh)
    handler.application.settings["broker_validating"] = BROKER_VALIDATIONS
    handler.application.settings["hub"].token_user = lambda token: pytest.fail("the Hub was asked")
    with pytest.raises(web.HTTPError) as e:
        await Refresh.prepare(handler)
    assert e.value.status_code == 429


async def test_a_token_longer_than_any_real_one_is_not_sent_to_the_hub():
    handler = broker(Refresh)
    handler.request.headers = HTTPHeaders({"Authorization": "token " + "x" * (FIELD_MAX + 1)})
    handler.application.settings["hub"].token_user = lambda token: pytest.fail("the Hub was asked")
    with pytest.raises(web.HTTPError) as e:
        await Refresh.prepare(handler)
    assert e.value.status_code == 401

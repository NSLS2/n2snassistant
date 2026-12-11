"""The broker takes only the Hub token of a user who holds the broker scope."""

import json
import time
from types import SimpleNamespace

import pytest
from tornado import web
from tornado.httputil import HTTPHeaders

from n2snassistant.router.connection_handlers import BROKER_LIMIT, BrokerBase, Refresh, Revoke
from n2snassistant.router.hub import BROKER_SCOPE, HubClient, HubError, NotPermitted


class FakeHTTP:
    def __init__(self, model):
        self.model = model

    async def fetch(self, req):
        return SimpleNamespace(body=json.dumps(self.model).encode())


def hub(model):
    client = HubClient("http://hub/hub/api", "http://hub", "oc")
    client.http = FakeHTTP(model)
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


@pytest.mark.parametrize(("cls", "limited"), [(Refresh, True), (Revoke, False)])
async def test_a_revoke_is_never_refused_for_the_rate_limit(cls, limited):
    # A revoke refused after a refresh would leave the old token valid.
    handler = object.__new__(cls)
    handler.path_args = ["slack"]
    handler.application = SimpleNamespace(
        settings={
            "connections": {"slack": SimpleNamespace(brokered=True)},
            "hub": FakeHub(None),
            "broker_calls": {"jdoe": [time.monotonic()] * BROKER_LIMIT},
        }
    )
    handler.request = SimpleNamespace(headers=HTTPHeaders({"Authorization": "token t"}), body=b"{}")
    if limited:
        with pytest.raises(web.HTTPError) as e:
            await cls.prepare(handler)
        assert e.value.status_code == 429
    else:
        await cls.prepare(handler)

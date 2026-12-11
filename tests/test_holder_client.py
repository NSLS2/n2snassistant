"""The Jupyter server's side of the token holder, against a real holder process."""

import logging

import pytest

from n2snassistant.server.holder_client import HolderError, TokenHolderClient


def settings(creds_dir):
    return {
        "client_id": "client-1",
        "authority": "https://login.example/tenant",
        "scopes": {"aifapim": "api://gw/access_as_user"},
        "signin_api": "aifapim",
        "redirect_uri": "https://assistant.example/_assistant/callback",
        "creds_dir": str(creds_dir),
    }


async def test_a_refused_configuration_is_retried_with_a_new_holder(tmp_path):
    blocker = tmp_path / "file"
    blocker.write_text("not a directory")
    client = TokenHolderClient(settings(blocker / "creds"), logging.getLogger("test"))
    try:
        with pytest.raises(HolderError):
            await client.call("status")
        assert not client.alive
        client._settings["creds_dir"] = str(tmp_path / "creds")
        reply = await client.call("status")
        assert reply["signed_in"] is False
    finally:
        client.stop()

from tornado.httputil import HTTPHeaders

from n2snassistant.server.opencode import backend_origin

TOKEN = "/user/jo/oc/opencode/api/experimental/persistent-pty/pty_1/connect-token"


def headers():
    return HTTPHeaders({"Origin": "https://assistant.example", "Host": "hub.example"})


def test_the_terminal_ticket_request_names_the_sandbox_as_origin_and_host():
    h = headers()
    backend_origin(h, TOKEN, "127.1.2.1", 8123)
    assert h["Origin"] == "http://127.1.2.1:8123" and h["Host"] == "127.1.2.1:8123"


def test_the_terminal_websocket_gets_the_same_origin_and_host():
    h = headers()
    backend_origin(
        h, "/user/jo/oc/opencode/api/experimental/persistent-pty/pty_1/connect", "127.1.2.1", 8123
    )
    assert h["Origin"] == "http://127.1.2.1:8123" and h["Host"] == "127.1.2.1:8123"


def test_other_requests_keep_their_origin_and_host():
    h = headers()
    backend_origin(h, "/user/jo/oc/opencode/api/session", "127.1.2.1", 8123)
    assert h["Origin"] == "https://assistant.example" and h["Host"] == "hub.example"


def test_a_ticket_request_without_origin_is_left_alone():
    h = HTTPHeaders({"Host": "hub.example"})
    backend_origin(h, TOKEN, "127.1.2.1", 8123)
    assert "Origin" not in h and h["Host"] == "hub.example"

"""Tests for the Royal Mail website API client.

The client is exercised against a fake curl_cffi session: the flow (form
login, token, history, summary) is what matters here, not the HTTP stack.
"""

import base64
import json
import time

from curl_cffi import CurlError
import pytest

from custom_components.royal_mail import api as api_module
from custom_components.royal_mail.api import (
    LOGIN_SPACING,
    ApiConfig,
    LoginThrottle,
    RoyalMailApiClient,
    RoyalMailApiError,
    RoyalMailAuthError,
    _error_message,
    _jwt_claims,
    state_from_session_cookie,
)

EMAIL = "user@example.test"
PASSWORD = "hunter2"
CLIENT_ID = "test-client-id"
API = "https://api.example.test/mailpieces/v3/"
WEB = "https://www.royalmail.com"

CONFIG_PAYLOAD = {
    "appConfig": {
        "epsApiConfig": {
            "baseUrl": "https://api.example.test",
            "mailpieces": "/mailpieces/v3/",
            "user": "user",
            "history": "history",
            "summary": "summary",
            "events": "events",
            "jwtToken": "/user-data/jwt-token",
            "networkTimeOut(in_seconds)": 20,
            "ibmClientId": CLIENT_ID,
        }
    },
    "appText": {"localisation": {"apiLanguage": "en_GB"}},
}

LOGIN_PAGE = (
    '<form id="user-login-form">'
    '<input type="hidden" name="form_build_id" value="form-abc" />'
    '<input type="hidden" name="form_id" value="user_login_form" />'
    "</form>"
)


def _jwt(*, exp: float | None = None, sub: str = "user-1") -> str:
    def enc(part: dict) -> str:
        return base64.urlsafe_b64encode(json.dumps(part).encode()).rstrip(b"=").decode()

    return f"{enc({'alg': 'HS256'})}.{enc({'sub': sub, 'exp': exp or time.time() + 3600})}.sig"


class FakeCookie:
    def __init__(self, name, value, domain="", path="/", secure=False, expires=None):
        self.name = name
        self.value = value
        self.domain = domain
        self.path = path
        self.secure = secure
        self.expires = expires


class FakeCookies:
    def __init__(self):
        self.jar: list[FakeCookie] = []

    def set(self, name, value, domain="", path="/", secure=False, expires=None):
        self.jar = [cookie for cookie in self.jar if cookie.name != name]
        self.jar.append(FakeCookie(name, value, domain, path, secure, expires))

    def clear(self):
        self.jar.clear()


class FakeResponse:
    def __init__(self, status_code=200, text="", url=f"{WEB}/", headers=None):
        self.status_code = status_code
        self.text = text
        self.url = url
        self.headers = headers or {}


class FakeSession:
    """Routes requests by method and URL fragment, in the order queued."""

    def __init__(self):
        self.cookies = FakeCookies()
        self.calls: list[tuple] = []
        self.routes: list[list] = []

    def route(self, method, fragment, response, cookie=None):
        self.routes.append([method, fragment, response, cookie])

    async def request(
        self, method, url, *, params=None, data=None, headers=None, timeout=None
    ):
        self.calls.append((method, url, params, data, headers))
        for route in self.routes:
            route_method, fragment, response, cookie = route
            if route_method == method and fragment in url:
                self.routes.remove(route)
                if cookie:
                    self.cookies.set(*cookie)
                if isinstance(response, BaseException):
                    raise response
                return response
        raise AssertionError(f"unexpected request {method} {url}")

    async def close(self):
        pass


def _queue_sign_in(session: FakeSession) -> None:
    session.route("GET", f"{WEB}/login", FakeResponse(200, LOGIN_PAGE))
    # The form posts to /login — the only route that processes it.
    session.route(
        "POST",
        f"{WEB}/login",
        FakeResponse(200, "welcome", url=f"{WEB}/?check_logged_in=1"),
        cookie=("SSESSabc", "session-value"),
    )
    session.route(
        "GET",
        "spalp/rml_track_and_trace/json",
        FakeResponse(200, json.dumps(CONFIG_PAYLOAD)),
    )
    session.route(
        "GET",
        f"{WEB}/user-data/jwt-token",
        FakeResponse(200, json.dumps({"jwt_token": _jwt()})),
    )


def _queue_parcels(session: FakeSession, history: dict, summary: dict) -> None:
    session.route(
        "GET",
        f"{API}user/user-1/history/{CLIENT_ID}",
        FakeResponse(200, json.dumps(history)),
    )
    session.route("GET", f"{API}summary", FakeResponse(200, json.dumps(summary)))


HISTORY = {
    "jwt": "history-token",
    "mpDetails": [
        {"mailPieceId": "AB123456789GB", "alias": "Kettle"},
        {"mailPieceId": "CD987654321GB"},
    ],
}
SUMMARY = {
    "mailPieces": [
        {
            "mailPieceId": "AB123456789GB",
            "status": "200",
            "carrierShortName": "RM",
            "summary": {"statusCategory": "In Transit", "lastEventCode": "EVGPD"},
        },
        {"mailPieceId": "CD987654321GB", "status": "404"},
    ]
}


# ---------------------------------------------------------------------------
# sign-in
# ---------------------------------------------------------------------------


async def test_login_returns_the_account():
    session = FakeSession()
    _queue_sign_in(session)
    client = RoyalMailApiClient(EMAIL, PASSWORD, session=session)

    assert await client.async_login() == {"userId": "user-1", "email": EMAIL}
    post = next(call for call in session.calls if call[0] == "POST")
    assert post[3] == {
        "name": EMAIL,
        "pass": PASSWORD,
        "form_build_id": "form-abc",
        "form_id": "user_login_form",
        "op": "Log in",
    }


async def test_rejected_credentials_raise_auth_error():
    session = FakeSession()
    session.route("GET", f"{WEB}/login", FakeResponse(200, LOGIN_PAGE))
    session.route(
        "POST",
        f"{WEB}/login",
        FakeResponse(200, "wrong password", url=f"{WEB}/login"),
    )
    client = RoyalMailApiClient(EMAIL, PASSWORD, session=session)

    with pytest.raises(RoyalMailAuthError):
        await client.async_login()


async def test_rate_limited_login_raises_api_error_with_a_backoff():
    """A login block is not bad credentials: it must not start a reauth."""
    session = FakeSession()
    session.route("GET", f"{WEB}/login", FakeResponse(200, LOGIN_PAGE))
    session.route(
        "POST",
        f"{WEB}/login",
        FakeResponse(200, "You are temporarily blocked", url=f"{WEB}/login"),
    )
    client = RoyalMailApiClient(EMAIL, PASSWORD, session=session)

    with pytest.raises(RoyalMailApiError) as err:
        await client.async_login()
    assert not isinstance(err.value, RoyalMailAuthError)
    assert err.value.retry_after == 30 * 60
    assert client.state["login_retry_at"] > time.time()


async def test_login_page_outage_raises_api_error():
    session = FakeSession()
    session.route("GET", f"{WEB}/login", FakeResponse(503, "down"))
    client = RoyalMailApiClient(EMAIL, PASSWORD, session=session)

    with pytest.raises(RoyalMailApiError):
        await client.async_login()


# ---------------------------------------------------------------------------
# parcels
# ---------------------------------------------------------------------------


async def test_get_parcels_merges_history_and_summary():
    session = FakeSession()
    _queue_sign_in(session)
    _queue_parcels(session, HISTORY, SUMMARY)
    client = RoyalMailApiClient(EMAIL, PASSWORD, session=session)
    await client.async_login()

    parcels = await client.async_get_parcels()

    assert [parcel["mailPieceId"] for parcel in parcels] == [
        "AB123456789GB",
        "CD987654321GB",
    ]
    assert parcels[0]["alias"] == "Kettle"
    assert parcels[0]["summary"]["lastEventCode"] == "EVGPD"
    # No tracking yet: the item keeps its place, without a summary.
    assert parcels[1]["summary"] is None


async def test_get_parcels_on_an_empty_account():
    session = FakeSession()
    _queue_sign_in(session)
    session.route(
        "GET",
        f"{API}user/user-1/history/{CLIENT_ID}",
        FakeResponse(200, json.dumps({"jwt": "t", "mpDetails": []})),
    )
    client = RoyalMailApiClient(EMAIL, PASSWORD, session=session)
    await client.async_login()

    assert await client.async_get_parcels() == []


async def test_get_parcels_retries_an_expired_history_token():
    session = FakeSession()
    _queue_sign_in(session)
    session.route(
        "GET",
        f"{API}user/user-1/history/{CLIENT_ID}",
        FakeResponse(200, json.dumps(HISTORY)),
    )
    session.route("GET", f"{API}summary", FakeResponse(401, "expired"))
    session.route(
        "GET",
        f"{API}user/user-1/history/{CLIENT_ID}",
        FakeResponse(200, json.dumps(HISTORY)),
    )
    _queue_parcels(session, HISTORY, SUMMARY)  # second summary, now accepted
    client = RoyalMailApiClient(EMAIL, PASSWORD, session=session)
    await client.async_login()

    assert len(await client.async_get_parcels()) == 2


async def test_rate_limited_parcels_carry_the_retry_after():
    session = FakeSession()
    _queue_sign_in(session)
    session.route(
        "GET",
        f"{API}user/user-1/history/{CLIENT_ID}",
        FakeResponse(429, "slow down", headers={"Retry-After": "120"}),
    )
    client = RoyalMailApiClient(EMAIL, PASSWORD, session=session)
    await client.async_login()

    with pytest.raises(RoyalMailApiError) as err:
        await client.async_get_parcels()
    assert err.value.status_code == 429
    assert err.value.retry_after == 120


async def test_a_saved_session_skips_the_sign_in():
    session = FakeSession()
    _queue_sign_in(session)
    client = RoyalMailApiClient(EMAIL, PASSWORD, session=session)
    await client.async_login()
    state = client.state

    resumed = FakeSession()
    _queue_parcels(resumed, HISTORY, SUMMARY)
    second = RoyalMailApiClient(EMAIL, PASSWORD, state, session=resumed)

    parcels = await second.async_get_parcels()

    assert len(parcels) == 2
    assert not any(call[0] == "POST" for call in resumed.calls)


async def test_an_old_saved_session_is_ignored():
    session = FakeSession()
    _queue_sign_in(session)
    client = RoyalMailApiClient(
        EMAIL,
        PASSWORD,
        {"jwt": "garbage", "cookies": "nonsense"},
        session=session,
    )
    assert await client.async_login() == {"userId": "user-1", "email": EMAIL}


# ---------------------------------------------------------------------------
# config
# ---------------------------------------------------------------------------


def test_api_config_parses_the_website_config():
    config = ApiConfig.from_website(CONFIG_PAYLOAD)
    assert config.client_id == CLIENT_ID
    assert config.history_url("user-1") == f"{API}user/user-1/history/{CLIENT_ID}"


def test_api_config_rejects_a_moved_shape():
    with pytest.raises(RoyalMailApiError):
        ApiConfig.from_website({"appConfig": {}})


# ---------------------------------------------------------------------------
# failure paths
# ---------------------------------------------------------------------------


async def test_login_raises_when_the_token_is_not_issued():
    session = FakeSession()
    session.route("GET", f"{WEB}/login", FakeResponse(200, LOGIN_PAGE))
    session.route(
        "POST",
        f"{WEB}/login",
        FakeResponse(200, "welcome", url=f"{WEB}/?check_logged_in=1"),
        cookie=("SSESSabc", "session-value"),
    )
    session.route(
        "GET",
        "spalp/rml_track_and_trace/json",
        FakeResponse(200, json.dumps(CONFIG_PAYLOAD)),
    )
    session.route("GET", f"{WEB}/user-data/jwt-token", FakeResponse(500, "oops"))
    client = RoyalMailApiClient(EMAIL, PASSWORD, session=session)

    with pytest.raises(RoyalMailApiError) as err:
        await client.async_login()
    assert not isinstance(err.value, RoyalMailAuthError)


async def test_login_page_without_the_form_is_an_api_error():
    session = FakeSession()
    session.route("GET", f"{WEB}/login", FakeResponse(200, "<html>no form here</html>"))
    client = RoyalMailApiClient(EMAIL, PASSWORD, session=session)

    with pytest.raises(RoyalMailApiError):
        await client.async_login()


async def test_login_form_without_a_build_id_is_an_api_error():
    session = FakeSession()
    session.route(
        "GET",
        f"{WEB}/login",
        FakeResponse(200, '<form id="user_login_form"></form>'),
    )
    client = RoyalMailApiClient(EMAIL, PASSWORD, session=session)

    with pytest.raises(RoyalMailApiError):
        await client.async_login()


async def test_a_refused_login_is_not_retried_until_the_backoff_ends():
    session = FakeSession()
    client = RoyalMailApiClient(
        EMAIL,
        PASSWORD,
        {"login_retry_at": time.time() + 120, "cookies": []},
        session=session,
    )

    with pytest.raises(RoyalMailApiError) as err:
        await client.async_login()
    assert err.value.retry_after == pytest.approx(120, abs=5)
    assert session.calls == []  # nothing hit the network


async def test_summary_rejected_twice_gives_up():
    session = FakeSession()
    _queue_sign_in(session)
    for _ in range(2):
        session.route(
            "GET",
            f"{API}user/user-1/history/{CLIENT_ID}",
            FakeResponse(200, json.dumps(HISTORY)),
        )
        session.route("GET", f"{API}summary", FakeResponse(401, "expired"))
    client = RoyalMailApiClient(EMAIL, PASSWORD, session=session)
    await client.async_login()

    with pytest.raises(RoyalMailApiError):
        await client.async_get_parcels()


async def test_a_config_outage_keeps_the_cached_config():
    session = FakeSession()
    _queue_sign_in(session)
    client = RoyalMailApiClient(EMAIL, PASSWORD, session=session)
    await client.async_login()

    session.route("GET", "spalp/rml_track_and_trace/json", FakeResponse(503, "down"))
    config = await client._async_load_config(force=True)

    assert config.client_id == CLIENT_ID


async def test_a_new_client_id_is_picked_up():
    session = FakeSession()
    _queue_sign_in(session)
    client = RoyalMailApiClient(EMAIL, PASSWORD, session=session)
    await client.async_login()

    moved = json.loads(json.dumps(CONFIG_PAYLOAD))
    moved["appConfig"]["epsApiConfig"]["ibmClientId"] = "new-client-id"
    session.route(
        "GET", "spalp/rml_track_and_trace/json", FakeResponse(200, json.dumps(moved))
    )

    assert (await client._async_load_config(force=True)).client_id == "new-client-id"


async def test_a_rejected_client_id_refreshes_the_config_and_retries():
    session = FakeSession()
    _queue_sign_in(session)
    session.route(
        "GET",
        f"{API}user/user-1/history/{CLIENT_ID}",
        FakeResponse(401, "this client id is not registered to plan"),
    )
    session.route(
        "GET",
        "spalp/rml_track_and_trace/json",
        FakeResponse(200, json.dumps(CONFIG_PAYLOAD)),
    )
    _queue_parcels(session, HISTORY, SUMMARY)
    client = RoyalMailApiClient(EMAIL, PASSWORD, session=session)
    await client.async_login()

    assert len(await client.async_get_parcels()) == 2


async def test_a_client_id_rejected_twice_gives_up():
    session = FakeSession()
    _queue_sign_in(session)
    marker = "this client id is not registered to plan"
    for _ in range(2):
        session.route(
            "GET",
            f"{API}user/user-1/history/{CLIENT_ID}",
            FakeResponse(401, marker),
        )
    session.route(
        "GET",
        "spalp/rml_track_and_trace/json",
        FakeResponse(200, json.dumps(CONFIG_PAYLOAD)),
    )
    client = RoyalMailApiClient(EMAIL, PASSWORD, session=session)
    await client.async_login()

    with pytest.raises(RoyalMailApiError):
        await client.async_get_parcels()


async def test_an_expired_token_is_reissued_once():
    session = FakeSession()
    _queue_sign_in(session)
    session.route(
        "GET",
        f"{API}user/user-1/history/{CLIENT_ID}",
        FakeResponse(401, "unauthorized"),
    )
    session.route(
        "GET",
        f"{WEB}/user-data/jwt-token",
        FakeResponse(200, json.dumps({"jwt_token": _jwt()})),
    )
    _queue_parcels(session, HISTORY, SUMMARY)
    client = RoyalMailApiClient(EMAIL, PASSWORD, session=session)
    await client.async_login()

    assert len(await client.async_get_parcels()) == 2


async def test_a_token_rejected_twice_gives_up():
    session = FakeSession()
    _queue_sign_in(session)
    for _ in range(2):
        session.route(
            "GET",
            f"{API}user/user-1/history/{CLIENT_ID}",
            FakeResponse(401, "unauthorized"),
        )
        session.route(
            "GET",
            f"{WEB}/user-data/jwt-token",
            FakeResponse(200, json.dumps({"jwt_token": _jwt()})),
        )
    client = RoyalMailApiClient(EMAIL, PASSWORD, session=session)
    await client.async_login()

    with pytest.raises(RoyalMailApiError):
        await client.async_get_parcels()


async def test_a_non_numeric_retry_after_is_dropped():
    session = FakeSession()
    _queue_sign_in(session)
    session.route(
        "GET",
        f"{API}user/user-1/history/{CLIENT_ID}",
        FakeResponse(429, "slow down", headers={"Retry-After": "later"}),
    )
    client = RoyalMailApiClient(EMAIL, PASSWORD, session=session)
    await client.async_login()

    with pytest.raises(RoyalMailApiError) as err:
        await client.async_get_parcels()
    assert err.value.retry_after is None


async def test_network_errors_become_api_errors():
    session = FakeSession()
    _queue_sign_in(session)
    session.route(
        "GET",
        f"{API}user/user-1/history/{CLIENT_ID}",
        CurlError("connection reset", 56),
    )
    client = RoyalMailApiClient(EMAIL, PASSWORD, session=session)
    await client.async_login()

    with pytest.raises(RoyalMailApiError):
        await client.async_get_parcels()


async def test_resume_with_a_valid_saved_token_makes_no_requests():
    """A still-valid saved JWT resumes with no network traffic at all."""
    session = FakeSession()
    _queue_sign_in(session)
    client = RoyalMailApiClient(EMAIL, PASSWORD, session=session)
    await client.async_login()
    state = client.state

    resumed = FakeSession()  # no routes: any request would fail the test
    second = RoyalMailApiClient(EMAIL, PASSWORD, state, session=resumed)

    assert await second.async_resume_session() == {
        "userId": "user-1",
        "email": EMAIL,
    }
    assert resumed.calls == []


async def test_resume_with_live_cookies_mints_without_a_login():
    """An expired JWT but live session cookie resumes by minting only."""
    session = FakeSession()
    _queue_sign_in(session)
    client = RoyalMailApiClient(EMAIL, PASSWORD, session=session)
    await client.async_login()
    state = client.state
    state["jwt"] = None  # token gone, cookie still good

    resumed = FakeSession()
    resumed.route(
        "GET",
        f"{WEB}/user-data/jwt-token",
        FakeResponse(200, json.dumps({"jwt_token": _jwt()})),
    )
    second = RoyalMailApiClient(EMAIL, PASSWORD, state, session=resumed)

    assert await second.async_resume_session() == {"userId": "user-1", "email": EMAIL}
    assert not any(call[0] == "POST" for call in resumed.calls)


async def test_resume_without_a_saved_session_signs_in():
    session = FakeSession()
    _queue_sign_in(session)
    client = RoyalMailApiClient(EMAIL, PASSWORD, session=session)

    assert await client.async_resume_session() == {"userId": "user-1", "email": EMAIL}
    assert any(call[0] == "POST" for call in session.calls)


async def test_resume_with_an_expired_session_signs_in_again():
    session = FakeSession()
    _queue_sign_in(session)
    client = RoyalMailApiClient(EMAIL, PASSWORD, session=session)
    await client.async_login()
    state = client.state
    state["jwt"] = None

    resumed = FakeSession()
    resumed.route("GET", f"{WEB}/user-data/jwt-token", FakeResponse(401, "gone"))
    _queue_sign_in(resumed)
    second = RoyalMailApiClient(
        EMAIL, PASSWORD, state, session=resumed, throttle=LoginThrottle()
    )

    assert await second.async_resume_session() == {"userId": "user-1", "email": EMAIL}
    assert any(call[0] == "POST" for call in resumed.calls)


async def test_a_new_reply_shape_warns_once_without_values(caplog):
    """Unseen payload keys warn once per session (pre-1.0), values excluded."""
    api_module._shapes_logged.clear()
    session = FakeSession()
    _queue_sign_in(session)
    client = RoyalMailApiClient(EMAIL, PASSWORD, session=session)
    await client.async_login()

    history = json.loads(json.dumps(HISTORY))
    history["brandNewKey"] = "sensitive-value"
    summary = json.loads(json.dumps(SUMMARY))
    summary["mailPieces"][0]["summary"]["brandNewKey"] = "sensitive-value"
    _queue_parcels(session, history, summary)
    _queue_parcels(session, history, summary)

    with caplog.at_level("WARNING", logger="custom_components.royal_mail.api"):
        await client.async_get_parcels()
        await client.async_get_parcels()

    assert caplog.text.count("new history keys=") == 1
    assert caplog.text.count("new summary detail keys=") == 1
    assert "brandNewKey" in caplog.text
    assert "sensitive-value" not in caplog.text


async def test_a_saved_session_can_still_mint_a_token():
    session = FakeSession()
    _queue_sign_in(session)
    client = RoyalMailApiClient(EMAIL, PASSWORD, session=session)
    await client.async_login()
    state = client.state
    state["jwt"] = None  # token gone, cookie still good

    resumed = FakeSession()
    resumed.route(
        "GET",
        f"{WEB}/user-data/jwt-token",
        FakeResponse(200, json.dumps({"jwt_token": _jwt()})),
    )
    _queue_parcels(resumed, HISTORY, SUMMARY)
    second = RoyalMailApiClient(EMAIL, PASSWORD, state, session=resumed)

    assert len(await second.async_get_parcels()) == 2
    assert not any(call[0] == "POST" for call in resumed.calls)


async def test_an_expired_saved_session_signs_in_again():
    session = FakeSession()
    _queue_sign_in(session)
    client = RoyalMailApiClient(EMAIL, PASSWORD, session=session)
    await client.async_login()
    state = client.state
    state["jwt"] = None

    resumed = FakeSession()
    resumed.route("GET", f"{WEB}/user-data/jwt-token", FakeResponse(401, "gone"))
    _queue_sign_in(resumed)
    _queue_parcels(resumed, HISTORY, SUMMARY)
    # A fresh throttle: this simulates a new process signing in again.
    second = RoyalMailApiClient(
        EMAIL, PASSWORD, state, session=resumed, throttle=LoginThrottle()
    )

    assert len(await second.async_get_parcels()) == 2
    assert any(call[0] == "POST" for call in resumed.calls)


async def test_a_failed_sign_in_after_an_expired_session_raises():
    session = FakeSession()
    _queue_sign_in(session)
    client = RoyalMailApiClient(EMAIL, PASSWORD, session=session)
    await client.async_login()
    state = client.state
    state["jwt"] = None

    resumed = FakeSession()
    resumed.route("GET", f"{WEB}/user-data/jwt-token", FakeResponse(401, "gone"))
    resumed.route("GET", f"{WEB}/login", FakeResponse(200, LOGIN_PAGE))
    resumed.route(
        "POST",
        f"{WEB}/login",
        FakeResponse(200, "welcome", url=f"{WEB}/?check_logged_in=1"),
        cookie=("SSESSabc", "session-value"),
    )
    resumed.route(
        "GET",
        "spalp/rml_track_and_trace/json",
        FakeResponse(200, json.dumps(CONFIG_PAYLOAD)),
    )
    resumed.route("GET", f"{WEB}/user-data/jwt-token", FakeResponse(500, "oops"))
    second = RoyalMailApiClient(
        EMAIL, PASSWORD, state, session=resumed, throttle=LoginThrottle()
    )

    with pytest.raises(RoyalMailApiError):
        await second.async_get_parcels()


async def test_restore_drops_expired_cookies():
    client = RoyalMailApiClient(
        EMAIL,
        PASSWORD,
        {
            "cookies": [
                {
                    "name": "SSESSold",
                    "value": "gone",
                    "domain": "www.royalmail.com",
                    "path": "/",
                    "expires": time.time() - 60,
                }
            ]
        },
        session=FakeSession(),
    )

    assert client._session.cookies.jar == []


async def test_a_config_outage_without_a_cache_is_fatal():
    session = FakeSession()
    session.route("GET", f"{WEB}/login", FakeResponse(200, LOGIN_PAGE))
    session.route(
        "POST",
        f"{WEB}/login",
        FakeResponse(200, "welcome", url=f"{WEB}/?check_logged_in=1"),
        cookie=("SSESSabc", "session-value"),
    )
    session.route("GET", "spalp/rml_track_and_trace/json", FakeResponse(500, "down"))
    client = RoyalMailApiClient(EMAIL, PASSWORD, session=session)

    with pytest.raises(RoyalMailApiError):
        await client.async_login()


# ---------------------------------------------------------------------------
# parsing helpers
# ---------------------------------------------------------------------------


def test_config_rejects_an_insecure_base_url():
    payload = json.loads(json.dumps(CONFIG_PAYLOAD))
    payload["appConfig"]["epsApiConfig"]["baseUrl"] = "http://api.example.test"
    with pytest.raises(RoyalMailApiError):
        ApiConfig.from_website(payload)


def test_config_rejects_an_empty_client_id():
    payload = json.loads(json.dumps(CONFIG_PAYLOAD))
    payload["appConfig"]["epsApiConfig"]["ibmClientId"] = "   "
    with pytest.raises(RoyalMailApiError):
        ApiConfig.from_website(payload)


async def test_a_non_json_response_is_an_api_error():
    session = FakeSession()
    _queue_sign_in(session)
    session.route(
        "GET", f"{API}user/user-1/history/{CLIENT_ID}", FakeResponse(200, "not json")
    )
    client = RoyalMailApiClient(EMAIL, PASSWORD, session=session)
    await client.async_login()

    with pytest.raises(RoyalMailApiError):
        await client.async_get_parcels()


async def test_a_json_list_response_is_an_api_error():
    session = FakeSession()
    _queue_sign_in(session)
    session.route(
        "GET", f"{API}user/user-1/history/{CLIENT_ID}", FakeResponse(200, "[]")
    )
    client = RoyalMailApiClient(EMAIL, PASSWORD, session=session)
    await client.async_login()

    with pytest.raises(RoyalMailApiError):
        await client.async_get_parcels()


@pytest.mark.parametrize("token", [None, 42, "only.two", "abc"])
def test_jwt_claims_reject_non_jwts(token):
    with pytest.raises(ValueError):
        _jwt_claims(token)


def test_jwt_claims_reject_a_non_object_payload():
    payload = base64.urlsafe_b64encode(b"[]").rstrip(b"=").decode()
    with pytest.raises(TypeError):
        _jwt_claims(f"a.{payload}.c")


def test_error_message_reads_the_structured_fields():
    response = FakeResponse(500, json.dumps({"errors": [{"errorDescription": "bad"}]}))
    assert _error_message(response) == "bad"
    response = FakeResponse(500, json.dumps({"message": "worse"}))
    assert _error_message(response) == "worse"
    response = FakeResponse(500, "plain text")
    assert _error_message(response) == "plain text"


async def test_a_structured_error_reaches_the_exception():
    session = FakeSession()
    _queue_sign_in(session)
    session.route(
        "GET",
        f"{API}user/user-1/history/{CLIENT_ID}",
        FakeResponse(500, json.dumps({"errors": [{"errorCause": "backend down"}]})),
    )
    client = RoyalMailApiClient(EMAIL, PASSWORD, session=session)
    await client.async_login()

    with pytest.raises(RoyalMailApiError) as err:
        await client.async_get_parcels()
    assert "backend down" in str(err.value)


async def test_a_token_endpoint_without_a_token_is_an_api_error():
    session = FakeSession()
    session.route("GET", f"{WEB}/login", FakeResponse(200, LOGIN_PAGE))
    session.route(
        "POST",
        f"{WEB}/login",
        FakeResponse(200, "welcome", url=f"{WEB}/?check_logged_in=1"),
        cookie=("SSESSabc", "session-value"),
    )
    session.route(
        "GET",
        "spalp/rml_track_and_trace/json",
        FakeResponse(200, json.dumps(CONFIG_PAYLOAD)),
    )
    session.route("GET", f"{WEB}/user-data/jwt-token", FakeResponse(200, "{}"))
    client = RoyalMailApiClient(EMAIL, PASSWORD, session=session)

    with pytest.raises(RoyalMailApiError):
        await client.async_login()


async def test_a_token_without_a_user_id_is_an_api_error():
    session = FakeSession()
    session.route("GET", f"{WEB}/login", FakeResponse(200, LOGIN_PAGE))
    session.route(
        "POST",
        f"{WEB}/login",
        FakeResponse(200, "welcome", url=f"{WEB}/?check_logged_in=1"),
        cookie=("SSESSabc", "session-value"),
    )
    session.route(
        "GET",
        "spalp/rml_track_and_trace/json",
        FakeResponse(200, json.dumps(CONFIG_PAYLOAD)),
    )
    session.route(
        "GET",
        f"{WEB}/user-data/jwt-token",
        FakeResponse(200, json.dumps({"jwt_token": _jwt(sub="")})),
    )
    client = RoyalMailApiClient(EMAIL, PASSWORD, session=session)

    with pytest.raises(RoyalMailApiError):
        await client.async_login()


def test_error_message_falls_back_when_no_known_field():
    assert _error_message(FakeResponse(500, json.dumps({"unexpected": 1}))) == (
        '{"unexpected": 1}'
    )


# ---------------------------------------------------------------------------
# shared login throttle
# ---------------------------------------------------------------------------


async def test_shared_throttle_spaces_sign_ins_across_clients():
    """A second client signing in straight away is refused without network."""
    throttle = LoginThrottle()
    first_session = FakeSession()
    _queue_sign_in(first_session)
    first = RoyalMailApiClient(
        EMAIL, PASSWORD, session=first_session, throttle=throttle
    )
    await first.async_login()

    second_session = FakeSession()
    _queue_sign_in(second_session)
    second = RoyalMailApiClient(
        EMAIL, PASSWORD, session=second_session, throttle=throttle
    )
    with pytest.raises(RoyalMailApiError) as err:
        await second.async_login()
    assert err.value.retry_after == pytest.approx(LOGIN_SPACING, abs=5)
    assert second_session.calls == []  # refused before any request


async def test_a_login_refusal_pauses_other_clients():
    """A temporary block reported to one client pauses every client's login."""
    throttle = LoginThrottle()
    first_session = FakeSession()
    first_session.route("GET", f"{WEB}/login", FakeResponse(200, LOGIN_PAGE))
    first_session.route(
        "POST",
        f"{WEB}/login",
        FakeResponse(200, "You are temporarily blocked", url=f"{WEB}/login"),
    )
    first = RoyalMailApiClient(
        EMAIL, PASSWORD, session=first_session, throttle=throttle
    )
    with pytest.raises(RoyalMailApiError):
        await first.async_login()

    second_session = FakeSession()
    _queue_sign_in(second_session)
    second = RoyalMailApiClient(
        EMAIL, PASSWORD, session=second_session, throttle=throttle
    )
    with pytest.raises(RoyalMailApiError) as err:
        await second.async_login()
    assert err.value.retry_after == pytest.approx(30 * 60, abs=10)
    assert second_session.calls == []


async def test_separate_throttles_do_not_interfere():
    """Clients with their own throttle (a fresh process) sign in freely."""
    first_session = FakeSession()
    _queue_sign_in(first_session)
    first = RoyalMailApiClient(
        EMAIL, PASSWORD, session=first_session, throttle=LoginThrottle()
    )
    await first.async_login()

    second_session = FakeSession()
    _queue_sign_in(second_session)
    second = RoyalMailApiClient(
        EMAIL, PASSWORD, session=second_session, throttle=LoginThrottle()
    )
    assert await second.async_login() == {"userId": "user-1", "email": EMAIL}


# ---------------------------------------------------------------------------
# session-cookie sign-in
# ---------------------------------------------------------------------------


def test_state_from_session_cookie_parses_name_value():
    state = state_from_session_cookie("SSESSabcdef12345678=cookie-value")
    assert state["cookies"] == [
        {
            "name": "SSESSabcdef12345678",
            "value": "cookie-value",
            "domain": "www.royalmail.com",
            "path": "/",
            "secure": True,
        }
    ]


def test_state_from_session_cookie_strips_a_cookie_header():
    state = state_from_session_cookie("Cookie: SSESSabc=value ")
    assert state["cookies"][0]["name"] == "SSESSabc"


@pytest.mark.parametrize(
    "value", ["", "just-a-value", "notsess=value", "SSESS=", "=value", "SSESS=  "]
)
def test_state_from_session_cookie_rejects_rubbish(value):
    with pytest.raises(ValueError):
        state_from_session_cookie(value)


async def test_session_cookie_verifies_without_a_login_post():
    """The cookie path must never post the login form."""
    session = FakeSession()
    session.route(
        "GET",
        "spalp/rml_track_and_trace/json",
        FakeResponse(200, json.dumps(CONFIG_PAYLOAD)),
    )
    session.route(
        "GET",
        f"{WEB}/user-data/jwt-token",
        FakeResponse(200, json.dumps({"jwt_token": _jwt()})),
    )
    client = RoyalMailApiClient(
        EMAIL,
        PASSWORD,
        state_from_session_cookie("SSESSabc=cookie-value"),
        session=session,
    )

    assert await client.async_verify_session_cookie() == {
        "userId": "user-1",
        "email": EMAIL,
    }
    assert not any(call[0] == "POST" for call in session.calls)


async def test_a_rejected_session_cookie_is_an_auth_error():
    session = FakeSession()
    session.route(
        "GET",
        "spalp/rml_track_and_trace/json",
        FakeResponse(200, json.dumps(CONFIG_PAYLOAD)),
    )
    session.route("GET", f"{WEB}/user-data/jwt-token", FakeResponse(403, "no"))
    client = RoyalMailApiClient(
        EMAIL,
        PASSWORD,
        state_from_session_cookie("SSESSabc=expired"),
        session=session,
    )

    with pytest.raises(RoyalMailAuthError):
        await client.async_verify_session_cookie()


async def test_the_login_form_is_posted_to_the_drupal_route():
    """The /login alias is edge-refused for flagged connections; the native
    route is not. The POST must target /user/login, with the page as referrer.
    """
    session = FakeSession()
    _queue_sign_in(session)
    client = RoyalMailApiClient(EMAIL, PASSWORD, session=session)
    await client.async_login()

    post = next(call for call in session.calls if call[0] == "POST")
    assert post[1] == f"{WEB}/login"
    assert post[4]["Referer"] == f"{WEB}/login"


# ---------------------------------------------------------------------------
# one-time login link
# ---------------------------------------------------------------------------


def _reset_page(target: str) -> str:
    return f'<a href="{target}">Log in</a>'


async def test_a_direct_one_time_link_signs_in_with_gets_only():
    session = FakeSession()
    session.route(
        "GET",
        "user/reset/12/1760000000/token/login",
        FakeResponse(302, "", url=f"{WEB}/user"),
        cookie=("SSESSabc", "session-value"),
    )
    session.route(
        "GET",
        "spalp/rml_track_and_trace/json",
        FakeResponse(200, json.dumps(CONFIG_PAYLOAD)),
    )
    session.route(
        "GET",
        f"{WEB}/user-data/jwt-token",
        FakeResponse(200, json.dumps({"jwt_token": _jwt()})),
    )
    client = RoyalMailApiClient(EMAIL, PASSWORD, session=session)

    assert await client.async_verify_login_link(
        f"{WEB}/user/reset/12/1760000000/token/login"
    ) == {"userId": "user-1", "email": EMAIL}
    assert not any(call[0] == "POST" for call in session.calls)


async def test_a_confirm_page_link_is_followed():
    """The emailed URL shows a confirm page; its button carries the login."""
    session = FakeSession()
    session.route(
        "GET",
        "user/reset/12/1760000000/token",
        FakeResponse(200, _reset_page(f"{WEB}/user/reset/12/1760000000/token/login")),
    )
    session.route(
        "GET",
        "user/reset/12/1760000000/token/login",
        FakeResponse(302, "", url=f"{WEB}/user"),
        cookie=("SSESSabc", "session-value"),
    )
    session.route(
        "GET",
        "spalp/rml_track_and_trace/json",
        FakeResponse(200, json.dumps(CONFIG_PAYLOAD)),
    )
    session.route(
        "GET",
        f"{WEB}/user-data/jwt-token",
        FakeResponse(200, json.dumps({"jwt_token": _jwt()})),
    )
    client = RoyalMailApiClient(EMAIL, PASSWORD, session=session)

    assert await client.async_verify_login_link(
        f"{WEB}/user/reset/12/1760000000/token"
    ) == {"userId": "user-1", "email": EMAIL}
    assert not any(call[0] == "POST" for call in session.calls)


@pytest.mark.parametrize(
    "link",
    [
        "https://example.test/user/reset/1/2/3/login",
        "not a link",
    ],
)
async def test_a_foreign_or_malformed_link_is_rejected(link):
    session = FakeSession()
    client = RoyalMailApiClient(EMAIL, PASSWORD, session=session)
    with pytest.raises(ValueError):
        await client.async_verify_login_link(link)
    assert session.calls == []


async def test_a_used_one_time_link_is_an_auth_error():
    session = FakeSession()
    session.route(
        "GET",
        "user/reset/12/1760000000/token",
        FakeResponse(200, "<p>This link has already been used.</p>"),
    )
    client = RoyalMailApiClient(EMAIL, PASSWORD, session=session)
    with pytest.raises(RoyalMailAuthError):
        await client.async_verify_login_link(f"{WEB}/user/reset/12/1760000000/token")


async def test_a_broken_one_time_link_is_an_api_error():
    session = FakeSession()
    session.route("GET", "user/reset", FakeResponse(404, "gone"))
    client = RoyalMailApiClient(EMAIL, PASSWORD, session=session)
    with pytest.raises(RoyalMailApiError):
        await client.async_verify_login_link(f"{WEB}/user/reset/12/1/tok/login")


async def test_an_anonymous_session_cookie_does_not_skip_the_confirm_page():
    """Drupal hands anonymous visitors an SSESS-named cookie too; the link
    flow must still follow the confirm page's one-time login button."""
    session = FakeSession()
    session.route(
        "GET",
        "user/reset/12/1760000000/token",
        FakeResponse(200, _reset_page(f"{WEB}/user/reset/12/1760000000/token/login")),
        cookie=("SSESSanon", "anonymous-session"),
    )
    session.route(
        "GET",
        "user/reset/12/1760000000/token/login",
        FakeResponse(302, "", url=f"{WEB}/user"),
        cookie=("SSESSabc", "session-value"),
    )
    session.route(
        "GET",
        "spalp/rml_track_and_trace/json",
        FakeResponse(200, json.dumps(CONFIG_PAYLOAD)),
    )
    session.route(
        "GET",
        f"{WEB}/user-data/jwt-token",
        FakeResponse(200, json.dumps({"jwt_token": _jwt()})),
    )
    client = RoyalMailApiClient(EMAIL, PASSWORD, session=session)

    assert await client.async_verify_login_link(
        f"{WEB}/user/reset/12/1760000000/token"
    ) == {"userId": "user-1", "email": EMAIL}


async def test_a_used_link_with_a_stray_session_cookie_is_an_auth_error():
    """An anonymous cookie plus an expired link must surface as invalid_link,
    not as a connection error, when the token endpoint refuses us."""
    session = FakeSession()
    session.route(
        "GET",
        "user/reset/12/1760000000/token",
        FakeResponse(200, "<p>This link is no longer valid.</p>"),
        cookie=("SSESSanon", "anonymous-session"),
    )
    session.route(
        "GET",
        "spalp/rml_track_and_trace/json",
        FakeResponse(200, json.dumps(CONFIG_PAYLOAD)),
    )
    session.route("GET", f"{WEB}/user-data/jwt-token", FakeResponse(403, "no"))
    client = RoyalMailApiClient(EMAIL, PASSWORD, session=session)

    with pytest.raises(RoyalMailAuthError):
        await client.async_verify_login_link(f"{WEB}/user/reset/12/1760000000/token")

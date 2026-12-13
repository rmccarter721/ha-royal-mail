"""Client for the Royal Mail consumer website API.

Royal Mail's public tracking endpoint sits behind an hCaptcha, so an
integration that only knows a tracking code cannot read an item's status
without a solved captcha. The website's signed-in API does not: once the
account's session cookie is in place, the tracked-items history and the
summary of every item in it are answered without one. This client therefore
signs in to www.royalmail.com the way a browser does and reads the account's
tracked items.

The login and web-API flow was first documented and implemented by the
jampez77/RoyalMail integration (MIT, Copyright (c) 2023 Jamie Nandhra-Pezone);
this module is a trimmed reimplementation of that flow for the parcel suite.

Every web API detail (client id, base URL, paths, language) comes from the
website's own runtime config, so nothing about the API is hardcoded here.

This module has no Home Assistant imports on purpose, so the mapping can be
tested on its own.
"""

from __future__ import annotations

import base64
from contextlib import suppress
from dataclasses import asdict, dataclass
import json
import logging
import re
import time
from typing import Any, Literal
from urllib.parse import quote, urljoin, urlsplit

from curl_cffi import CurlError
from curl_cffi.requests import AsyncSession, Response

from .const import NEW_ISSUE_URL

_LOGGER = logging.getLogger(__name__)

# curl_cffi types the method as a literal; the client only ever sends GET and POST.
HttpMethod = Literal[
    "GET", "POST", "PUT", "DELETE", "OPTIONS", "HEAD", "TRACE", "PATCH", "QUERY"
]

WEB_URL = "https://www.royalmail.com"
LOGIN_URL = f"{WEB_URL}/login"
# POSTs to /login and its variants are the only way Drupal processes the
# login form. Akamai refuses them from connections it has flagged, so the
# config flow also accepts the one-time login link from the site's
# "forgotten password" email and a pasted session cookie — both GET-only
# (async_verify_login_link / async_verify_session_cookie).
CONFIG_URL = f"{WEB_URL}/spalp/rml_track_and_trace/json"
TRACK_PAGE_URL = f"{WEB_URL}/track-your-item"
# suite: allow browser user-agent (Akamai serves a bot challenge instead of the
# login page to anything that looks automated; the client already impersonates
# Chrome's TLS, and the browser UA has to match it)
USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/154.0.0.0 Safari/537.36"
)
# Akamai fronts www.royalmail.com and only lets real browser TLS through.
IMPERSONATE = "chrome"

WEB_TIMEOUT = 30
TOKEN_REFRESH_MARGIN = 300
CONFIG_MAX_AGE = 24 * 3600
CONFIG_RETRY_AFTER = 3600
# Royal Mail blocks logins after a few attempts in quick succession, so after a
# refusal we wait before trying again, doubling the wait each time.
LOGIN_BACKOFF = 30 * 60
LOGIN_BACKOFF_MAX = 4 * 3600
# Minimum spacing between sign-in attempts, shared across every client.
LOGIN_SPACING = 60


class LoginThrottle:
    """Spaces sign-in attempts across every client in this process.

    A config-flow attempt creates a fresh client, so per-client backoff
    alone cannot stop repeated submits (or several entries) from hammering
    the login form — and Royal Mail blocks logins after a few quick
    attempts, with Akamai refusing flagged connections outright. One shared
    throttle therefore gates every sign-in: attempts are spaced
    ``LOGIN_SPACING`` apart, and a refusal (temporary block or edge 403)
    pauses all clients for the backoff. The checks are synchronous: on
    Home Assistant's single event loop there is no ``await`` between check
    and record, so no lock is needed.
    """

    def __init__(self) -> None:
        """Start with no spacing or refusal in effect."""
        self._next_attempt_at = 0.0
        self._refused_until = 0.0

    def acquire(self) -> float:
        """Return seconds to wait before signing in, or 0 and take a slot."""
        now = time.time()
        wait = max(self._refused_until, self._next_attempt_at) - now
        if wait > 0:
            return wait
        self._next_attempt_at = now + LOGIN_SPACING
        return 0.0

    def note_refused(self, retry_after: float) -> None:
        """Pause every client's sign-in for ``retry_after`` seconds."""
        self._refused_until = max(self._refused_until, time.time() + retry_after)

    def reset(self) -> None:
        """Forget all throttle state (tests)."""
        self._next_attempt_at = 0.0
        self._refused_until = 0.0


SHARED_LOGIN_THROTTLE = LoginThrottle()

_FORM_BUILD_ID = re.compile(r'name="form_build_id"\s+value="([^"]+)"')
_RATE_LIMIT_MARKERS = ("experiencing technical issues", "temporarily blocked")
_CLIENT_ID_MARKERS = ("client id", "not registered to plan")

# Keys Royal Mail is known to send, per payload. Shapes are pre-1.0-guessed
# (no real parcel followed yet), so a new key warns once per HA session —
# key names only, never values, which may identify a parcel or a person.
_KNOWN_HISTORY_KEYS = frozenset({"jwt", "mpDetails"})
_KNOWN_DETAIL_KEYS = frozenset({"mailPieceId", "alias", "lastAccessedTimestamp"})
_KNOWN_SUMMARY_LIST_KEYS = frozenset({"mailPieces"})
_KNOWN_SUMMARY_ITEM_KEYS = frozenset(
    {"mailPieceId", "status", "carrierShortName", "carrierFullName", "summary"}
)
_KNOWN_SUMMARY_KEYS = frozenset(
    {
        "productId",
        "productName",
        "productDescription",
        "originCountryName",
        "destinationCountryName",
        "lastEventCode",
        "lastEventName",
        "lastEventDateTime",
        "lastEventLocationName",
        "statusCategory",
        "statusDescription",
        "summaryLine",
        "detailedStatusCategory",
    }
)
_shapes_logged: set[str] = set()


def _warn_once(key: str, detail: str, *args: object) -> None:
    """Log one WARNING per unseen reply shape, with the copy-paste issue link."""
    if key in _shapes_logged:
        return
    _shapes_logged.add(key)
    _LOGGER.warning(
        "Unrecognised Royal Mail reply — help us support it. Open an issue "
        "and paste this line: %s\n  %s",
        NEW_ISSUE_URL,
        detail % args,
    )


def _check_shape(label: str, payload: Any, known: frozenset[str]) -> None:
    """Warn once about keys in ``payload`` this build has never seen."""
    if not isinstance(payload, dict):
        _warn_once(f"{label}:type", "%s reply is not an object", label)
        return
    if extra := sorted(set(payload) - known):
        _warn_once(f"{label}:" + ",".join(extra), "new %s keys=%s", label, extra)


class RoyalMailApiError(Exception):
    """Base error for the Royal Mail client."""

    def __init__(
        self,
        detail: str,
        *,
        status_code: int | None = None,
        retry_after: float | None = None,
    ) -> None:
        """Store the status code and the ``Retry-After`` value, if any."""
        super().__init__(f"Royal Mail API request failed: {detail}")
        self.detail = detail
        self.status_code = status_code
        self.retry_after = retry_after


class RoyalMailAuthError(RoyalMailApiError):
    """Royal Mail rejected the account's credentials."""


class _SessionExpired(RoyalMailApiError):
    """The saved website session can no longer mint tokens."""


@dataclass(frozen=True, slots=True)
class ApiConfig:
    """Web API settings published in the website's runtime config."""

    client_id: str
    base_url: str
    mailpieces_path: str
    user_seg: str
    history_seg: str
    summary_seg: str
    events_seg: str
    jwt_token_path: str
    language: str
    timeout: float

    @classmethod
    def from_website(cls, payload: Any) -> ApiConfig:
        """Parse the JSON served at CONFIG_URL."""
        try:
            eps = payload["appConfig"]["epsApiConfig"]
            base_url = _https_url(_text(eps["baseUrl"]))
            return cls(
                client_id=_text(eps["ibmClientId"]),
                base_url=base_url,
                mailpieces_path=f"/{_text(eps['mailpieces']).strip('/')}/",
                user_seg=_text(eps["user"]).strip("/"),
                history_seg=_text(eps["history"]).strip("/"),
                summary_seg=_text(eps["summary"]).strip("/"),
                events_seg=_text(eps["events"]).strip("/"),
                jwt_token_path=f"/{_text(eps['jwtToken']).lstrip('/')}",
                language=_text(payload["appText"]["localisation"]["apiLanguage"]),
                timeout=float(eps.get("networkTimeOut(in_seconds)") or 20),
            )
        except (KeyError, TypeError, ValueError, AttributeError) as err:
            raise RoyalMailApiError("unexpected website config format") from err

    def mailpieces_url(self, *segments: str) -> str:
        """Build a URL under the mailpieces API."""
        path = "/".join(quote(segment, safe="") for segment in segments)
        return f"{self.base_url}{self.mailpieces_path}{path}"

    def history_url(self, user_id: str) -> str:
        """URL of the account's tracked-items history."""
        return self.mailpieces_url(
            self.user_seg, user_id, self.history_seg, self.client_id
        )


def state_from_session_cookie(value: str) -> dict[str, Any]:
    """Turn a pasted ``name=value`` session cookie into a resumable state.

    The cookie must be the website's Drupal session one (name starts with
    ``SSESS``); the value is the browser's, so HA never posts the login form.
    Raises ``ValueError`` on anything that is not a usable cookie.
    """
    text = value.strip()
    if text.lower().startswith("cookie:"):
        text = text[7:].strip()
    name, sep, cookie_value = text.partition("=")
    name = name.strip()
    cookie_value = cookie_value.strip()
    if not sep or not name or not cookie_value:
        raise ValueError("expected the cookie as name=value")
    if not name.upper().startswith("SSESS"):
        raise ValueError("not a website session cookie (expected SSESS...)")
    return {
        "cookies": [
            {
                "name": name,
                "value": cookie_value,
                "domain": "www.royalmail.com",
                "path": "/",
                "secure": True,
            }
        ]
    }


class RoyalMailApiClient:
    """Signs in to royalmail.com and reads the account's tracked items."""

    def __init__(
        self,
        email: str,
        password: str,
        state: dict[str, Any] | None = None,
        *,
        session: AsyncSession | None = None,
        throttle: LoginThrottle | None = None,
    ) -> None:
        """Create a client, optionally resuming a saved session."""
        self._email = email
        self._password = password
        self._throttle = throttle or SHARED_LOGIN_THROTTLE
        self._session = session or AsyncSession(impersonate=IMPERSONATE)
        self._jwt: str | None = None
        self._jwt_claims: dict[str, Any] = {}
        self._config: ApiConfig | None = None
        self._config_fetched = 0.0
        self._login_retry_at = 0.0
        self._login_backoff: float = LOGIN_BACKOFF
        if state:
            self._restore(state)

    @property
    def user_id(self) -> str:
        """The Royal Mail account number, or "" before the first token."""
        return str(self._jwt_claims.get("sub", ""))

    @property
    def state(self) -> dict[str, Any]:
        """Everything needed to resume without logging in again."""
        return {
            "jwt": self._jwt,
            "cookies": [
                {
                    "name": cookie.name,
                    "value": cookie.value,
                    "domain": cookie.domain,
                    "path": cookie.path,
                    "secure": cookie.secure,
                    "expires": cookie.expires,
                }
                for cookie in self._session.cookies.jar
                if cookie.value is not None
            ],
            "config": asdict(self._config) if self._config else None,
            "config_fetched": self._config_fetched,
            "login_retry_at": self._login_retry_at,
            "login_backoff": self._login_backoff,
        }

    async def async_close(self) -> None:
        """Close the HTTP session."""
        await self._session.close()

    async def async_verify_session_cookie(self) -> dict[str, Any]:
        """Validate a user-provided session cookie by minting a token.

        GETs only — the login form is never posted, so this works even while
        Akamai refuses sign-in POSTs from a flagged connection. A rejected
        cookie is an auth error: the user pastes a fresh one.
        """
        try:
            await self._mint_token()
        except _SessionExpired as err:
            raise RoyalMailAuthError("Royal Mail rejected the session cookie") from err
        return {"userId": self.user_id, "email": self._email}

    async def async_verify_login_link(
        self, link_url: str, password: str
    ) -> dict[str, Any]:
        """Sign in through a one-time "forgotten password" link.

        Royal Mail's reset flow never posts the login form (which the edge
        refuses for flagged connections): the emailed link opens a confirm
        page whose "Set password" form redirects to a session-bound
        set-password page, and submitting that page sets the account
        password to ``password`` and signs this session in. Nothing is
        changed until the final step, so a link whose earlier steps fail
        stays usable.
        """
        host = urlsplit(link_url).hostname or ""
        if host != "royalmail.com" and not host.endswith(".royalmail.com"):
            raise ValueError("not a royalmail.com link")
        page = await self._request("GET", link_url, headers=_page_headers())
        if page.status_code >= 400:
            raise RoyalMailApiError(
                f"one-time login link returned HTTP {page.status_code}",
                status_code=page.status_code,
            )
        # Step 1: the confirm page's "Set password" form.
        form = _form_by_id(page.text, "user_pass_reset")
        if form is None:
            raise RoyalMailAuthError(
                "the link did not open a Royal Mail password-reset page"
            )
        data, action = _form_fields(form)
        confirm = await self._request(
            "POST",
            urljoin(WEB_URL, action),
            data=data,
            headers={**_page_headers(), "Origin": WEB_URL, "Referer": str(page.url)},
        )
        if confirm.status_code >= 400:
            raise RoyalMailApiError(
                f"the reset confirm step returned HTTP {confirm.status_code}",
                status_code=confirm.status_code,
            )
        # Step 2: the session-bound set-password page.
        form = _password_form(confirm.text)
        if form is None:
            if self._has_web_session():
                _LOGGER.debug("Reset flow signed in without a password form")
            else:
                _LOGGER.warning("Reset confirm done but no set-password form followed")
                raise RoyalMailAuthError("the one-time link did not sign us in")
        else:
            data, action = _form_fields(form, fill_password=password)
            submitted = await self._request(
                "POST",
                urljoin(WEB_URL, action),
                data=data,
                headers={
                    **_page_headers(),
                    "Origin": WEB_URL,
                    "Referer": str(confirm.url),
                },
            )
            if submitted.status_code >= 400:
                raise RoyalMailApiError(
                    f"the set-password step returned HTTP {submitted.status_code}",
                    status_code=submitted.status_code,
                )
            if not self._has_web_session():
                _LOGGER.warning(
                    "Set-password page answered but granted no session: %s",
                    _page_message(submitted.text),
                )
                raise RoyalMailAuthError(
                    "setting the password did not sign us in "
                    "(check the password meets Royal Mail's rules)"
                )
        try:
            await self._async_load_config(force=True)
            await self._mint_token()
        except _SessionExpired as err:
            _LOGGER.warning(
                "Reset flow arrived with a session the token endpoint refused (%s)", err
            )
            raise RoyalMailAuthError("the one-time link's session was refused") from err
        return {"userId": self.user_id, "email": self._email}

    async def async_login(self) -> dict[str, Any]:
        """Sign in and return the account this entry belongs to."""
        await self._async_sign_in()
        try:
            await self._mint_token()
        except _SessionExpired as err:
            raise RoyalMailApiError("signed in but could not get an API token") from err
        return {"userId": self.user_id, "email": self._email}

    async def async_resume_session(self) -> dict[str, Any]:
        """Resume the saved session, signing in only if it no longer works.

        Setup uses this so a restart or reload does not burn a login: a
        still-valid JWT is reused as-is and a live session cookie just mints
        a fresh token; the login form is posted only when the saved session
        has really expired.
        """
        await self._async_ensure_token()
        return {"userId": self.user_id, "email": self._email}

    async def async_get_parcels(self) -> list[dict[str, Any]]:
        """Return every item in the account's tracked-items history."""
        for attempt in range(2):
            history = _json(
                await self._api("GET", lambda c: c.history_url(self.user_id))
            )
            _check_shape("history", history, _KNOWN_HISTORY_KEYS)
            details = [
                detail
                for detail in history.get("mpDetails") or []
                if isinstance(detail, dict) and detail.get("mailPieceId")
            ]
            for detail in details:
                _check_shape("history item", detail, _KNOWN_DETAIL_KEYS)
            if not details:
                return []
            # The history token expires within a minute, so ask straight away.
            response = await self._api(
                "GET",
                lambda c: c.mailpieces_url(c.summary_seg),
                params={"mailPieceId": history.get("jwt", "")},
                passthrough=(400, 401),
            )
            if response.status_code in (400, 401):
                _LOGGER.debug(
                    "Royal Mail summary rejected the history token (attempt %s)",
                    attempt + 1,
                )
                continue
            summary_list = _json(response)
            _check_shape("summary", summary_list, _KNOWN_SUMMARY_LIST_KEYS)
            items = {}
            for item in summary_list.get("mailPieces") or []:
                if not (isinstance(item, dict) and item.get("mailPieceId")):
                    continue
                _check_shape("summary item", item, _KNOWN_SUMMARY_ITEM_KEYS)
                if isinstance(item.get("summary"), dict):
                    _check_shape("summary detail", item["summary"], _KNOWN_SUMMARY_KEYS)
                items[str(item["mailPieceId"])] = item
            return [
                _merge_item(detail, items.get(str(detail["mailPieceId"])))
                for detail in details
            ]
        raise RoyalMailApiError("Royal Mail kept rejecting the summary request")

    # -- internals ---------------------------------------------------------

    async def _async_load_config(self, *, force: bool = False) -> ApiConfig:
        if (
            self._config is not None
            and not force
            and time.time() - self._config_fetched < CONFIG_MAX_AGE
        ):
            return self._config
        try:
            response = await self._request(
                "GET",
                CONFIG_URL,
                headers={
                    "Accept": "application/json, text/plain, */*",
                    "Referer": TRACK_PAGE_URL,
                },
            )
            config = _parse_config(response)
        except RoyalMailApiError as err:
            if self._config is None:
                raise
            _LOGGER.debug("Keeping cached Royal Mail config: %s", err)
            self._config_fetched = time.time() - CONFIG_MAX_AGE + CONFIG_RETRY_AFTER
            return self._config
        if self._config is not None and config.client_id != self._config.client_id:
            _LOGGER.info("Royal Mail published a new web API client id")
        self._config = config
        self._config_fetched = time.time()
        return config

    async def _async_sign_in(self) -> None:
        if (wait := self._login_retry_at - time.time()) > 0:
            raise RoyalMailApiError(
                f"Royal Mail is refusing logins for another {wait:.0f}s",
                retry_after=wait,
            )
        if (throttle_wait := self._throttle.acquire()) > 0:
            raise RoyalMailApiError(
                f"Royal Mail sign-ins are spaced out; retry in {throttle_wait:.0f}s",
                retry_after=throttle_wait,
            )
        response = await self._post_login_form()
        back_on_form = urlsplit(str(response.url)).path.rstrip("/").endswith("/login")
        if response.status_code >= 400:
            # Akamai refusing the login POST (403) flags the connection:
            # pause every client's sign-in, not just this attempt's.
            self._throttle.note_refused(self._login_backoff)
            raise RoyalMailApiError(
                f"login returned HTTP {response.status_code}",
                status_code=response.status_code,
            )
        if not self._has_web_session() or back_on_form:
            if _rate_limited(response.text):
                wait = self._login_backoff
                self._login_retry_at = time.time() + wait
                self._login_backoff = min(wait * 2, LOGIN_BACKOFF_MAX)
                self._throttle.note_refused(wait)
                raise RoyalMailApiError(
                    "Royal Mail is temporarily refusing logins",
                    retry_after=wait,
                )
            raise RoyalMailAuthError("Royal Mail rejected the login")
        _LOGGER.debug("Signed in to royalmail.com")
        self._login_retry_at = 0.0
        self._login_backoff = LOGIN_BACKOFF
        await self._async_load_config(force=True)

    async def _async_ensure_token(self) -> str:
        if self._jwt and self._jwt_claims.get("exp", 0) - time.time() > (
            TOKEN_REFRESH_MARGIN
        ):
            return self._jwt
        if self._has_web_session():
            with suppress(_SessionExpired):
                return await self._mint_token()
            _LOGGER.debug("Saved royalmail.com session expired, logging in")
        await self._async_sign_in()
        try:
            return await self._mint_token()
        except _SessionExpired as err:
            raise RoyalMailApiError("signed in but could not get an API token") from err

    async def _post_login_form(self) -> Response:
        self._session.cookies.clear()
        self._jwt = None
        self._jwt_claims = {}
        page = await self._request("GET", LOGIN_URL, headers=_page_headers())
        if page.status_code != 200:
            raise RoyalMailApiError(f"login page returned HTTP {page.status_code}")
        form = next(
            (chunk for chunk in page.text.split("<form") if "user_login_form" in chunk),
            "",
        )
        if (match := _FORM_BUILD_ID.search(form)) is None:
            raise RoyalMailApiError("login form not found")
        return await self._request(
            "POST",
            LOGIN_URL,
            data={
                "name": self._email,
                "pass": self._password,
                "form_build_id": match.group(1),
                "form_id": "user_login_form",
                "op": "Log in",
            },
            headers={
                **_page_headers(),
                "Origin": WEB_URL,
                "Referer": LOGIN_URL,
            },
        )

    def _has_web_session(self) -> bool:
        return any(
            cookie.name.startswith("SSESS") for cookie in self._session.cookies.jar
        )

    async def _mint_token(self) -> str:
        config = await self._async_load_config()
        response = await self._request(
            "GET",
            WEB_URL + config.jwt_token_path,
            headers={
                "Accept": "application/json, text/plain, */*",
                "X-Requested-With": "XMLHttpRequest",
                "Referer": TRACK_PAGE_URL,
            },
        )
        if response.status_code != 200:
            raise _SessionExpired(
                f"token endpoint returned HTTP {response.status_code}"
            )
        try:
            token = json.loads(response.text)["jwt_token"]
            claims = _jwt_claims(token)
        except (ValueError, KeyError, TypeError) as err:
            raise _SessionExpired("token endpoint returned no token") from err
        if not claims.get("sub"):
            raise _SessionExpired("token has no user id")
        self._jwt = str(token)
        self._jwt_claims = claims
        return self._jwt

    async def _api(
        self,
        method: HttpMethod,
        url: Any,
        *,
        params: dict[str, str] | None = None,
        passthrough: tuple[int, ...] = (),
        retry_auth: bool = True,
        retry_config: bool = True,
    ) -> Response:
        token = await self._async_ensure_token()
        config = await self._async_load_config()
        headers = {
            "Accept": "application/json, text/plain, */*",
            "Origin": WEB_URL,
            "Referer": f"{WEB_URL}/",
            "x-ibm-client-id": config.client_id,
            "x-rmg-auth-token": f"Bearer {token}",
            "x-rmg-language": config.language,
        }
        response = await self._request(
            method,
            url(config),
            params=params,
            headers=headers,
            timeout=config.timeout,
        )
        status = response.status_code
        if status in passthrough or status < 400:
            return response

        body = response.text.lower()
        if status in (401, 403) and any(m in body for m in _CLIENT_ID_MARKERS):
            if retry_config:
                _LOGGER.debug("Web API rejected the client id, refreshing config")
                await self._async_load_config(force=True)
                return await self._api(
                    method,
                    url,
                    params=params,
                    passthrough=passthrough,
                    retry_auth=retry_auth,
                    retry_config=False,
                )
            raise RoyalMailApiError("Royal Mail rejected the published client id")
        if status == 401:
            if retry_auth:
                self._jwt = None
                self._jwt_claims = {}
                return await self._api(
                    method,
                    url,
                    params=params,
                    passthrough=passthrough,
                    retry_auth=False,
                    retry_config=retry_config,
                )
            raise RoyalMailApiError("Royal Mail rejected a freshly issued token")
        if status == 429:
            retry_after_header = response.headers.get("Retry-After")
            try:
                retry_after = float(retry_after_header) if retry_after_header else None
            except ValueError:
                retry_after = None
            raise RoyalMailApiError(
                "HTTP 429", status_code=429, retry_after=retry_after
            )
        raise RoyalMailApiError(
            f"HTTP {status}: {_error_message(response)}", status_code=status
        )

    async def _request(
        self,
        method: HttpMethod,
        url: str,
        *,
        headers: dict[str, str],
        params: dict[str, str] | None = None,
        data: dict[str, str] | None = None,
        timeout: float = WEB_TIMEOUT,
    ) -> Response:
        try:
            return await self._session.request(
                method,
                url,
                params=params,
                data=data,
                headers={"User-Agent": USER_AGENT, **headers},
                timeout=timeout,
            )
        except CurlError as err:
            raise RoyalMailApiError(f"error talking to Royal Mail: {err}") from err

    def _restore(self, state: dict[str, Any]) -> None:
        now = time.time()
        try:
            for cookie in state.get("cookies") or []:
                if cookie.get("expires") and cookie["expires"] < now:
                    continue
                self._session.cookies.set(
                    cookie["name"],
                    cookie["value"],
                    domain=cookie.get("domain") or "",
                    path=cookie.get("path") or "/",
                    secure=bool(cookie.get("secure")),
                )
            if config := state.get("config"):
                self._config = ApiConfig(**config)
                self._config_fetched = float(state.get("config_fetched") or 0)
            if token := state.get("jwt"):
                self._jwt_claims = _jwt_claims(token)
                self._jwt = token
            self._login_retry_at = float(state.get("login_retry_at") or 0)
            self._login_backoff = min(
                max(float(state.get("login_backoff") or 0), LOGIN_BACKOFF),
                LOGIN_BACKOFF_MAX,
            )
        except (KeyError, TypeError, ValueError, AttributeError) as err:
            _LOGGER.debug("Ignoring unusable saved Royal Mail session: %s", err)
            self._session.cookies.clear()
            self._jwt = None
            self._jwt_claims = {}
            self._config = None
            self._config_fetched = 0.0


def _merge_item(detail: dict[str, Any], item: dict[str, Any] | None) -> dict[str, Any]:
    """Merge a tracked-item entry with its summary, keeping both untouched."""
    summary = item.get("summary") if item else None
    if (
        item is None
        or str(item.get("status")) != "200"
        or not isinstance(summary, dict)
    ):
        summary = None
    return {
        "mailPieceId": str(detail["mailPieceId"]),
        "alias": detail.get("alias"),
        "lastAccessedTimestamp": detail.get("lastAccessedTimestamp"),
        "carrierShortName": item.get("carrierShortName") if item else None,
        "carrierFullName": item.get("carrierFullName") if item else None,
        "summary": summary,
        "greenCredentials": item.get("greenCredentials") if item else None,
        "preadvice": item.get("preadvice") if item else None,
    }


def _parse_config(response: Response) -> ApiConfig:
    """Turn the website's config response into :class:`ApiConfig`."""
    if response.status_code != 200:
        raise RoyalMailApiError(f"website config returned HTTP {response.status_code}")
    return ApiConfig.from_website(_json(response))


def _https_url(value: str) -> str:
    """Normalise a URL and refuse anything that is not HTTPS."""
    url = value.strip().rstrip("/")
    if urlsplit(url).scheme != "https":
        raise ValueError("insecure base URL")
    return url


def _page_message(text: str, limit: int = 200) -> str:
    """A page's visible text, tags and scripts stripped — for warnings only."""
    clean = re.sub(r"<script.*?</script>", " ", text or "", flags=re.DOTALL)
    clean = re.sub(r"<[^>]+>", " ", clean)
    clean = re.sub(r"\s+", " ", clean).strip()
    return clean[:limit]


def _form_by_id(text: str, form_id: str) -> str | None:
    """Return the ``<form>`` element whose hidden form_id is ``form_id``."""
    for start in (m.start() for m in re.finditer(r"<form", text)):
        end = text.find("</form>", start)
        form = text[start : end if end > 0 else start + 4000]
        if re.search(rf'name="form_id" value="{re.escape(form_id)}"', form):
            return form
    return None


def _password_form(text: str) -> str | None:
    """Return the ``<form>`` element that carries password inputs."""
    for start in (m.start() for m in re.finditer(r"<form", text)):
        end = text.find("</form>", start)
        form = text[start : end if end > 0 else start + 4000]
        if 'type="password"' in form:
            return form
    return None


def _form_fields(
    form: str, fill_password: str | None = None
) -> tuple[dict[str, str], str]:
    """A form's hidden-field values (plus its submit ``op``) and its action.

    With ``fill_password`` every password input gets that value, which covers
    both ``pass[pass1]``/``pass[pass2]`` pairs and single-field forms.
    """
    data: dict[str, str] = dict(
        re.findall(r'<input[^>]*name="([^"]+)"[^>]*value="([^"]*)"', form)
    )
    for name in re.findall(r'<input[^>]*name="([^"]+)"', form):
        data.setdefault(name, "")
    if fill_password is not None:
        for name in re.findall(r'<input[^>]*type="password"[^>]*name="([^"]+)"', form):
            data[name] = fill_password
        # some layouts pair password inputs without type markers
        for name in re.findall(
            r'name="((?:pass|password)[^"\]]*(?:\[[^\]]*\])?)"', form
        ):
            data[name] = fill_password
    op = re.search(r'name="op"[^>]*value="([^"]*)"', form)
    if op:
        data["op"] = op.group(1)
    action = re.search(r'action="([^"]*)"', form)
    return data, (action.group(1) if action else "")


def _page_headers() -> dict[str, str]:
    return {
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-GB,en;q=0.9",
    }


def _rate_limited(text: str) -> bool:
    lowered = text.lower()
    return any(marker in lowered for marker in _RATE_LIMIT_MARKERS)


def _json(response: Response) -> dict[str, Any]:
    try:
        payload = json.loads(response.text)
    except ValueError as err:
        raise RoyalMailApiError(
            "Royal Mail returned something that is not JSON"
        ) from err
    if not isinstance(payload, dict):
        raise RoyalMailApiError("Royal Mail returned an unexpected JSON shape")
    return payload


def _jwt_claims(token: Any) -> dict[str, Any]:
    """Decode a JWT payload without verifying it; only expiry and user are read."""
    if not isinstance(token, str) or token.count(".") != 2:
        raise ValueError("not a JWT")
    payload = token.split(".")[1]
    claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    if not isinstance(claims, dict):
        raise TypeError("JWT payload is not an object")
    return claims


def _error_message(response: Response) -> str:
    try:
        payload = json.loads(response.text)
    except ValueError:
        return response.text[:200]
    if isinstance(payload, dict):
        errors = payload.get("errors")
        if isinstance(errors, list) and errors and isinstance(errors[0], dict):
            for key in ("errorDescription", "errorCause", "errorCode"):
                if errors[0].get(key):
                    return str(errors[0][key])
        for key in ("moreInformation", "httpMessage", "message"):
            if payload.get(key):
                return str(payload[key])
    return response.text[:200]


def _text(value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("expected a non-empty string")
    return value.strip()

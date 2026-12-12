"""Walk the Azure AD B2C pages that follow the password round trip.

The policy may answer with a chain of pages before it hands out its
authorization code: a second factor *method choice*, the e-mail code page and,
for an account without a registered phone, an *add your mobile* page. The
functions here drive those steps on a
:class:`~hydroqc.hydro_api.client.HydroClient`.

They are module functions rather than client methods on purpose: the walking is
one cohesive unit, and ``client.py`` is already at the project's module size
limit. The client keeps the public login surface and the token handling; this
module only reads the pages and answers them.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from hydroqc.consts import LoginStatus
from hydroqc.error import HydroQcHTTPError
from hydroqc.hydro_api.mfa import (
    B2CPage,
    MFAChallenge,
    MFAKind,
    MFARequest,
    MFAStep,
    call_succeeded,
    classify_page,
    extract_auth_code,
    method_choice_request,
    payload_message,
    phone_skip_request,
)

if TYPE_CHECKING:
    from hydroqc.hydro_api.client import HydroClient

# Upper bound on the B2C steps walked after the password round trip. The policy
# inserts optional pages (method choice, phone registration) before the code
# page, and an unexpected answer must not turn into an endless loop.
MAX_LOGIN_STEPS = 8


async def advance_login(
    client: HydroClient,
    csrf_token: str,
    transid: str,
    *,
    api: str = "CombinedSigninAndSignup",
) -> LoginStatus:
    """Ask Azure AD B2C for the next step of the login flow.

    GET https://connexion.solutions.hydroquebec.com/<tenant>/
    B2C_1A_PRD_signup_signin/api/<api>/confirmed
    ?rememberMe=false&csrf_token=<csrf>&tx=<transId>&p=<policy>

    A single factor login answers ``302`` with the ``code`` attribute of the
    callback in the ``Location`` header. A policy asking for a second factor
    answers ``302`` to one of its pages (or ``200`` with that page): the pages
    of the branch are walked by :func:`open_login_step` until a one-time code
    page (reported as :attr:`LoginStatus.MFA_REQUIRED`) or the callback. ``api``
    is ``SelfAsserted`` when the call follows one of those pages.
    """
    url = (
        client._auth.auth_url.rsplit("/", 1)[0]
        + "/api/"
        + api
        + "/confirmed?csrf_token="
        + csrf_token
        + "&tx="
        + transid
        + "&p="
        + client._auth.policy
    )
    if api == "CombinedSigninAndSignup":
        url += "&rememberMe=false"
    headers = {
        "accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"
    }

    # The status is not enforced here: depending on its configuration the policy
    # answers a redirect to the callback, a redirect to a verification page, or
    # the verification page itself.
    res = await client.http_request(url, "get", headers=headers, status=None)

    if res.status in {301, 302, 303, 307, 308}:
        location = res.headers.get("Location", "")
        if code := extract_auth_code(location):
            # Extract the code attribute from the location header, which has
            # the following format:
            # msauth.com.hydroquebec.infos-pannes://
            # auth/?state=%257B...&code=(code value)
            return await client._exchange_code_for_token(code)

        if (challenge := MFAChallenge.from_redirect(location)) is None:
            client._logger.error(
                "Login error: unexpected redirect after the password step "
                "(%s). The login flow of Hydro-Quebec may have changed.",
                location,
            )
            return LoginStatus.FAILED
        return await open_login_step(client, challenge)

    page = B2CPage.from_html(await res.text())
    return await open_login_step(client, page=page, page_url=str(res.url))


async def open_login_step(
    client: HydroClient,
    challenge: MFAChallenge | None = None,
    page: B2CPage | None = None,
    *,
    page_url: str | None = None,
) -> LoginStatus:
    """Walk the B2C step that follows the password, up to the code page.

    The policy inserts two pages that are not verification-code pages: a second
    factor *method choice* and, for an account without a registered phone, an
    *add your mobile* page. Both are answered silently and the flow is followed
    until a real code page is reached (reported as
    :attr:`LoginStatus.MFA_REQUIRED`) or the callback hands out its code.
    """
    client._login_steps += 1
    if client._login_steps > MAX_LOGIN_STEPS:
        client._logger.error(
            "Login error: the login flow did not settle after %s steps, it may "
            "loop. The login flow of Hydro-Quebec may have changed.",
            MAX_LOGIN_STEPS,
        )
        return LoginStatus.FAILED

    target = page_url or (challenge.page_url if challenge is not None else "")
    # A redirect only carries the URL of the page: load it to get its csrf
    # token, transaction id and exact input names.
    if page is None and target.startswith("http"):
        try:
            res = await client.http_request(
                target,
                "get",
                headers={
                    "accept": (
                        "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"
                    )
                },
                status=None,
                allow_redirects=True,
            )
        except HydroQcHTTPError:
            client._logger.debug(
                "Could not load the B2C step page %s", target, exc_info=True
            )
        else:
            page = B2CPage.from_html(await res.text())
            target = str(res.url)

    if page is None or not page.fields:
        if challenge is not None and challenge.kind is not MFAKind.UNKNOWN:
            # An older policy redirects straight to a display control page whose
            # fields cannot be read: answer it as before.
            return await _report_challenge(client, challenge)
        # An unexpected step that does not even look like a form: report a
        # failure instead of asking the user for a code that was never sent.
        client._logger.error(
            "Login error: unexpected step after the password step (%s), "
            "neither an authorization code nor a verification form was "
            "found. The login flow of Hydro-Quebec may have changed.",
            target,
        )
        return LoginStatus.FAILED

    step = classify_page(page)
    if step is MFAStep.SMS_CODE:
        client._logger.error(
            "Login error: Hydro-Quebec asks for a code sent by text message "
            "(%s), which is not supported. The login flow of Hydro-Quebec may "
            "have changed.",
            target,
        )
        return LoginStatus.FAILED

    if step is MFAStep.METHOD_CHOICE:
        return await _answer_step(
            client,
            method_choice_request(target, page),
            page,
            "Login step: second factor method choice answered with email",
        )

    if step is MFAStep.PHONE_REGISTRATION:
        return await _answer_step(
            client,
            phone_skip_request(target, page),
            page,
            "Login step: mobile phone registration skipped",
        )

    if step is MFAStep.CODE:
        if (
            code_challenge := MFAChallenge.from_page(
                target, page, email=client.username
            )
        ) is not None:
            return await _report_challenge(client, code_challenge)

    client._logger.error(
        "Login error: unexpected step after the password step (%s). "
        "The login flow of Hydro-Quebec may have changed.",
        target,
    )
    return LoginStatus.FAILED


async def _answer_step(
    client: HydroClient, request: MFARequest, page: B2CPage, message: str
) -> LoginStatus:
    """Submit an intermediate B2C page, then ask for the next step."""
    if not await _submit_form(client, request):
        client._logger.error(
            "Login error: Hydro-Quebec refused the %s step (%s). The login "
            "flow of Hydro-Quebec may have changed.",
            request.label,
            request.url,
        )
        return LoginStatus.FAILED
    if page.csrf is None or page.trans_id is None:
        client._logger.error(
            "Login error: the %s page did not expose a csrf token or a "
            "transaction id, cannot continue the login",
            request.label,
        )
        return LoginStatus.FAILED
    client._logger.info(message)
    return await advance_login(
        client, page.csrf, page.trans_id, api=page.api or "SelfAsserted"
    )


async def _submit_form(client: HydroClient, request: MFARequest) -> bool:
    """Submit a form page of the flow, tolerating an HTML answer.

    ``POST`` bodies of the B2C form endpoints are either a JSON status, an empty
    body or the next HTML page. Only a non-empty JSON payload that reports a
    failure is an error.
    """
    try:
        res = await client.http_request(
            request.url,
            "post",
            headers=request.headers,
            data=request.data,
            status=None,
        )
    except HydroQcHTTPError:
        client._logger.debug(
            "Could not submit the B2C step (%s)", request.label, exc_info=True
        )
        return False

    payload = await client._json_or_empty(res)
    if payload and not call_succeeded(payload):
        client._logger.debug(
            "B2C step refused (%s): %s",
            request.label,
            payload_message(payload) or res.status,
        )
        return False
    return True


async def _report_challenge(
    client: HydroClient, challenge: MFAChallenge
) -> LoginStatus:
    """Record the verification step and ask for a one-time code."""
    challenge.email = challenge.email or client.username
    client._mfa_challenge = challenge
    client._logger.warning(
        "Login requires an e-mail verification code for %s (%s). The login "
        "is not complete until the code is submitted.",
        client.username,
        challenge.description,
    )
    if client._send_mfa_code:
        await client.request_mfa_code()
    return LoginStatus.MFA_REQUIRED

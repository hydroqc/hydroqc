"""Offline Azure AD B2C login flow, including the e-mail MFA branch."""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from typing import Any

import pytest

from hydroqc.consts import LoginStatus
from hydroqc.error import (
    HydroQcHTTPError,
    HydroQcMFAExpiredError,
    HydroQcMFAInvalidCodeError,
    HydroQcMFARequiredError,
)
from hydroqc.hydro_api.b2c_steps import MAX_LOGIN_STEPS
from hydroqc.hydro_api.mfa import MFAKind
from tests.unit.test_mfa import (
    CALLBACK_CODE,
    COMBINED_CONFIRMED_URL,
    METHOD_CHOICE_PAGE_HTML,
    MFA_PAGE_HTML,
    SELF_ASSERTED_CONFIRMED_URL,
    SELF_ASSERTED_URL,
    SEND_CODE_URL,
    SMS_PAGE_HTML,
    VERIFY_CODE_URL,
    FakeResponse,
    b2c_url,
    build_choice_login,
    build_client,
    build_mfa_login,
    build_plain_login,
)

MFA_PAGE = b2c_url(f"{COMBINED_CONFIRMED_URL}?tx=tx-1&p=B2C_1A_PRD_signup_signin")
SELF_ASSERTED_PAGE = b2c_url("SelfAsserted?tx=tx-1&p=B2C_1A_PRD_signup_signin")
DISPLAY_CONTROL_PAGE = b2c_url("DisplayControl?tx=tx-1&p=B2C_1A_PRD_signup_signin")

# An older policy redirects to a display control page whose ``SA_FIELDS`` cannot
# be read: only the settings are usable.
SETTINGS_ONLY_PAGE_HTML = """
<script>
SETTINGS = {"api":"SelfAsserted","csrf":"legacy-csrf","transId":"tx-1",
"hosts":{"tenant":"/32bf9b91-0a36-4385-b231-d9a8fa3b05ab/B2C_1A_PRD_signup_signin",
"policy":"B2C_1A_PRD_signup_signin"},"config":{}};
</script>
"""

# A page with readable fields, but none of them belongs to a known step.
UNKNOWN_STEP_PAGE_HTML = """
<script>
SETTINGS = {"api":"SelfAsserted","csrf":"other-csrf","transId":"tx-1",
"hosts":{"tenant":"/32bf9b91-0a36-4385-b231-d9a8fa3b05ab/B2C_1A_PRD_signup_signin",
"policy":"B2C_1A_PRD_signup_signin"},"config":{}};
SA_FIELDS = {"AttributeFields":[{"ID":"givenName","UX_INPUT_TYPE":"TextBox"}]};
</script>
"""


def _fail(_kwargs: dict[str, Any]) -> FakeResponse:
    """Answer a scripted call with an HTTP error."""
    raise HydroQcHTTPError("boom", 500)


@pytest.mark.asyncio(loop_scope="module")
async def test_login_without_mfa() -> None:
    """A single factor login is still SUCCESS and stores the tokens."""
    transport = build_plain_login()
    client = build_client(transport)

    assert await client.login() is LoginStatus.SUCCESS
    assert bool(await client.login()) is True
    assert client.access_token == "access-1"
    assert client.refresh_token == "refresh-1"
    assert client.mfa_required is False
    assert transport.called("oauth2/v2.0/token")

    await client.close_session()


@pytest.mark.asyncio(loop_scope="module")
async def test_login_reports_mfa_for_a_code_step() -> None:
    """The verification page answered directly is recognised, not a failure."""
    transport = build_mfa_login()
    client = build_client(transport)

    assert await client.login() is LoginStatus.MFA_REQUIRED
    assert client.mfa_required is True
    challenge = client._mfa_challenge
    assert challenge is not None
    assert challenge.kind is MFAKind.SELF_ASSERTED
    assert challenge.control_id == "readOnlyEmailVerificationControl"
    assert challenge.email_field == "readOnlyEmail"
    assert challenge.code_field == "VerificationCode"
    # Logging in asks for the code on its own.
    assert transport.called(SEND_CODE_URL)
    assert transport.sent(SEND_CODE_URL) == {"readOnlyEmail": ["me@example.com"]}

    await client.close_session()


@pytest.mark.asyncio(loop_scope="module")
async def test_login_can_skip_requesting_the_code() -> None:
    """A background caller can stop at the code step without sending an e-mail."""
    transport = build_mfa_login()
    client = build_client(transport)

    assert await client.login(send_mfa_code=False) is LoginStatus.MFA_REQUIRED
    assert client._mfa_challenge is not None
    assert not transport.called(SEND_CODE_URL)

    # The caller that actually asks the user for the code sends it explicitly.
    assert await client.request_mfa_code() is True
    assert transport.called(SEND_CODE_URL)

    await client.close_session()


@pytest.mark.asyncio(loop_scope="module")
async def test_login_reports_mfa_from_a_redirect() -> None:
    """A redirect to the verification page is also recognised."""
    transport = build_mfa_login(page_location=SELF_ASSERTED_PAGE)
    client = build_client(transport)

    assert await client.login() is LoginStatus.MFA_REQUIRED
    assert client._mfa_challenge is not None
    assert client._mfa_challenge.control_id == "readOnlyEmailVerificationControl"

    await client.close_session()


@pytest.mark.asyncio(loop_scope="module")
async def test_login_walks_the_method_choice_page() -> None:
    """The method choice is answered with e-mail before the code page is shown."""
    transport = build_choice_login()
    client = build_client(transport)

    assert await client.login() is LoginStatus.MFA_REQUIRED
    assert client.mfa_required is True
    challenge = client._mfa_challenge
    assert challenge is not None
    assert challenge.code_field == "VerificationCode"
    assert challenge.email_field == "readOnlyEmail"

    bodies = transport.posts("/SelfAsserted?tx=")
    assert bodies[1] == {
        "readOnlyEmail": ["me@example.com"],
        "strongAuthenticationPhoneNumber": ["+1 514 555 0100"],
        "mfaMethod": ["email"],
        "request_type": ["RESPONSE"],
    }
    form_calls = [
        call
        for call in transport.calls
        if call[0] == "post" and "/SelfAsserted?tx=" in call[1]
    ]
    assert form_calls[1][1] == SELF_ASSERTED_PAGE
    assert form_calls[1][2]["headers"]["x-csrf-token"] == "choice-csrf"
    assert form_calls[1][2]["headers"]["content-type"].startswith(
        "application/x-www-form-urlencoded"
    )
    # The code is still requested by the display control, with the page's own
    # read-only address, and the choice call did not send a code.
    assert transport.called(SEND_CODE_URL)
    assert transport.sent(SEND_CODE_URL) == {"readOnlyEmail": ["me@example.com"]}
    assert "VerificationCode" not in bodies[1]

    await client.close_session()


@pytest.mark.asyncio(loop_scope="module")
async def test_login_stops_on_an_sms_code_page() -> None:
    """A text message code page is an unexpected step, not an e-mail code step."""
    transport = build_plain_login()
    transport.routes[2] = (
        "get",
        COMBINED_CONFIRMED_URL,
        FakeResponse(text=SMS_PAGE_HTML),
    )
    client = build_client(transport)

    assert await client.login() is LoginStatus.FAILED
    assert client.mfa_required is False
    assert not transport.called(SEND_CODE_URL)

    await client.close_session()


@pytest.mark.asyncio(loop_scope="module")
async def test_a_looping_choice_page_is_bounded() -> None:
    """A flow that keeps returning the choice page fails instead of looping."""
    transport = build_plain_login()
    transport.routes[2] = (
        "get",
        COMBINED_CONFIRMED_URL,
        FakeResponse(text=METHOD_CHOICE_PAGE_HTML),
    )
    transport.add(
        "get",
        SELF_ASSERTED_CONFIRMED_URL,
        FakeResponse(text=METHOD_CHOICE_PAGE_HTML),
    )
    client = build_client(transport)

    assert await client.login() is LoginStatus.FAILED
    # One POST for the password, then at most MAX_LOGIN_STEPS choice answers.
    assert len(transport.posts("/SelfAsserted?tx=")) == MAX_LOGIN_STEPS + 1

    await client.close_session()


@pytest.mark.asyncio(loop_scope="module")
async def test_login_unexpected_redirect_fails() -> None:
    """A redirect that carries neither a code nor a verification page fails."""
    transport = build_plain_login()
    transport.routes[2] = (
        "get",
        COMBINED_CONFIRMED_URL,
        FakeResponse(status=302, headers={"Location": b2c_url("NewStep?tx=tx-1")}),
    )
    transport.add("get", "NewStep", FakeResponse(text="<html>maintenance</html>"))
    client = build_client(transport)

    assert await client.login() is LoginStatus.FAILED
    assert client.mfa_required is False

    await client.close_session()


@pytest.mark.asyncio(loop_scope="module")
async def test_login_page_with_control_reports_mfa() -> None:
    """A redirect whose page holds a verification control is an MFA step."""
    transport = build_plain_login()
    transport.routes[2] = (
        "get",
        COMBINED_CONFIRMED_URL,
        FakeResponse(status=302, headers={"Location": b2c_url("NewStep?tx=tx-1")}),
    )
    transport.add("get", "NewStep", FakeResponse(text=MFA_PAGE_HTML))
    transport.add("post", SEND_CODE_URL, FakeResponse(text='{"status":"200"}'))
    client = build_client(transport)

    assert await client.login() is LoginStatus.MFA_REQUIRED
    assert client.mfa_required is True

    await client.close_session()


@pytest.mark.asyncio(loop_scope="module")
async def test_login_redirect_outside_hydro_fails() -> None:
    """A redirect to a foreign host is not a verification step."""
    transport = build_plain_login()
    transport.routes[2] = (
        "get",
        COMBINED_CONFIRMED_URL,
        FakeResponse(status=302, headers={"Location": "https://example.com/step"}),
    )
    client = build_client(transport)

    assert await client.login() is LoginStatus.FAILED
    assert client.mfa_required is False

    await client.close_session()


@pytest.mark.asyncio(loop_scope="module")
async def test_login_unknown_page_fails_cleanly() -> None:
    """A 200 page that is neither a callback nor a code prompt fails."""
    transport = build_plain_login()
    transport.routes[2] = (
        "get",
        COMBINED_CONFIRMED_URL,
        FakeResponse(text="<html>maintenance</html>"),
    )
    client = build_client(transport)

    assert await client.login() is LoginStatus.FAILED

    await client.close_session()


@pytest.mark.asyncio(loop_scope="module")
async def test_unreadable_step_page_asks_for_code() -> None:
    """A step page that cannot be fetched is answered from the redirect."""
    transport = build_plain_login()
    transport.routes[2] = (
        "get",
        COMBINED_CONFIRMED_URL,
        FakeResponse(status=302, headers={"Location": SELF_ASSERTED_PAGE}),
    )
    transport.add("get", SELF_ASSERTED_URL, _fail)
    transport.add(
        "post",
        "api/DisplayControl/SendCode",
        FakeResponse(text='{"status":"200"}'),
    )
    client = build_client(transport)

    assert await client.login() is LoginStatus.MFA_REQUIRED
    assert client.mfa_required is True
    challenge = client._mfa_challenge
    assert challenge is not None
    assert challenge.kind is MFAKind.SELF_ASSERTED
    assert challenge.control_id is None
    # The challenge comes from the redirect alone, and the code is requested
    # against the address the login used.
    send_calls = [
        call
        for call in transport.calls
        if call[0] == "post" and "api/DisplayControl/SendCode" in call[1]
    ]
    assert len(send_calls) == 1
    assert json.loads(send_calls[0][2]["data"]) == {"email": "me@example.com"}
    assert not transport.called(VERIFY_CODE_URL)
    assert not transport.called("oauth2/v2.0/token")

    await client.close_session()


@pytest.mark.asyncio(loop_scope="module")
async def test_legacy_redirect_page_asks_for_code() -> None:
    """A display-control page without readable fields still asks a code."""
    transport = build_plain_login()
    transport.routes[2] = (
        "get",
        COMBINED_CONFIRMED_URL,
        FakeResponse(status=302, headers={"Location": DISPLAY_CONTROL_PAGE}),
    )
    transport.add(
        "get", "DisplayControl?tx=", FakeResponse(text=SETTINGS_ONLY_PAGE_HTML)
    )
    transport.add(
        "post",
        "api/DisplayControl/SendCode",
        FakeResponse(text='{"status":"200"}'),
    )
    client = build_client(transport)

    assert await client.login() is LoginStatus.MFA_REQUIRED
    assert client.mfa_required is True
    challenge = client._mfa_challenge
    assert challenge is not None
    assert challenge.kind is MFAKind.DISPLAY_CONTROL
    assert challenge.page_url == DISPLAY_CONTROL_PAGE
    assert challenge.control_id is None
    assert transport.called("api/DisplayControl/SendCode")

    await client.close_session()


@pytest.mark.asyncio(loop_scope="module")
async def test_unexpected_step_page_fails() -> None:
    """A parsed page that matches no known step fails without a code request."""
    transport = build_plain_login()
    transport.routes[2] = (
        "get",
        COMBINED_CONFIRMED_URL,
        FakeResponse(text=UNKNOWN_STEP_PAGE_HTML),
    )
    client = build_client(transport)

    assert await client.login() is LoginStatus.FAILED
    assert client.mfa_required is False
    assert not transport.called(SEND_CODE_URL)
    assert not transport.called("DisplayControl/SendCode")
    # Only the password was posted: the unexpected page was not answered.
    assert len(transport.posts(SELF_ASSERTED_URL)) == 1
    assert not transport.called("oauth2/v2.0/token")

    await client.close_session()


@pytest.mark.asyncio(loop_scope="module")
async def test_choice_refusal_fails() -> None:
    """A refused method choice stops the login before the code page."""
    transport = build_plain_login()
    transport.routes[1] = (
        "post",
        SELF_ASSERTED_URL,
        [FakeResponse(text='{"status":"200"}'), FakeResponse(text='{"status":"400"}')],
    )
    transport.routes[2] = (
        "get",
        COMBINED_CONFIRMED_URL,
        FakeResponse(text=METHOD_CHOICE_PAGE_HTML),
    )
    client = build_client(transport)

    assert await client.login() is LoginStatus.FAILED
    assert client.mfa_required is False
    assert len(transport.posts(SELF_ASSERTED_URL)) == 2
    assert not transport.called(SEND_CODE_URL)
    # A refusal is not followed by the confirmed call of the next step.
    assert (
        len(
            [
                call
                for call in transport.calls
                if call[0] == "get" and COMBINED_CONFIRMED_URL in call[1]
            ]
        )
        == 1
    )
    assert not transport.called("oauth2/v2.0/token")

    await client.close_session()


@pytest.mark.asyncio(loop_scope="module")
async def test_choice_without_csrf_fails() -> None:
    """A choice page without csrf or transaction id cannot be continued."""
    page_html = METHOD_CHOICE_PAGE_HTML.replace('"csrf":"choice-csrf",', "")
    transport = build_plain_login()
    transport.routes[2] = (
        "get",
        COMBINED_CONFIRMED_URL,
        FakeResponse(text=page_html),
    )
    client = build_client(transport)

    assert await client.login() is LoginStatus.FAILED
    assert client.mfa_required is False
    bodies = transport.posts(SELF_ASSERTED_URL)
    # The answer was still submitted, then the missing state stopped the walk.
    assert len(bodies) == 2
    assert bodies[1]["mfaMethod"] == ["email"]
    assert (
        len(
            [
                call
                for call in transport.calls
                if call[0] == "get" and COMBINED_CONFIRMED_URL in call[1]
            ]
        )
        == 1
    )
    assert not transport.called(SEND_CODE_URL)

    await client.close_session()


@pytest.mark.asyncio(loop_scope="module")
async def test_choice_submission_error_fails() -> None:
    """An HTTP error while answering the choice page fails the login."""
    answers = 0

    def answer_then_fail(_kwargs: dict[str, Any]) -> FakeResponse:
        """Answer the password POST, then fail the choice POST."""
        nonlocal answers
        answers += 1
        if answers == 1:
            return FakeResponse(text='{"status":"200"}')
        raise HydroQcHTTPError("boom", 500)

    transport = build_plain_login()
    transport.routes[1] = ("post", SELF_ASSERTED_URL, answer_then_fail)
    transport.routes[2] = (
        "get",
        COMBINED_CONFIRMED_URL,
        FakeResponse(text=METHOD_CHOICE_PAGE_HTML),
    )
    client = build_client(transport)

    assert await client.login() is LoginStatus.FAILED
    assert client.mfa_required is False
    assert len(transport.posts(SELF_ASSERTED_URL)) == 2
    assert not transport.called(SEND_CODE_URL)
    assert not transport.called("oauth2/v2.0/token")

    await client.close_session()


@pytest.mark.asyncio(loop_scope="module")
async def test_login_missing_transaction_fails() -> None:
    """A sign-in page without settings reports a failure."""
    transport = build_plain_login()
    transport.routes[0] = (
        "get",
        "oauth2/v2.0/authorize",
        FakeResponse(text="<html></html>"),
    )
    client = build_client(transport)

    assert await client.login() is LoginStatus.FAILED

    await client.close_session()


@pytest.mark.asyncio(loop_scope="module")
async def test_submit_mfa_code_completes_the_login() -> None:
    """A submitted code is verified, the form is confirmed and tokens follow."""
    transport = build_mfa_login()
    client = build_client(transport)

    assert await client.login() is LoginStatus.MFA_REQUIRED
    assert await client.submit_mfa_code("123456") is LoginStatus.SUCCESS
    assert client.access_token == "access-1"
    assert client.mfa_required is False

    assert transport.sent(VERIFY_CODE_URL) == {
        "readOnlyEmail": ["me@example.com"],
        "VerificationCode": ["123456"],
    }
    assert transport.sent("/SelfAsserted?tx=") == {
        "readOnlyEmail": ["me@example.com"],
        "VerificationCode": ["123456"],
        "request_type": ["RESPONSE"],
    }
    assert transport.called(SELF_ASSERTED_CONFIRMED_URL)
    assert transport.called("oauth2/v2.0/token")

    await client.close_session()


@pytest.mark.asyncio(loop_scope="module")
async def test_submit_mfa_code_skips_the_phone_page() -> None:
    """After the code, the add-phone page is skipped and the tokens follow."""
    transport = build_choice_login()
    client = build_client(transport)

    assert await client.login() is LoginStatus.MFA_REQUIRED
    assert await client.submit_mfa_code("123456") is LoginStatus.SUCCESS
    assert client.access_token == "access-1"
    assert client.refresh_token == "refresh-1"
    assert client.mfa_required is False

    bodies = transport.posts("/SelfAsserted?tx=")
    assert bodies[2] == {
        "readOnlyEmail": ["me@example.com"],
        "VerificationCode": ["123456"],
        "request_type": ["RESPONSE"],
    }
    assert bodies[-1] == {
        "phoneCountryCode": ["CA"],
        "phoneNumberInput": ["0000000000"],
        "smsSendAction": ["skip"],
        "request_type": ["RESPONSE"],
    }
    form_calls = [
        call
        for call in transport.calls
        if call[0] == "post" and "/SelfAsserted?tx=" in call[1]
    ]
    assert form_calls[-1][1] == SELF_ASSERTED_PAGE
    assert form_calls[-1][2]["headers"]["x-csrf-token"] == "phone-csrf"
    assert transport.called("oauth2/v2.0/token")

    await client.close_session()


@pytest.mark.asyncio(loop_scope="module")
async def test_submit_code_after_redirected_page() -> None:
    """The code page can be reached by a redirect before the same walk happens."""
    transport = build_choice_login(code_location=SELF_ASSERTED_PAGE)
    client = build_client(transport)

    assert await client.login() is LoginStatus.MFA_REQUIRED
    assert await client.submit_mfa_code("123456") is LoginStatus.SUCCESS
    assert client.access_token == "access-1"
    assert transport.posts("/SelfAsserted?tx=")[-1]["smsSendAction"] == ["skip"]
    assert transport.called("oauth2/v2.0/token")

    await client.close_session()


@pytest.mark.asyncio(loop_scope="module")
async def test_login_walks_choice_without_code() -> None:
    """A background login still answers the choice page, silently."""
    transport = build_choice_login()
    client = build_client(transport)

    assert await client.login(send_mfa_code=False) is LoginStatus.MFA_REQUIRED
    assert transport.posts("/SelfAsserted?tx=")[1]["mfaMethod"] == ["email"]
    assert not transport.called(SEND_CODE_URL)

    assert await client.submit_mfa_code("123456") is LoginStatus.SUCCESS
    assert client.mfa_required is False

    await client.close_session()


@pytest.mark.asyncio(loop_scope="module")
async def test_submit_mfa_code_after_a_refusal() -> None:
    """A refused code keeps the step alive so another code can be tried."""
    transport = build_mfa_login()
    client = build_client(transport)

    assert await client.login() is LoginStatus.MFA_REQUIRED
    transport.routes.insert(
        0,
        (
            "post",
            VERIFY_CODE_URL,
            FakeResponse(text='{"status":"400","message":"bad code"}'),
        ),
    )
    with pytest.raises(HydroQcMFAInvalidCodeError):
        await client.submit_mfa_code("000000")
    assert client.mfa_required is True

    transport.routes.pop(0)
    assert await client.submit_mfa_code("123456") is LoginStatus.SUCCESS

    await client.close_session()


@pytest.mark.asyncio(loop_scope="module")
async def test_submit_mfa_code_reports_expiry() -> None:
    """An expired transaction asks for a fresh login."""
    transport = build_mfa_login()
    client = build_client(transport)

    assert await client.login() is LoginStatus.MFA_REQUIRED
    transport.routes.insert(
        0,
        (
            "post",
            VERIFY_CODE_URL,
            FakeResponse(
                text='{"status":"400","message":"The transaction has expired"}'
            ),
        ),
    )
    with pytest.raises(HydroQcMFAExpiredError):
        await client.submit_mfa_code("123456")
    assert client.mfa_required is False

    await client.close_session()


@pytest.mark.asyncio(loop_scope="module")
async def test_submit_mfa_code_without_challenge() -> None:
    """Submitting a code without a pending step is an error, not a login."""
    client = build_client(build_plain_login())

    with pytest.raises(HydroQcMFAExpiredError):
        await client.submit_mfa_code("123456")

    await client.close_session()


@pytest.mark.asyncio(loop_scope="module")
async def test_submit_empty_mfa_code_is_refused() -> None:
    """An empty code never reaches the portal."""
    transport = build_mfa_login()
    client = build_client(transport)

    assert await client.login() is LoginStatus.MFA_REQUIRED
    with pytest.raises(HydroQcMFAInvalidCodeError):
        await client.submit_mfa_code("   ")
    assert not transport.called(VERIFY_CODE_URL)

    await client.close_session()


@pytest.mark.asyncio(loop_scope="module")
async def test_expired_session_reports_mfa_required() -> None:
    """A silent re-login that hits the code step cannot be done in background."""
    transport = build_mfa_login()
    client = build_client(transport)
    client.refresh_token_expiry = datetime.now() - timedelta(minutes=1)

    with pytest.raises(HydroQcMFARequiredError):
        await client._get_access_token()
    # Nobody is there to read a code: the portal must not be asked to send one.
    assert not transport.called(SEND_CODE_URL)

    await client.close_session()


@pytest.mark.asyncio(loop_scope="module")
async def test_expired_session_replays_the_sso() -> None:
    """An expired refresh token still reuses the single sign-on cookie."""
    transport = build_plain_login()
    transport.routes.insert(
        0,
        (
            "get",
            "oauth2/v2.0/authorize",
            FakeResponse(status=302, headers={"Location": CALLBACK_CODE}),
        ),
    )
    client = build_client(transport)
    client.refresh_token_expiry = datetime.now() - timedelta(minutes=1)

    assert await client._get_access_token() == "access-1"
    assert not transport.called("SelfAsserted")

    await client.close_session()


@pytest.mark.asyncio(loop_scope="module")
async def test_silent_login_replays_the_session() -> None:
    """The stored cookies get an authorization code without interaction."""
    transport = build_plain_login()
    transport.routes.insert(
        0,
        (
            "get",
            "oauth2/v2.0/authorize",
            FakeResponse(status=302, headers={"Location": CALLBACK_CODE}),
        ),
    )
    client = build_client(transport)

    assert await client.try_silent_login() is LoginStatus.SUCCESS
    assert client.access_token == "access-1"

    await client.close_session()


@pytest.mark.asyncio(loop_scope="module")
async def test_silent_login_falls_back_cleanly() -> None:
    """An unusable stored session reports FAILED so the caller can prompt."""
    transport = build_plain_login()
    transport.routes.insert(
        0,
        (
            "get",
            "oauth2/v2.0/authorize",
            FakeResponse(
                status=302,
                headers={
                    "Location": "https://session.hydroquebec.com/oauth2/callback"
                    "?error=login_required"
                },
            ),
        ),
    )
    client = build_client(transport)

    assert await client.try_silent_login() is LoginStatus.FAILED

    await client.close_session()


@pytest.mark.asyncio(loop_scope="module")
async def test_silent_login_ignores_http_errors() -> None:
    """An HTTP failure during a silent attempt reports FAILED instead of raising."""

    def fail(_kwargs: dict[str, Any]) -> FakeResponse:
        raise HydroQcHTTPError("boom", 500)

    transport = build_plain_login()
    transport.routes.insert(0, ("get", "oauth2/v2.0/authorize", fail))
    client = build_client(transport)

    assert await client.try_silent_login() is LoginStatus.FAILED

    await client.close_session()


def test_token_payload_without_lifetime() -> None:
    """A token answer without a refresh lifetime does not break the client."""
    client = build_client(build_plain_login())
    payload: dict[str, Any] = {
        "access_token": "access-2",
        "expires_in": "3600",
        "refresh_token": "refresh-2",
        "id_token": "id-2",
    }
    client._store_tokens(payload)
    assert client.access_token == "access-2"
    assert client.refresh_token == "refresh-2"
    assert client.refresh_token_expiry == client.access_token_expiry

"""Booking HTTP protocol; all requests intercepted, no live Medicover access."""

import asyncio
import base64
import copy
import json
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from pytest_homeassistant.test_util.aiohttp import AiohttpClientMockResponse
from yarl import URL

from custom_components.medi_assistant.api import MedicoverAuth, MedicoverClient
from custom_components.medi_assistant.const import MEDICOVER_API_URL
from custom_components.medi_assistant.exceptions import BookingError

BOOK_URL = f"{MEDICOVER_API_URL}/appointments/api/v2/search-appointments/book-appointment"
PRICE_URL = f"{MEDICOVER_API_URL}/payment-gateway/api/v2/visit-prices"


@pytest.fixture
async def booking_http(aioclient_mock):
    claims = (
        base64.urlsafe_b64encode(json.dumps({"role": "FullAccess"}).encode()).decode().rstrip("=")
    )
    async with aioclient_mock.create_session(asyncio.get_running_loop()) as session:
        auth = MedicoverAuth(session, device_id="synthetic-device", device_ua="SyntheticUA")
        auth.load_tokens(
            {
                "access_token": f"synthetic.{claims}.signature",
                "refresh_token": "synthetic-refresh",
                "expires_at": 9999999999,
            }
        )
        auth._oidc_config = {"token_endpoint": "https://example.test/token"}
        yield MedicoverClient(auth, session)


@pytest.fixture
def slot():
    return json.loads((Path(__file__).parent / "fixtures/booking_slot.json").read_text())


async def test_booking_payload_and_confirmed_response(aioclient_mock, booking_http):
    aioclient_mock.post(BOOK_URL, json={"appointmentId": 123})
    await booking_http.async_book_appointment("synthetic-handle")
    assert aioclient_mock.call_count == 1
    assert aioclient_mock.mock_calls[0][:2] == ("POST", URL(BOOK_URL))
    assert aioclient_mock.mock_calls[0][2] == {
        "bookingString": "synthetic-handle",
        "metadata": {"appointmentSource": "Direct"},
    }


@pytest.mark.parametrize(
    "status,title,code",
    [
        (409, "SLOT_NO_LONGER_AVAILABLE", "unavailable"),
        (400, "error.dayLimitReached", "limit_reached"),
        (400, "error.startTimeBiggerEndTime", "conflict"),
        (429, "unused", "rate_limit"),
        (403, "private-data-must-not-leak", "rejected"),
        (500, "private-data-must-not-leak", "unknown"),
    ],
)
async def test_booking_errors_sanitized_and_not_retried(
    aioclient_mock, booking_http, status, title, code, caplog
):
    aioclient_mock.post(BOOK_URL, status=status, json={"title": title})
    with pytest.raises(BookingError) as error:
        await booking_http.async_book_appointment("synthetic-handle")
    assert error.value.code == code
    assert aioclient_mock.call_count == 1
    assert "private-data-must-not-leak" not in str(error.value) + caplog.text


async def test_401_refreshes_before_one_retry(aioclient_mock, booking_http):
    responses = AsyncMock(
        side_effect=[
            AiohttpClientMockResponse("POST", URL(BOOK_URL), status=401),
            AiohttpClientMockResponse("POST", URL(BOOK_URL), json={"appointmentId": 123}),
        ]
    )
    aioclient_mock.post(BOOK_URL, side_effect=responses)
    aioclient_mock.post(
        "https://example.test/token",
        json={
            "access_token": "synthetic-new",
            "refresh_token": "synthetic-new-refresh",
            "expires_in": 180,
        },
    )
    await booking_http.async_book_appointment("synthetic-handle")
    assert [(method, str(url)) for method, url, *_ in aioclient_mock.mock_calls] == [
        ("POST", BOOK_URL),
        ("POST", "https://example.test/token"),
        ("POST", BOOK_URL),
    ]


@pytest.mark.parametrize("payload", [{}, {"status": "Error"}, []])
async def test_200_without_confirmation_is_unknown(aioclient_mock, booking_http, payload):
    aioclient_mock.post(BOOK_URL, json=payload)
    with pytest.raises(BookingError, match="unknown"):
        await booking_http.async_book_appointment("synthetic-handle")


@pytest.mark.parametrize(
    "price,code",
    [
        ([{"paymentAvailable": True, "status": "Paid"}], "payment_required"),
        ([{"paymentAvailable": False, "status": "Error"}], "preflight_failed"),
        ([], "preflight_failed"),
    ],
)
async def test_price_blocks_booking(aioclient_mock, booking_http, slot, price, code):
    aioclient_mock.post(PRICE_URL, json=price)
    with pytest.raises(BookingError, match=code):
        await booking_http.async_check_booking(slot)
    assert all(str(url) != BOOK_URL for _, url, *_ in aioclient_mock.mock_calls)


@pytest.mark.parametrize("confirmation", [False, True])
async def test_preflight_with_real_http_criteria(
    aioclient_mock, booking_http, slot, confirmation, freezer
):
    from urllib.parse import urlencode

    freezer.move_to("2026-10-15")

    params = {
        "clinicId": "11",
        "specialtyId": "10",
        "doctorId": "22",
        "date": slot["appointmentDate"],
        "isChild": "false",
        "patientAge": "26",
        "gender": "M",
        "userRole": "FullAccess",
        "visitType": "Center",
        "isOverbooking": "false",
        "hasPreparation": "false",
    }
    aioclient_mock.post(PRICE_URL, json=[{"paymentAvailable": False, "status": "Free"}])
    aioclient_mock.get(
        f"{MEDICOVER_API_URL}/personal-data/api/personal",
        json={"birthDate": "2000-01-01", "gender": "M"},
    )
    aioclient_mock.get(
        f"{MEDICOVER_API_URL}/appointments/api/v2/appointment-preparation?DoctorId=22&SpecialtyId=10",
        json={"text": None},
    )
    for context in (
        "regulations-visit-confirm",
        "checkbox-visit-confirm",
        "overbooking-visit-confirm",
    ):
        aioclient_mock.get(
            f"{MEDICOVER_API_URL}/information-dispatcher/api/v2/message-groups/messages-for-context/{context}?{urlencode(params)}",
            json=[{"text": "Syntetyczne potwierdzenie"}] if confirmation else [],
        )
    if confirmation:
        with pytest.raises(BookingError, match="confirmation_required"):
            await booking_http.async_check_booking(slot)
    else:
        await booking_http.async_check_booking(slot)


@pytest.mark.parametrize(
    "change",
    [{"visitType": "Phone"}, {"isOverbooking": True}, {"serviceId": "procedure"}],
)
async def test_unsupported_slot_never_calls_api(aioclient_mock, booking_http, slot, change):
    with pytest.raises(BookingError, match="unsupported"):
        await booking_http.async_check_booking(copy.deepcopy(slot) | change)
    assert aioclient_mock.call_count == 0


async def test_planned_appointments_pagination(aioclient_mock, booking_http):
    from urllib.parse import urlencode

    base = f"{MEDICOVER_API_URL}/appointments/api/person-appointments/appointments"
    for page in (1, 2):
        url = base + "?" + urlencode({"AppointmentState": "Planned", "Page": page, "PageSize": 100})
        aioclient_mock.get(url, json={"count": 2, "items": [{"id": f"synthetic-{page}"}]})
    assert len(await booking_http.async_get_planned_appointments()) == 2


@pytest.mark.parametrize(
    "status,payload,expected",
    [
        (200, {"status": "Success"}, None),
        (200, {"status": "Error"}, "unknown"),
        (500, {}, "unknown"),
        (403, {}, "rejected"),
    ],
)
async def test_cancel_protocol_no_ambiguous_retry(
    aioclient_mock, booking_http, status, payload, expected
):
    url = f"{MEDICOVER_API_URL}/appointments/api/person-appointments/appointments/synthetic%2Fid"
    aioclient_mock.delete(url, status=status, json=payload)
    if expected:
        with pytest.raises(BookingError, match=expected):
            await booking_http.async_cancel_appointment("synthetic/id")
    else:
        await booking_http.async_cancel_appointment("synthetic/id")
    assert aioclient_mock.call_count == 1


@pytest.mark.parametrize(
    "payload", [{}, {"count": 1, "items": [None]}, {"count": 1, "items": []}, {"items": []}]
)
async def test_invalid_planned_response(aioclient_mock, booking_http, payload):
    from custom_components.medi_assistant.exceptions import ApiError

    url = f"{MEDICOVER_API_URL}/appointments/api/person-appointments/appointments?AppointmentState=Planned&Page=1&PageSize=100"
    aioclient_mock.get(url, json=payload)
    with pytest.raises(ApiError):
        await booking_http.async_get_planned_appointments()

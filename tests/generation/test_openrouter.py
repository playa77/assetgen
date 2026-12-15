"""OpenRouter provider: transport contract, catalog, generation, and errors."""

from __future__ import annotations

import base64
import urllib.error
import urllib.request
from decimal import Decimal

import pytest

from assetgen import __version__
from assetgen.domain.errors import ValidationFailed
from assetgen.generation import (
    ImageProvider,
    ModelInfo,
    ProviderImage,
    ProviderRequest,
    ProviderResult,
)
from assetgen.generation.errors import (
    ProviderRefusal,
    ProviderResponseError,
    ProviderTransportError,
)
from assetgen.generation.http import HttpRequest, HttpResponse
from assetgen.generation.openrouter import (
    CATALOG_TIMEOUT_S,
    GENERATION_TIMEOUT_S,
    MAX_HTTP_ATTEMPTS,
    OpenRouterProvider,
    _backoff_delay,
)
from fake_transport import ScriptedTransport, json_response, raw_response

API_KEY = "sk-or-v1-test-secret-key-do-not-leak"
USER_AGENT = f"AssetGen/{__version__}"
PNG = b"\x89PNG\r\n\x1a\n" + b"\x01" * 24
JPEG = b"\xff\xd8\xff\xe0" + b"\x02" * 24
WEBP = b"RIFF\x24\x00\x00\x00WEBPVP8 " + b"\x03" * 16
REFERENCE_DATA_URL = "data:image/png;base64," + base64.b64encode(PNG).decode("ascii")
REFERENCE_HTTP_URL = "https://reference.invalid/ref.png"


@pytest.fixture(autouse=True)
def _forbid_real_network(monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError("real network calls are forbidden in tests")

    monkeypatch.setattr(urllib.request, "urlopen", forbidden)


class FakeClock:
    def __init__(self, start: float = 100.0):
        self.current = start
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self.current

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.current += seconds

    def advance(self, seconds: float) -> None:
        self.current += seconds


def catalogue_payload() -> dict:
    return {
        "data": [
            {
                "id": "test/model",
                "name": "Test Model",
                "architecture": {
                    "input_modalities": ["text", "image"],
                    "output_modalities": ["image"],
                },
                "supported_parameters": {
                    "output_format": {"values": ["png", "jpeg"]},
                    "background": {"values": ["transparent", "opaque"]},
                    "resolution": {"values": ["1K", "2K"]},
                    "input_references": {"max": 4},
                },
            },
            {"id": "other/model", "name": "Other Model"},
        ]
    }


def b64_entry(data: bytes = PNG, media_type: str | None = "image/png") -> dict:
    entry = {"b64_json": base64.b64encode(data).decode("ascii")}
    if media_type is not None:
        entry["media_type"] = media_type
    return entry


def generation_payload(
    entries=None, *, cost=0.04, usage_present: bool = True
) -> dict:
    payload: dict = {"data": [b64_entry()] if entries is None else entries}
    if usage_present:
        payload["usage"] = {"cost": cost} if cost is not None else {}
    return payload


def sample_request() -> ProviderRequest:
    return ProviderRequest(
        model="test/model",
        prompt="Draw a hero sprite with a red scarf.",
        image_config={
            "output_format": "png",
            "background": "transparent",
            "aspect_ratio": "1:1",
            "resolution": "2K",
        },
        input_references=(REFERENCE_DATA_URL, REFERENCE_HTTP_URL),
    )


def make_provider(
    replies=(),
    *,
    base_url: str = "http://recording.invalid/api/v1",
    tool_title: str = "AssetGen Test",
):
    transport = ScriptedTransport(replies)
    clock = FakeClock()
    provider = OpenRouterProvider(
        API_KEY,
        transport,
        base_url=base_url,
        tool_title=tool_title,
        clock=clock,
    )
    return provider, transport, clock


def expected_api_headers(tool_title: str = "AssetGen Test") -> dict[str, str]:
    return {
        "Authorization": f"Bearer {API_KEY}",
        "Content-Type": "application/json",
        "User-Agent": USER_AGENT,
        "X-OpenRouter-Title": tool_title,
    }


def test_provider_implements_provider_protocol_and_hides_key_from_repr():
    provider, _, _ = make_provider()

    assert isinstance(provider, ImageProvider)
    assert API_KEY not in repr(provider)
    assert "Bearer" not in repr(provider)


@pytest.mark.parametrize(
    "kwargs",
    [
        {"api_key": ""},
        {"api_key": "   "},
        {"api_key": "bad\nkey"},
        {"api_key": "bad\rkey"},
        {"api_key": "bad\x00key"},
        {"api_key": None},
        {"transport": object()},
        {"base_url": ""},
        {"base_url": "not-a-url"},
        {"base_url": "ftp://example.invalid/api/v1"},
        {"base_url": "http://example.invalid/api/v1?x=1"},
        {"base_url": "http://example.invalid/api/v1#frag"},
        {"tool_title": ""},
        {"tool_title": "   "},
        {"tool_title": "bad\nheader"},
        {"tool_title": "bad\rheader"},
        {"tool_title": 123},
    ],
)
def test_constructor_validates_arguments(kwargs):
    defaults = {
        "api_key": API_KEY,
        "transport": ScriptedTransport(),
        "base_url": "http://recording.invalid/api/v1",
        "tool_title": "AssetGen",
    }
    defaults.update(kwargs)
    with pytest.raises(ValidationFailed):
        OpenRouterProvider(**defaults)


def test_extended_timeout_and_attempt_constants_match_spec():
    assert CATALOG_TIMEOUT_S == 60
    assert GENERATION_TIMEOUT_S == 180
    assert MAX_HTTP_ATTEMPTS == 3


def test_catalog_request_exact_headers_timeout_and_models():
    provider, transport, clock = make_provider(
        [json_response(200, catalogue_payload())],
        base_url="http://recording.invalid/api/v1/",
    )

    models = provider.list_models()

    assert isinstance(models, tuple)
    assert [model.id for model in models] == ["test/model", "other/model"]
    first = models[0]
    assert isinstance(first, ModelInfo)
    assert first.name == "Test Model"
    assert first.input_modalities == ("text", "image")
    assert first.output_modalities == ("image",)
    assert first.capabilities.declared
    assert first.capabilities.advertised("background")
    assert first.capabilities.max_references == 4
    assert models[1].capabilities.declared is False

    assert len(transport.requests) == 1
    request = transport.requests[0]
    assert request.method == "GET"
    assert request.url == "http://recording.invalid/api/v1/images/models"
    assert request.body is None
    assert request.timeout_s == 60.0
    assert dict(request.headers) == expected_api_headers()
    assert clock.sleeps == []


def test_default_base_url_and_title_are_used():
    transport = ScriptedTransport([json_response(200, catalogue_payload())])
    provider = OpenRouterProvider(API_KEY, transport)

    provider.list_models()

    request = transport.requests[0]
    assert request.url == "https://openrouter.ai/api/v1/images/models"
    assert dict(request.headers) == {
        "Authorization": f"Bearer {API_KEY}",
        "Content-Type": "application/json",
        "User-Agent": USER_AGENT,
        "X-OpenRouter-Title": "AssetGen",
    }


@pytest.mark.parametrize(
    "body",
    [
        b'{"data": []}',
        b"{}",
        b'{"data": null}',
        b'{"data": {}}',
        b'{"data": "none"}',
        b"[]",
        b"not json",
        b"\xff\xfe",
        b'{"data": [], "data": []}',
        b'{"data": [{"id": ""}]}',
        b'{"data": [{"name": "missing id"}]}',
        b'{"data": [42]}',
    ],
)
def test_catalog_rejects_empty_or_malformed_responses(body):
    provider, transport, clock = make_provider([raw_response(200, body)])

    with pytest.raises(ProviderResponseError) as excinfo:
        provider.list_models()

    assert len(transport.requests) == 1
    assert clock.sleeps == []
    assert API_KEY not in str(excinfo.value)


def test_catalog_refusal_is_not_retried():
    provider, transport, clock = make_provider(
        [raw_response(401, b'{"error": "invalid key"}')]
    )

    with pytest.raises(ProviderRefusal) as excinfo:
        provider.list_models()

    assert excinfo.value.status_code == 401
    assert "OpenRouter HTTP 401" in str(excinfo.value)
    assert '{"error": "invalid key"}' in str(excinfo.value)
    assert len(transport.requests) == 1
    assert clock.sleeps == []


def test_catalog_retries_transient_errors_three_times():
    provider, transport, clock = make_provider(
        [raw_response(500, b"upstream down") for _ in range(3)]
    )

    with pytest.raises(ProviderTransportError) as excinfo:
        provider.list_models()

    assert excinfo.value.attempts == 3
    assert excinfo.value.status_code == 500
    assert len(transport.requests) == 3
    assert all(request.method == "GET" for request in transport.requests)
    assert clock.sleeps == [15.0, 30.0]


def test_generation_request_exact_headers_payload_timeout_and_result():
    provider, transport, clock = make_provider(
        [json_response(200, generation_payload(cost=0.04))]
    )

    result = provider.generate(sample_request())

    assert isinstance(result, ProviderResult)
    assert result.images == (ProviderImage(PNG, "image/png"),)
    assert result.cost_usd == Decimal("0.04")
    assert result.elapsed_s == 0.0
    assert clock.sleeps == []
    assert len(transport.requests) == 1
    request = transport.requests[0]
    assert request.method == "POST"
    assert request.url == "http://recording.invalid/api/v1/images"
    assert request.timeout_s == 180.0
    assert dict(request.headers) == expected_api_headers()
    assert request.body is not None
    sent_payload = __import__("json").loads(request.body.decode("utf-8"))
    assert sent_payload == sample_request().to_payload()
    assert sent_payload["n"] == 1
    assert sent_payload["input_references"] == [
        {"type": "image_url", "image_url": {"url": REFERENCE_DATA_URL}},
        {"type": "image_url", "image_url": {"url": REFERENCE_HTTP_URL}},
    ]


def test_generation_multiple_images_keep_order_and_sniff_media_types():
    entries = [
        b64_entry(PNG, "image/webp"),
        b64_entry(JPEG, "image/png"),
        b64_entry(WEBP, "image/jpeg"),
    ]
    provider, transport, _ = make_provider(
        [json_response(200, generation_payload(entries, usage_present=False))]
    )

    result = provider.generate(sample_request())

    assert len(transport.requests) == 1
    assert result.cost_usd is None
    assert result.images == (
        ProviderImage(PNG, "image/png"),
        ProviderImage(JPEG, "image/jpeg"),
        ProviderImage(WEBP, "image/webp"),
    )


def test_generation_handles_base64_and_http_url_data_sources():
    download_url = "https://cdn.recording.invalid/generated/final.webp"
    entries = [
        b64_entry(PNG),
        {"url": download_url, "media_type": "image/jpeg"},
    ]
    provider, transport, _ = make_provider(
        [
            json_response(200, generation_payload(entries, cost=0.02)),
            raw_response(200, WEBP, {"Content-Type": "image/webp"}),
        ]
    )

    result = provider.generate(sample_request())

    assert result.images == (
        ProviderImage(PNG, "image/png"),
        ProviderImage(WEBP, "image/webp"),
    )
    assert result.cost_usd == Decimal("0.02")
    assert len(transport.requests) == 2
    post_request, download_request = transport.requests
    assert post_request.method == "POST"
    assert post_request.url == "http://recording.invalid/api/v1/images"
    assert download_request.method == "GET"
    assert download_request.url == download_url
    assert download_request.body is None
    assert download_request.timeout_s == GENERATION_TIMEOUT_S
    assert dict(download_request.headers) == {"User-Agent": USER_AGENT}
    authorization = f"Bearer {API_KEY}"
    assert all(
        "Authorization" not in request.headers
        and authorization not in request.headers.values()
        for request in (download_request,)
    )


@pytest.mark.parametrize(
    "entry",
    [
        {"url": ""},
        {"url": 42},
        {"url": "file:///etc/passwd"},
        {"url": "ftp://example.invalid/image.png"},
        {"url": "http://"},
    ],
)
def test_generation_rejects_non_http_url_data_sources_without_fetching(entry):
    provider, transport, _ = make_provider(
        [json_response(200, generation_payload([entry]))]
    )

    with pytest.raises(ProviderResponseError):
        provider.generate(sample_request())

    assert len(transport.requests) == 1


def test_generation_rejects_downloaded_empty_or_unknown_image_bytes():
    download_url = "https://cdn.recording.invalid/generated/image.dat"
    for body in (b"", b"GIF89a-not-supported", b"\x89PNG\r\n\x1a"):
        provider, transport, _ = make_provider(
            [
                json_response(
                    200, generation_payload([{"url": download_url}])
                ),
                raw_response(200, body),
            ]
        )
        with pytest.raises(ProviderResponseError):
            provider.generate(sample_request())
        assert len(transport.requests) == 2


@pytest.mark.parametrize(
    "body",
    [
        b'{"data": []}',
        b'{"data": [], "usage": {}}',
        b"{}",
        b'{"data": null}',
        b'{"data": {}}',
        b"[]",
        b"not json",
        b"\xff\xfe",
        b'{"data": [{"b64_json": ""}]}',
        b'{"data": [{"b64_json": "***"}]}',
        b'{"data": [{"b64_json": 42}]}',
        b'{"data": [{}]}',
        b'{"data": [{"b64_json": "aGVsbG8="}]}',
        b'{"data": [{"b64_json": "aGVsbG8="}], "data": []}',
    ],
)
def test_generation_rejects_empty_or_malformed_responses(body):
    provider, transport, clock = make_provider([raw_response(200, body)])

    with pytest.raises(ProviderResponseError):
        provider.generate(sample_request())

    assert len(transport.requests) == 1
    assert clock.sleeps == []


def test_generation_rejects_inline_unrecognized_image_signature():
    provider, transport, _ = make_provider(
        [
            json_response(
                200,
                generation_payload(
                    [b64_entry(b"GIF89a-not-supported", "image/png")]
                ),
            )
        ]
    )

    with pytest.raises(ProviderResponseError):
        provider.generate(sample_request())

    assert len(transport.requests) == 1


@pytest.mark.parametrize(
    "failure_kind, expected_status",
    [("429", 429), ("500", 500), ("network", None)],
)
def test_transient_failures_use_three_total_attempts_and_capped_backoff(
    failure_kind, expected_status
):
    def failure() -> HttpResponse | BaseException:
        if failure_kind == "429":
            return raw_response(429, b"slow down")
        if failure_kind == "500":
            return raw_response(500, b"server error")
        return urllib.error.URLError("connection refused")

    provider, transport, clock = make_provider([failure() for _ in range(3)])

    with pytest.raises(ProviderTransportError) as excinfo:
        provider.generate(sample_request())

    assert excinfo.value.attempts == 3
    assert excinfo.value.status_code == expected_status
    assert len(transport.requests) == 3
    assert clock.sleeps == [15.0, 30.0]
    first = transport.requests[0]
    for request in transport.requests:
        assert request.method == "POST"
        assert request.url == first.url
        assert request.body == first.body
        assert dict(request.headers) == dict(first.headers)
        assert request.timeout_s == 180.0


@pytest.mark.parametrize(
    "failure_reply",
    [
        raw_response(429, b"slow down"),
        raw_response(503, b"unavailable"),
        urllib.error.URLError("offline"),
    ],
)
def test_transient_failure_then_success_returns_result(failure_reply):
    provider, transport, clock = make_provider(
        [failure_reply, json_response(200, generation_payload())]
    )

    result = provider.generate(sample_request())

    assert len(transport.requests) == 2
    assert clock.sleeps == [15.0]
    assert result.images == (ProviderImage(PNG, "image/png"),)


def test_retry_after_header_is_honored_case_insensitively():
    provider, transport, clock = make_provider(
        [
            raw_response(429, b"slow down", {"retry-after": "2"}),
            json_response(200, generation_payload()),
        ]
    )

    result = provider.generate(sample_request())

    assert result.images == (ProviderImage(PNG, "image/png"),)
    assert len(transport.requests) == 2
    assert clock.sleeps == [2.0]


def test_invalid_retry_after_falls_back_to_bounded_exponential_backoff():
    provider, transport, clock = make_provider(
        [
            raw_response(429, b"slow down", {"Retry-After": "soon"}),
            json_response(200, generation_payload()),
        ]
    )

    provider.generate(sample_request())

    assert len(transport.requests) == 2
    assert clock.sleeps == [15.0]


def test_oversized_retry_after_is_capped_at_backoff_cap():
    provider, transport, clock = make_provider(
        [
            raw_response(500, b"busy", {"Retry-After": "86400"}),
            json_response(200, generation_payload()),
        ]
    )

    result = provider.generate(sample_request())

    assert result.images == (ProviderImage(PNG, "image/png"),)
    assert len(transport.requests) == 2
    assert clock.sleeps == [60.0]


def test_backoff_delay_is_exponential_and_capped():
    assert [_backoff_delay(attempt) for attempt in range(1, 6)] == [
        15.0,
        30.0,
        60.0,
        60.0,
        60.0,
    ]


@pytest.mark.parametrize("status", [400, 401, 402, 403, 404, 409, 413])
def test_client_errors_are_refusals_and_never_retried(status):
    body = f"status {status} refused".encode("utf-8")
    provider, transport, clock = make_provider(
        [raw_response(status, body), json_response(200, generation_payload())]
    )

    with pytest.raises(ProviderRefusal) as excinfo:
        provider.generate(sample_request())

    assert excinfo.value.status_code == status
    assert str(excinfo.value) == f"OpenRouter HTTP {status}: status {status} refused"
    assert len(transport.requests) == 1
    assert clock.sleeps == []


def test_moderation_refusal_is_shown_verbatim_and_not_retried():
    provider, transport, clock = make_provider(
        [raw_response(400, b"moderation: refused")]
    )

    with pytest.raises(ProviderRefusal) as excinfo:
        provider.generate(sample_request())

    assert str(excinfo.value) == "OpenRouter HTTP 400: moderation: refused"
    assert excinfo.value.body == "moderation: refused"
    assert len(transport.requests) == 1
    assert clock.sleeps == []


def test_refusal_error_never_contains_api_key_or_authorization_value():
    echo = (
        f"moderation: refused; Authorization: Bearer {API_KEY}; key={API_KEY}"
    ).encode("utf-8")
    provider, transport, _ = make_provider([raw_response(400, echo)])

    with pytest.raises(ProviderRefusal) as excinfo:
        provider.generate(sample_request())

    error = excinfo.value
    rendered = [str(error), repr(error), repr(error.args), error.body]
    for text in rendered:
        assert API_KEY not in text
        assert f"Bearer {API_KEY}" not in text
    assert "[REDACTED]" in str(error)
    assert error.__cause__ is None
    assert error.__context__ is None


def test_transport_error_never_contains_api_key_or_authorization_value():
    provider, transport, _ = make_provider(
        [
            OSError(f"network failed with Authorization: Bearer {API_KEY}")
            for _ in range(3)
        ]
    )

    with pytest.raises(ProviderTransportError) as excinfo:
        provider.generate(sample_request())

    error = excinfo.value
    rendered = [str(error), repr(error), repr(error.args)]
    for text in rendered:
        assert API_KEY not in text
        assert f"Bearer {API_KEY}" not in text
    assert "[REDACTED]" in str(error)
    assert error.__cause__ is None
    assert error.__context__ is None


def test_response_error_never_contains_api_key_in_malformed_body():
    provider, transport, _ = make_provider(
        [
            raw_response(
                200,
                (
                    '{"data": [{"url": "ftp://' + API_KEY + '"}], '
                    f'"secret": "{API_KEY}", "secret": "{API_KEY}"}}'
                ).encode("utf-8"),
            )
        ]
    )

    with pytest.raises(ProviderResponseError) as excinfo:
        provider.generate(sample_request())

    assert API_KEY not in str(excinfo.value)
    assert API_KEY not in repr(excinfo.value)
    assert len(transport.requests) == 1


@pytest.mark.parametrize(
    "payload, expected",
    [
        ({"data": [b64_entry()]}, None),
        ({"data": [b64_entry()], "usage": None}, None),
        ({"data": [b64_entry()], "usage": {}}, None),
        ({"data": [b64_entry()], "usage": {"cost": None}}, None),
        ({"data": [b64_entry()], "usage": {"cost": 0}}, Decimal("0")),
        ({"data": [b64_entry()], "usage": {"cost": 0.04}}, Decimal("0.04")),
        ({"data": [b64_entry()], "usage": {"cost": 0.0123}}, Decimal("0.0123")),
    ],
)
def test_usage_cost_handling(payload, expected):
    provider, _, _ = make_provider([json_response(200, payload)])

    result = provider.generate(sample_request())

    assert result.cost_usd == expected


@pytest.mark.parametrize(
    "body",
    [
        b'{"data": [{"b64_json": "' + base64.b64encode(PNG) + b'"}], "usage": []}',
        b'{"data": [{"b64_json": "'
        + base64.b64encode(PNG)
        + b'"}], "usage": "free"}',
        b'{"data": [{"b64_json": "'
        + base64.b64encode(PNG)
        + b'"}], "usage": {"cost": -0.01}}',
        b'{"data": [{"b64_json": "'
        + base64.b64encode(PNG)
        + b'"}], "usage": {"cost": "0.04"}}',
        b'{"data": [{"b64_json": "'
        + base64.b64encode(PNG)
        + b'"}], "usage": {"cost": true}}',
        b'{"data": [{"b64_json": "'
        + base64.b64encode(PNG)
        + b'"}], "usage": {"cost": {}}}',
        b'{"data": [{"b64_json": "'
        + base64.b64encode(PNG)
        + b'"}], "usage": {"cost": NaN}}',
        b'{"data": [{"b64_json": "'
        + base64.b64encode(PNG)
        + b'"}], "usage": {"cost": Infinity}}',
        b'{"data": [{"b64_json": "'
        + base64.b64encode(PNG)
        + b'"}], "usage": {"cost": 1e999}}',
    ],
)
def test_invalid_usage_cost_is_a_response_error(body):
    provider, transport, clock = make_provider([raw_response(200, body)])

    with pytest.raises(ProviderResponseError):
        provider.generate(sample_request())

    assert len(transport.requests) == 1
    assert clock.sleeps == []


def test_generation_elapsed_uses_injected_monotonic_clock():
    class AdvancingTransport:
        def __init__(self, clock: FakeClock, response: HttpResponse):
            self.clock = clock
            self.response = response
            self.requests: list[HttpRequest] = []

        def send(self, request: HttpRequest) -> HttpResponse:
            self.requests.append(request)
            self.clock.advance(1.5)
            return self.response

    clock = FakeClock()
    transport = AdvancingTransport(
        clock, json_response(200, generation_payload())
    )
    provider = OpenRouterProvider(
        API_KEY,
        transport,
        base_url="http://recording.invalid/api/v1",
        clock=clock,
    )

    result = provider.generate(sample_request())

    assert result.elapsed_s == 1.5


def test_generation_elapsed_never_goes_negative_on_clock_regression():
    class RegressingTransport:
        def __init__(self, clock: FakeClock, response: HttpResponse):
            self.clock = clock
            self.response = response

        def send(self, request: HttpRequest) -> HttpResponse:
            self.clock.advance(-10.0)
            return self.response

    clock = FakeClock()
    provider = OpenRouterProvider(
        API_KEY,
        RegressingTransport(clock, json_response(200, generation_payload())),
        base_url="http://recording.invalid/api/v1",
        clock=clock,
    )

    result = provider.generate(sample_request())

    assert result.elapsed_s == 0.0

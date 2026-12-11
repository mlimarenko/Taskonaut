"""Runtime-owned, best-effort OTLP export. No global OTel configuration."""

from __future__ import annotations

import asyncio
import threading

import requests
from opentelemetry import trace
from opentelemetry.exporter.otlp.proto.http import Compression
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.metrics import NoOpMeterProvider
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import SpanLimits, TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor, SpanExporter, SpanExportResult
from opentelemetry.sdk.trace.sampling import ALWAYS_ON

from .settings import Settings
from .settings_views import LensOutcome, LensReason, LensState, SettingsLensStatus
from .structured_logging import resource_attributes
from .telemetry import SafeTracer, tracer

QUEUE_SIZE = 256
BATCH_SIZE = 32
REQUEST_BYTES = 256 * 1024
EXPORT_SECONDS = 1.0
CLOSE_SECONDS = 2.0


class LensSession(requests.Session):
    """Instance-local trust boundary before the SDK can log HTTP input.

    The SDK owns protobuf and bounded retries. It must never see response bodies,
    remote reason phrases, redirect locations or exception text. Ambient OTel
    headers, proxy credentials, netrc and TLS overrides are not installation
    configuration. Do not mutate process-global logging or OTel state.
    """

    def __init__(self, endpoint: str, key: str):
        super().__init__()
        self.headers.clear()
        self.trust_env = False
        self._endpoint = endpoint
        # An in-cluster collector has no bearer credential; remote Lens requires one.
        self._authorization = "Bearer " + key if key else ""
        self.stopped = threading.Event()
        self.last_export: LensOutcome = "not_attempted"

    def request(self, method, url, params=None, data=None, headers=None, cookies=None, files=None,
                auth=None, timeout=None, allow_redirects=True, proxies=None, hooks=None, stream=None,
                verify=None, cert=None, json=None):
        response = requests.Response()
        response.status_code = 500
        response.reason = "export unavailable"
        response._content = b""  # Only this synthetic, value-free body reaches SDK diagnostics.
        self.last_export = "unavailable"
        if self.stopped.is_set():
            return response
        if method != "POST" or url != self._endpoint or not isinstance(data, bytes) or len(data) > REQUEST_BYTES:
            self.last_export = "failed"
            return response
        if isinstance(timeout, (int, float)) and timeout <= 0:
            return response
        request_timeout = min(timeout, EXPORT_SECONDS) if isinstance(timeout, (int, float)) else EXPORT_SECONDS
        try:
            self.cert = None
            self.cookies.clear()
            # Ignore headers/verify/cert from the SDK's ambient configuration.
            # Streaming prevents reading an unbounded or slowly delivered body.
            headers = {"Content-Type": "application/x-protobuf"}
            if self._authorization:
                headers["Authorization"] = self._authorization
            with super().request(
                "POST", self._endpoint, data=data,
                headers=headers,
                timeout=request_timeout,
                allow_redirects=False, stream=True, verify=True,
            ) as remote:
                code = remote.status_code
                if 200 <= code < 300:
                    response.status_code = 200
                    self.last_export = "http_accepted"
                elif code in (401, 403):
                    response.status_code = 403
                    self.last_export = "denied"
                elif code in (429, 503):
                    response.status_code = code
                else:
                    # 3xx is success in the pinned SDK; map it to failure here.
                    self.last_export = "failed"
        except Exception:  # noqa: BLE001 - untrusted transport diagnostics must not reach SDK logging
            self.last_export = "unavailable"
        return response


class LensExporter(SpanExporter):
    def __init__(self, sdk: OTLPSpanExporter, session: LensSession):
        self.sdk = sdk
        self.session = session

    def export(self, spans):
        try:
            self.session.last_export = "failed"
            result = self.sdk.export(spans)
            return result
        except Exception:  # noqa: BLE001 - optional export can never change execution or disclose diagnostics
            self.session.last_export = "failed"
            return SpanExportResult.FAILURE

    def shutdown(self):
        self.sdk.shutdown()


class Lens:
    def __init__(self, settings: Settings):
        self._provider: TracerProvider | None = None
        self._session: LensSession | None = None
        self._closed = False
        self._state: LensState = "disabled"
        self._reason: LensReason = "not_configured"
        self.tracer = tracer()
        if not settings.litellm_trace_endpoint:
            return
        self._state = "unavailable"
        if not isinstance(trace.get_tracer_provider(), (trace.ProxyTracerProvider, trace.NoOpTracerProvider)):
            self._reason = "provider_conflict"
            return
        self.tracer = SafeTracer(trace.NoOpTracer())
        self._reason = "startup_failed"
        try:
            metrics = NoOpMeterProvider()
            key = settings.litellm_trace_api_key.get_secret_value()
            self._session = LensSession(settings.litellm_trace_endpoint, key)
            sdk = OTLPSpanExporter(
                endpoint=settings.litellm_trace_endpoint,
                headers={"Authorization": "Bearer " + key} if key else {},
                timeout=EXPORT_SECONDS, compression=Compression.NoCompression,
                session=self._session, max_request_size=REQUEST_BYTES, meter_provider=metrics,
            )
            self._provider = TracerProvider(
                sampler=ALWAYS_ON, resource=Resource(resource_attributes()), shutdown_on_exit=False,
                span_limits=SpanLimits(
                    max_attributes=32, max_span_attributes=32, max_events=0, max_links=16,
                    max_attribute_length=2000, max_span_attribute_length=2000,
                    max_event_attributes=0, max_link_attributes=0,
                ),
                meter_provider=metrics,
            )
            self._provider.add_span_processor(BatchSpanProcessor(
                LensExporter(sdk, self._session), max_queue_size=QUEUE_SIZE,
                max_export_batch_size=BATCH_SIZE, schedule_delay_millis=500,
                # export_timeout_millis is unused by this SDK. The HTTP timeout
                # bounds requests/retries; close independently bounds caller wait.
                meter_provider=metrics,
            ))
            self.tracer = SafeTracer(self._provider.get_tracer("taskonaut.correlation"))
            self._state, self._reason = "configured", "ready"
        except Exception:  # noqa: BLE001 - safe local status, never raw installation diagnostics
            if self._session is not None:
                self._session.stopped.set()
                self._session.close()

    def status(self) -> SettingsLensStatus:
        return SettingsLensStatus(
            state=self._state, reason=self._reason,
            last_export=self._session.last_export if self._session else "not_attempted",
        )

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self._session is not None:
            self._session.stopped.set()
        if self._provider is not None:
            provider = self._provider
            self._state, self._reason = "unavailable", "closed"
            done = threading.Event()

            def shutdown():
                try:
                    provider.shutdown()
                except Exception:  # noqa: BLE001 - shutdown is not a business result
                    if self._session is not None:
                        self._session.last_export = "failed"
                finally:
                    done.set()

            # DNS/system calls need not obey socket timeouts. Never hold business
            # shutdown indefinitely; only this private daemon owns residual work.
            threading.Thread(target=shutdown, name="taskonaut-lens-close", daemon=True).start()
            try:
                async with asyncio.timeout(CLOSE_SECONDS):
                    await asyncio.to_thread(done.wait, CLOSE_SECONDS)
            except TimeoutError:
                pass  # Include shared-executor admission in the optional wait budget.
        elif self._session is not None:
            self._session.close()

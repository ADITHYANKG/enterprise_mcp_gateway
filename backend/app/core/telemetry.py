"""OpenTelemetry tracing and metrics.

Providers are owned by this object (not installed globally), so tests can build
isolated instances and read metrics back. With ``otel_enabled`` off and no
reader supplied, instruments are created against no-op providers and cost
nothing.
"""

from collections.abc import Callable, Iterable

from opentelemetry import metrics, trace
from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.metrics import CallbackOptions, Observation
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import MetricReader, PeriodicExportingMetricReader
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor

from app import __version__
from app.core.config import Settings

_SCOPE = "enterprise-mcp-gateway"


class Telemetry:
    def __init__(self, settings: Settings, *, metric_reader: MetricReader | None = None) -> None:
        self.tracer_provider: trace.TracerProvider
        self.meter_provider: metrics.MeterProvider
        self._sdk_providers: list[TracerProvider | MeterProvider] = []

        if settings.otel_enabled or metric_reader is not None:
            resource = Resource.create(
                {
                    "service.name": _SCOPE,
                    "service.version": __version__,
                    "deployment.environment": settings.environment,
                }
            )
            tracer_provider = TracerProvider(resource=resource)
            readers: list[MetricReader] = [metric_reader] if metric_reader else []
            endpoint = settings.otel_exporter_otlp_endpoint
            if settings.otel_enabled and endpoint:
                base = endpoint.rstrip("/")
                tracer_provider.add_span_processor(
                    BatchSpanProcessor(OTLPSpanExporter(endpoint=f"{base}/v1/traces"))
                )
                readers.append(
                    PeriodicExportingMetricReader(OTLPMetricExporter(endpoint=f"{base}/v1/metrics"))
                )
            meter_provider = MeterProvider(resource=resource, metric_readers=readers)
            self._sdk_providers = [tracer_provider, meter_provider]
            self.tracer_provider = tracer_provider
            self.meter_provider = meter_provider
        else:
            self.tracer_provider = trace.NoOpTracerProvider()
            self.meter_provider = metrics.NoOpMeterProvider()

        self.tracer = self.tracer_provider.get_tracer(_SCOPE, __version__)
        meter = self.meter_provider.get_meter(_SCOPE, __version__)
        self._meter = meter
        self.tool_executions = meter.create_counter(
            "gateway.tool.executions", description="Tool executions by outcome"
        )
        self.tool_duration = meter.create_histogram(
            "gateway.tool.duration", unit="ms", description="Tool execution latency"
        )
        self.llm_tokens = meter.create_counter(
            "gateway.llm.tokens", unit="{token}", description="LLM tokens by direction"
        )
        self.llm_cost = meter.create_counter(
            "gateway.llm.cost", unit="USD", description="Estimated LLM cost"
        )
        self.approvals = meter.create_counter(
            "gateway.approvals", description="Approval requests by outcome"
        )

    def observe_active_connections(self, read: Callable[[], int]) -> None:
        def callback(_options: CallbackOptions) -> Iterable[Observation]:
            yield Observation(read())

        self._meter.create_observable_gauge(
            "gateway.mcp.active_connections",
            callbacks=[callback],
            description="MCP servers currently connected",
        )

    def shutdown(self) -> None:
        for provider in self._sdk_providers:
            provider.shutdown()

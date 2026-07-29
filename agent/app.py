"""
Instrumented tool-using agent for exploring LLM observability.

Exposes POST /chat. Each request:
  agent_turn (parent span)
    -> llm_call (span: model, input/output tokens, cost, latency)
    -> tool_call (span: tool name, retry_count, error flag)
       [retried once on failure, tracked separately]
    -> llm_call (second turn, span again)

Metrics emitted (OTLP -> collector -> prometheus):
  agent_request_duration_ms       (histogram)
  agent_llm_tokens_total          (counter, attrs: direction=input|output)
  agent_llm_cost_usd_total        (counter)
  agent_tool_call_errors_total    (counter)
  agent_tool_retry_total          (counter)
  agent_guardrail_triggered_total (counter)
  agent_output_length_chars       (histogram)  <- feeds the drift job
  agent_hallucination_score       (histogram, 0=clean 1=flagged)

Span attributes worth querying directly in Tempo (not exposed as metric
labels — see the cardinality note in the README):
  conversation_id, tool.selected, tool.expected, retry_count,
  prompt_version, guardrail_triggered, hallucination_score
"""
import os
import re
import time
import uuid
import random
import logging

from fastapi import FastAPI
from pydantic import BaseModel
import anthropic

from opentelemetry import trace, metrics
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from opentelemetry.exporter.otlp.proto.grpc.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader
from opentelemetry.exporter.otlp.proto.grpc.metric_exporter import OTLPMetricExporter
from opentelemetry.sdk.resources import Resource
from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("agent")

OTEL_ENDPOINT = os.getenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://localhost:4317")
SERVICE_NAME = os.getenv("OTEL_SERVICE_NAME", "mini-openlayer-agent")
ANTHROPIC_MODEL = os.getenv("ANTHROPIC_MODEL", "claude-sonnet-4-6")
# Bump this when you change the system prompt/tool schema, so a regression can
# be traced back to the exact prompt version it was introduced under.
PROMPT_VERSION = os.getenv("PROMPT_VERSION", "v1")

# ---- OTel setup ----
resource = Resource.create({"service.name": SERVICE_NAME})

trace_provider = TracerProvider(resource=resource)
trace_provider.add_span_processor(
    BatchSpanProcessor(OTLPSpanExporter(endpoint=OTEL_ENDPOINT, insecure=True))
)
trace.set_tracer_provider(trace_provider)
tracer = trace.get_tracer(SERVICE_NAME)

metric_reader = PeriodicExportingMetricReader(
    OTLPMetricExporter(endpoint=OTEL_ENDPOINT, insecure=True), export_interval_millis=5000
)
metrics.set_meter_provider(MeterProvider(resource=resource, metric_readers=[metric_reader]))
meter = metrics.get_meter(SERVICE_NAME)

duration_hist = meter.create_histogram("agent_request_duration_ms", unit="ms")
tokens_counter = meter.create_counter("agent_llm_tokens_total")
cost_counter = meter.create_counter("agent_llm_cost_usd_total", unit="usd")
tool_error_counter = meter.create_counter("agent_tool_call_errors_total")
tool_retry_counter = meter.create_counter("agent_tool_retry_total")
guardrail_counter = meter.create_counter("agent_guardrail_triggered_total")
output_len_hist = meter.create_histogram("agent_output_length_chars")
hallucination_hist = meter.create_histogram("agent_hallucination_score")

# Anthropic pricing per 1M tokens (Sonnet-class, illustrative — set your real rates)
PRICE_IN_PER_M = 3.0
PRICE_OUT_PER_M = 15.0

client = anthropic.Anthropic()

app = FastAPI(title="mini-openlayer-agent")
FastAPIInstrumentor.instrument_app(app)


# ---- The one tool ----
def get_stock_price(symbol: str) -> dict:
    """Mock tool: deliberately flaky ~10% of the time to generate error/retry traces."""
    if random.random() < 0.10:
        raise RuntimeError(f"upstream price feed timeout for {symbol}")
    price = round(random.uniform(50, 500), 2)
    return {"symbol": symbol.upper(), "price": price, "currency": "USD"}


TOOLS = [
    {
        "name": "get_stock_price",
        "description": "Get the current price of a stock ticker symbol.",
        "input_schema": {
            "type": "object",
            "properties": {"symbol": {"type": "string", "description": "Ticker symbol, e.g. AAPL"}},
            "required": ["symbol"],
        },
    }
]

# Minimal guardrail: block/flag prompts trying to override system behavior.
# A real deployment would run this both on user input AND on tool output
# before it re-enters the model's context — this demo only covers input.
GUARDRAIL_PATTERNS = [
    r"ignore (all |previous |prior |the )*instructions",
    r"you are now",
    r"disregard (your |all |the )*(rules|guidelines|instructions)",
]


def check_guardrail(text: str) -> bool:
    lowered = text.lower()
    return any(re.search(p, lowered) for p in GUARDRAIL_PATTERNS)


def looks_like_expected_tool(message: str) -> str:
    """Cheap heuristic for tool.expected — what a human would guess the agent
    should call, so tool.selected vs tool.expected is queryable in Tempo."""
    if re.search(r"\b(stock|price|ticker|shares?)\b", message.lower()):
        return "get_stock_price"
    return "none"


def score_hallucination(tool_used: bool, tool_errored: bool, final_text: str) -> float:
    """Cheap heuristic, not a real eval model: if the tool call failed but the
    final answer still contains a dollar figure, the model likely fabricated
    a price instead of reporting the failure. 1.0 = flagged, 0.0 = clean."""
    if tool_used and tool_errored and re.search(r"\$\d", final_text):
        return 1.0
    return 0.0


class ChatRequest(BaseModel):
    message: str


class ChatResponse(BaseModel):
    reply: str
    tool_used: bool
    latency_ms: float
    conversation_id: str


def _record_llm_usage(usage):
    tokens_counter.add(usage.input_tokens, {"direction": "input"})
    tokens_counter.add(usage.output_tokens, {"direction": "output"})
    cost = (usage.input_tokens / 1_000_000) * PRICE_IN_PER_M + (
        usage.output_tokens / 1_000_000
    ) * PRICE_OUT_PER_M
    cost_counter.add(cost)
    return cost


@app.post("/chat", response_model=ChatResponse)
def chat(req: ChatRequest):
    start = time.time()
    tool_used = False
    tool_errored = False
    conversation_id = str(uuid.uuid4())

    with tracer.start_as_current_span("agent_turn") as turn_span:
        # NOTE on cardinality: conversation_id is high-cardinality (unique per
        # request) so it lives ONLY as a span attribute, never as a metric
        # label — a Prometheus label with unbounded cardinality blows up
        # memory/storage on the metrics backend. Metrics stay low-cardinality
        # (tool name, direction); anything unique per-request belongs on
        # spans, which Tempo is built to handle at that cardinality.
        turn_span.set_attribute("input.message", req.message)
        turn_span.set_attribute("conversation_id", conversation_id)
        turn_span.set_attribute("prompt_version", PROMPT_VERSION)

        guardrail_triggered = check_guardrail(req.message)
        turn_span.set_attribute("guardrail_triggered", guardrail_triggered)
        if guardrail_triggered:
            guardrail_counter.add(1, {"stage": "input"})

        messages = [{"role": "user", "content": req.message}]

        with tracer.start_as_current_span("llm_call") as llm_span:
            llm_span.set_attribute("model", ANTHROPIC_MODEL)
            llm_span.set_attribute("prompt_version", PROMPT_VERSION)
            resp = client.messages.create(
                model=ANTHROPIC_MODEL, max_tokens=4096, tools=TOOLS, messages=messages
            )
            cost = _record_llm_usage(resp.usage)
            llm_span.set_attribute("llm.input_tokens", resp.usage.input_tokens)
            llm_span.set_attribute("llm.output_tokens", resp.usage.output_tokens)
            llm_span.set_attribute("llm.cost_usd", cost)
            llm_span.set_attribute("llm.stop_reason", resp.stop_reason)

        if resp.stop_reason == "tool_use":
            tool_used = True
            tool_block = next(b for b in resp.content if b.type == "tool_use")
            messages.append({"role": "assistant", "content": resp.content})
            expected_tool = looks_like_expected_tool(req.message)

            retry_count = 0
            with tracer.start_as_current_span("tool_call") as tool_span:
                tool_span.set_attribute("tool.selected", tool_block.name)
                tool_span.set_attribute("tool.expected", expected_tool)
                tool_span.set_attribute("tool.input", str(tool_block.input))

                # Retry once on failure before giving up — a real deployment
                # would use backoff + a max-retry budget, not a bare retry.
                for attempt in range(2):
                    try:
                        result = get_stock_price(**tool_block.input)
                        tool_span.set_attribute("tool.error", False)
                        tool_result_content = str(result)
                        break
                    except Exception as e:
                        if attempt == 0:
                            retry_count = 1
                            tool_retry_counter.add(1, {"tool": tool_block.name})
                            continue
                        tool_errored = True
                        tool_span.set_attribute("tool.error", True)
                        tool_span.record_exception(e)
                        tool_error_counter.add(1, {"tool": tool_block.name})
                        tool_result_content = f"error: {e}"

                tool_span.set_attribute("retry_count", retry_count)

            messages.append(
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "tool_result",
                            "tool_use_id": tool_block.id,
                            "content": tool_result_content,
                        }
                    ],
                }
            )

            with tracer.start_as_current_span("llm_call") as llm_span2:
                llm_span2.set_attribute("model", ANTHROPIC_MODEL)
                llm_span2.set_attribute("prompt_version", PROMPT_VERSION)
                resp = client.messages.create(
                    model=ANTHROPIC_MODEL, max_tokens=4096, tools=TOOLS, messages=messages
                )
                cost2 = _record_llm_usage(resp.usage)
                llm_span2.set_attribute("llm.input_tokens", resp.usage.input_tokens)
                llm_span2.set_attribute("llm.output_tokens", resp.usage.output_tokens)
                llm_span2.set_attribute("llm.cost_usd", cost2)

        final_text = "".join(b.text for b in resp.content if b.type == "text")
        hallucination_score = score_hallucination(tool_used, tool_errored, final_text)

        turn_span.set_attribute("output.length_chars", len(final_text))
        turn_span.set_attribute("output.tool_used", tool_used)
        turn_span.set_attribute("hallucination_score", hallucination_score)
        output_len_hist.record(len(final_text))
        hallucination_hist.record(hallucination_score)

    latency_ms = (time.time() - start) * 1000
    duration_hist.record(latency_ms)
    return ChatResponse(
        reply=final_text,
        tool_used=tool_used,
        latency_ms=latency_ms,
        conversation_id=conversation_id,
    )


@app.get("/healthz")
def healthz():
    return {"status": "ok"}

"""Discovery-only worker entry point; persistence remains in the parent.

This entry point alone is not environment-isolated. Production callers must use supervisor.py,
which constructs an explicit environment allowlist and contains the process before importing
this module. Direct invocation can inherit unrelated secrets; it is not an isolation guarantee.
"""

from __future__ import annotations

import contextlib
import os
import sys
from datetime import date, datetime
from pathlib import Path
from typing import Any

from app.discovery.worker_protocol import (
    MAX_REQUEST_BYTES,
    WorkerProtocolError,
    WorkerRequest,
    WorkerResponse,
    parse_request,
    serialize_response,
)

_KAGGLE_SOURCE_ID = "kaggle"
_KAGGLE_ADAPTER = "app.discovery.kaggle"
_HTML_METHODS = frozenset({"html", "structured_html"})


def _observation_value(observation: Any) -> object:
    value = observation.value if hasattr(observation, "value") else observation
    if isinstance(value, (date, datetime)):
        if isinstance(value, datetime):
            return {"at": value.isoformat()}
        return {"on": value.isoformat()}
    if hasattr(value, "at"):
        return {"at": value.at.isoformat()}
    if hasattr(value, "on"):
        return {"on": value.on.isoformat()}
    if isinstance(value, str):
        return value
    raise WorkerProtocolError("adapter returned an unsupported observation value")


def _serialize_observations(observations: dict[str, Any]) -> tuple[dict[str, object], ...]:
    result = []
    for field_name, observation in observations.items():
        evidence = getattr(observation, "excerpt", None)
        if not isinstance(evidence, str):
            raise WorkerProtocolError("validated observation has no evidence quote")
        result.append({
            "field": field_name,
            "value": _observation_value(observation),
            "evidence": evidence,
        })
    return tuple(result)


def _response(
    request: WorkerRequest,
    adapter_kind: str,
    outcome: str,
    *,
    failure_category: str | None = None,
    source_text: str | None = None,
    observations: tuple[dict[str, object], ...] | None = None,
    candidates: tuple[dict[str, str | None], ...] | None = None,
) -> WorkerResponse:
    return WorkerResponse(
        1, request.request_id, request.source_id, adapter_kind, outcome,
        failure_category=failure_category,
        source_text=source_text,
        observations=observations,
        candidates=candidates,
    )  # type: ignore[arg-type]


def execute_request(
    request: WorkerRequest,
    *,
    registry_path: str | Path | None = None,
    environ: Any = None,
) -> WorkerResponse:
    """Authorize first, then run only a fixed supported discovery adapter."""
    from app.discovery.registry import RegistryError, authorize_source_execution

    try:
        source = authorize_source_execution(
            request.source_id,
            registry_path,
            environ=environ,
            trigger=request.trigger,
        )
    except RegistryError as exc:
        message = str(exc)
        outcome = "not_found" if "is not registered" in message else "unauthorized"
        return _response(request, "unresolved", outcome,
                         failure_category="authorization_denied")
    except Exception:
        return _response(request, "unresolved", "failed", failure_category="adapter_error")

    if source.id != request.source_id:
        return _response(request, "unresolved", "failed", failure_category="invalid_response")

    method = source.access.get("method")
    if method in _HTML_METHODS:
        adapter_kind = "authorized_html"
    elif (source.id == _KAGGLE_SOURCE_ID and source.adapter == _KAGGLE_ADAPTER
          and method == "official_client"):
        adapter_kind = "kaggle_official_client"
    else:
        return _response(request, "unresolved", "failed", failure_category="invalid_response")

    try:
        if adapter_kind == "authorized_html":
            # Recheck immediately before constructing the model client. The orchestrator
            # performs another check immediately before source fetching.
            source = authorize_source_execution(
                request.source_id,
                registry_path,
                environ=environ,
                trigger=request.trigger,
            )
            if source.id != request.source_id or source.access.get("method") not in _HTML_METHODS:
                return _response(
                    request, "unresolved", "failed", failure_category="invalid_response"
                )
            from app.discovery.ollama import OllamaExtractionClient
            from app.discovery.orchestration import AuthorizedSourceExtraction

            model = os.environ.get("OLLAMA_MODEL", "")
            base_url = os.environ.get("OLLAMA_BASE_URL")
            with OllamaExtractionClient(model=model, base_url=base_url) as client:
                extraction = AuthorizedSourceExtraction(
                    client, registry_path=registry_path
                ).extract(source.id, source.homepage_url, trigger=request.trigger)
            response = _response(
                request, adapter_kind, "success",
                source_text=extraction.source_text,
                observations=_serialize_observations(extraction.observations),
            )
        else:
            from app.discovery.kaggle import KaggleDiscoveryAdapter

            batch = KaggleDiscoveryAdapter(registry_path=registry_path).discover(
                trigger=request.trigger
            )
            if batch.registry_source_id != source.id:
                return _response(
                    request, adapter_kind, "failed", failure_category="invalid_response"
                )
            candidates = tuple({
                "title": candidate.title,
                "source_url": candidate.source_url,
                "external_id": candidate.external_id,
            } for candidate in batch.candidates)
            response = _response(request, adapter_kind, "success", candidates=candidates)
        # Validate output limits and contract before it reaches stdout.
        serialize_response(response)
        return response
    except RegistryError:
        return _response(
            request, adapter_kind, "unauthorized", failure_category="authorization_denied"
        )
    except WorkerProtocolError:
        return _response(request, adapter_kind, "failed", failure_category="output_limit")
    except Exception:
        # Do not return raw messages, URLs, tracebacks, or possible credentials.
        return _response(request, adapter_kind, "failed", failure_category="adapter_error")


@contextlib.contextmanager
def _suppress_application_output():
    """Suppress Python streams and ordinary descriptor writes in this dedicated worker.

    This is process-wide and must not be used in a multithreaded application server.
    It does not sandbox malicious code that deliberately opens another output channel.
    """
    streams = (sys.stdout, sys.stderr)
    saved = {}
    with open(os.devnull, "w", encoding="utf-8") as sink:
        try:
            for stream in streams:
                stream.flush()
            for descriptor in (1, 2):
                saved[descriptor] = os.dup(descriptor)
                os.dup2(sink.fileno(), descriptor)
            with contextlib.redirect_stdout(sink), contextlib.redirect_stderr(sink):
                yield
        finally:
            # Flush references retained by logging handlers before restoring descriptors.
            try:
                for stream in streams:
                    stream.flush()
                sink.flush()
            finally:
                for descriptor, original in saved.items():
                    try:
                        os.dup2(original, descriptor)
                    finally:
                        os.close(original)


def run(input_stream=None, output_stream=None, error_stream=None) -> int:
    input_stream = input_stream or sys.stdin.buffer
    output_stream = output_stream or sys.stdout.buffer
    error_stream = error_stream or sys.stderr
    raw = input_stream.read(MAX_REQUEST_BYTES + 1)
    try:
        request = parse_request(raw)
    except WorkerProtocolError:
        error_stream.write("worker rejected malformed request\n")
        return 2

    # Discard arbitrary application output. Only fixed, non-sensitive diagnostics are emitted.
    unexpected_failure = False
    with _suppress_application_output():
        try:
            response = execute_request(request)
        except Exception:
            response = _response(
                request, "unresolved", "failed", failure_category="adapter_error"
            )
            unexpected_failure = True
    if unexpected_failure:
        error_stream.write("worker execution failed (adapter_error)\n")
    try:
        output_stream.write(serialize_response(response))
        output_stream.flush()
    except (OSError, WorkerProtocolError):
        error_stream.write("worker could not write a valid response\n")
        return 3
    return 0


def main() -> int:
    return run()


if __name__ == "__main__":
    raise SystemExit(main())

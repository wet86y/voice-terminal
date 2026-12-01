"""Small, offline helpers for resuming simulations and reassessing saved outputs.

Callers retain their own provider and business entry points. Request identity uses
the header-free request body, schema, non-secret options and driver version;
human case names alone never establish that two requests were the same.
"""
from __future__ import annotations

import copy
import hashlib
import json
from pathlib import Path
from typing import Awaitable, Callable, Collection, Mapping
from urllib.parse import parse_qsl, urlsplit


def fingerprint(value: object) -> str:
    # Preserve member order too: schema order and instruction text can affect
    # the provider's actual prefix. Do not hash a sorted approximation of it.
    body = json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def source_version(files: Mapping[str, Path]) -> str:
    """Hash only the driver files named by its caller, without copying a tree."""
    return fingerprint({name: hashlib.sha256(Path(path).read_bytes()).hexdigest()
                        for name, path in sorted(files.items())})


def request_identity(*, payload: object, schema: object, parameters: object,
                     driver_version: str) -> dict:
    """Parameters must be explicit non-secret options, never headers/config."""
    parts = {"payload": fingerprint(payload), "schema": fingerprint(schema),
             "parameters": fingerprint(parameters), "driver": driver_version}
    return {"version": 1, "sha256": fingerprint(parts), **parts}


def endpoint_identity(
    url: str, *,
    behavior_query_keys: Collection[str] = ("api-version", "api_version"),
    credential_query_keys: Collection[str] = ("api_key", "api-key", "access_token", "token"),
) -> list:
    """Identify declared non-secret behavior options without storing credentials.

    Callers must classify additional query keys explicitly. Unknown keys cannot
    silently share an identity, and values of credential keys are never hashed
    or returned. Ambiguous classification is rejected before a request is sent.
    """
    endpoint = urlsplit(url)
    behavior, credentials = set(behavior_query_keys), set(credential_query_keys)
    if behavior & credentials:
        raise ValueError("Endpoint query classification overlaps: behavior and credential keys must be disjoint")
    query = parse_qsl(endpoint.query, keep_blank_values=True)
    unclassified = {name for name, _ in query} - behavior - credentials
    if unclassified:
        raise ValueError(f"Endpoint has {len(unclassified)} unclassified query key(s); explicitly declare "
                         "behavior_query_keys or credential_query_keys (query names and values omitted)")
    options = [[name, value] for name, value in query if name in behavior]
    return [endpoint.scheme, endpoint.hostname, endpoint.port, endpoint.path.rstrip("/"), options]


def read_rows(path: Path, *, require_identity: bool = True) -> list[dict]:
    if not path.exists():
        return []
    rows = []
    for line_number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except ValueError as exc:
            raise ValueError(f"Incomplete simulation record: {path}:{line_number}") from exc
        if not isinstance(row, dict) or (require_identity and not row.get("request_identity")):
            raise ValueError(f"Legacy/unidentified result cannot resume requests: {path}:{line_number}")
        rows.append(row)
    return rows


class ResultJournal:
    """Append attempts; reuse only completed requests with the exact identity."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self.rows = read_rows(self.path)

    def completed(self, job_id: str, identity: dict) -> dict | None:
        for row in reversed(self.rows):
            if (row.get("id") == job_id and row.get("request_identity") == identity
                    and row.get("request_status") == "completed"
                    and not row.get("error") and isinstance(row.get("raw"), str)):
                return row
        return None

    def append(self, row: dict) -> None:
        if not row.get("request_identity"):
            raise ValueError("A new simulation result must have a request identity")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(row, ensure_ascii=False, allow_nan=False) + "\n")
        self.rows.append(copy.deepcopy(row))


async def persist_then_cleanup(journal: ResultJournal, row: dict,
                               cleanup: Callable[[], Awaitable[None]]) -> None:
    """Save the request outcome before cleanup, retaining a separate failure.

    A cleanup failure still raises, but cannot erase a completed paid response
    or mark it as a failed request that would be sent again on resumption.
    """
    persisted = False
    result_row = None
    try:
        journal.append(row)
        result_row = len(journal.rows) - 1
        persisted = True
    finally:
        try:
            await cleanup()
        except Exception as exc:
            diagnostic = {"id": row.get("id"), "request_identity": row.get("request_identity"),
                          "raw_sha256": fingerprint(row.get("raw")),
                          "result_persisted": persisted,
                          "result_row": result_row,
                          "cleanup_error": type(exc).__name__}
            target = journal.path.with_name(journal.path.stem + "-cleanup.jsonl")
            try:
                target.parent.mkdir(parents=True, exist_ok=True)
                with target.open("a", encoding="utf-8") as stream:
                    stream.write(json.dumps(diagnostic, ensure_ascii=False) + "\n")
            except OSError as diagnostic_error:
                exc.add_note(f"Cleanup diagnostic could not be saved ({type(diagnostic_error).__name__}); "
                             f"request result persisted={persisted}")
            if persisted:
                raise
            # If the request journal itself failed, preserve that original
            # exception; cleanup failure remains a separate diagnostic.


def reassess_saved(source: Path, destination: Path, *, assessor: Callable[[dict], dict],
                   assessor_version: str, expectations: Mapping[str, object] | None = None) -> list[dict]:
    """Rejudge raw evidence locally; never overwrite or relabel saved attempts.

    Legacy records may be assessed, but this does not upgrade their identity or
    make them eligible for request resumption. The callback must stay offline.
    """
    if source.resolve() == destination.resolve():
        raise ValueError("Assessment output must differ from the raw result journal")
    if not source.exists():
        raise FileNotFoundError(source)
    assessments = []
    expectation_version = fingerprint(expectations) if expectations is not None else None
    for index, row in enumerate(read_rows(source, require_identity=False)):
        key = row.get("case") or row.get("id")
        expected_available = expectations is not None and key in expectations
        context = {"current_expected": copy.deepcopy(expectations[key]) if expected_available else None,
                   "expectation_version": expectation_version,
                   "expectation_status": "provided" if expected_available else "not_provided"}
        item = {"row": index, "id": row.get("id"),
                "request_identity": row.get("request_identity"),
                "raw_sha256": fingerprint(row.get("raw")),
                "assessor_version": assessor_version,
                "original_expected": copy.deepcopy(row.get("expected")), **context}
        if row.get("error") or row.get("request_status") == "failed":
            item["assessment"] = {"status": "request_failed", "error": row.get("error")}
        else:
            assessment_input = copy.deepcopy(row)
            assessment_input["assessment_context"] = copy.deepcopy(context)
            item["assessment"] = assessor(assessment_input)
        assessments.append(item)
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text(json.dumps(assessments, ensure_ascii=False, indent=2) + "\n",
                           encoding="utf-8")
    return assessments

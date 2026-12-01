from __future__ import annotations

import asyncio
import json

import pytest

from scripts.simulation_results import (
    ResultJournal, endpoint_identity, persist_then_cleanup, request_identity, reassess_saved,
)


def identity(**changes):
    fields = {"payload": {"input": [{"text": "same"}]}, "schema": {"type": "object"},
              "parameters": {"model": "local", "reasoning": "off"}, "driver_version": "v1"}
    fields.update(changes)
    return request_identity(**fields)


@pytest.mark.parametrize("changes", [
    {"payload": {"input": [{"text": "changed"}]}},
    {"schema": {"type": "string"}},
    {"parameters": {"model": "other", "reasoning": "off"}},
    {"parameters": {"model": "local", "reasoning": "low"}},
    {"driver_version": "v2"},
])
def test_changed_input_schema_model_options_or_driver_cannot_resume(tmp_path, changes):
    journal = ResultJournal(tmp_path / "results.jsonl")
    journal.append({"id": "same-name", "request_identity": identity(),
                    "request_status": "completed", "raw": "{}"})
    recovered = ResultJournal(journal.path)
    assert recovered.completed("same-name", identity()) is not None
    assert recovered.completed("same-name", identity(**changes)) is None


def test_failed_and_partial_requests_do_not_count_as_completed(tmp_path):
    journal = ResultJournal(tmp_path / "results.jsonl")
    journal.append({"id": "failed", "request_identity": identity(),
                    "request_status": "failed", "error": "TimeoutError", "raw": "{"})
    journal.append({"id": "error", "request_identity": identity(),
                    "request_status": "completed", "error": "Error", "raw": "{}"})
    assert journal.completed("failed", identity()) is None
    assert journal.completed("error", identity()) is None


def test_legacy_rows_require_explicit_offline_assessment_and_preserve_evidence(tmp_path):
    source = tmp_path / "legacy.jsonl"
    source.write_text(json.dumps({"id": "legacy", "raw": "{}", "schema_valid": False}) + "\n")
    original = source.read_bytes()
    with pytest.raises(ValueError, match="Legacy/unidentified"):
        ResultJournal(source)

    def assessor(row):
        row["raw"] = "mutated callback copy"
        return {"schema_valid": True}

    results = reassess_saved(source, tmp_path / "assessment-v2.json",
                             assessor=assessor, assessor_version="v2")
    assert results[0]["assessment"] == {"schema_valid": True}
    assert results[0]["request_identity"] is None
    assert source.read_bytes() == original
    with pytest.raises(ValueError, match="differ"):
        reassess_saved(source, source, assessor=assessor, assessor_version="v2")


def test_reassessment_does_not_turn_request_failure_into_judged_success(tmp_path):
    source = tmp_path / "results.jsonl"
    source.write_text(json.dumps({"id": "failed", "raw": "{}", "error": "TimeoutError"}) + "\n")
    def should_not_judge(row):
        pytest.fail("Failed requests must stay distinct from assessed output")
    result = reassess_saved(source, tmp_path / "assessment.json",
                            assessor=should_not_judge, assessor_version="v1")
    assert result[0]["assessment"]["status"] == "request_failed"


def test_interrupted_jsonl_is_reported_instead_of_silently_dropped(tmp_path):
    path = tmp_path / "results.jsonl"
    path.write_text('{"id":')
    with pytest.raises(ValueError, match="Incomplete simulation record"):
        ResultJournal(path)


def test_completed_response_is_saved_before_cleanup_failure_and_still_resumes(tmp_path):
    journal = ResultJournal(tmp_path / "results.jsonl")
    row = {"id": "completed", "request_identity": identity(), "request_status": "completed",
           "raw": "{}", "expected": "original"}

    async def failed_close():
        assert ResultJournal(journal.path).completed("completed", identity()) == row
        raise RuntimeError("private cleanup detail")

    with pytest.raises(RuntimeError, match="private cleanup detail"):
        asyncio.run(persist_then_cleanup(journal, row, failed_close))
    assert ResultJournal(journal.path).completed("completed", identity()) == row
    diagnostic = json.loads((tmp_path / "results-cleanup.jsonl").read_text())
    assert diagnostic["result_persisted"] is True
    assert diagnostic["cleanup_error"] == "RuntimeError"
    assert "private cleanup detail" not in json.dumps(diagnostic)
    assert json.loads(journal.path.read_text()) == row


def test_cleanup_also_runs_when_result_persistence_fails_preserving_original_error(tmp_path, monkeypatch):
    journal = ResultJournal(tmp_path / "results.jsonl")
    closed = []
    def append_failure(row):
        raise OSError("result persistence failure")
    async def failed_close():
        closed.append(True)
        raise RuntimeError("cleanup failure")
    monkeypatch.setattr(journal, "append", append_failure)
    with pytest.raises(OSError, match="result persistence failure"):
        asyncio.run(persist_then_cleanup(journal, {"id": "not-saved", "raw": "{}"}, failed_close))
    assert closed == [True]
    diagnostic = json.loads((tmp_path / "results-cleanup.jsonl").read_text())
    assert diagnostic["result_persisted"] is False


def test_concurrent_cleanup_failure_keeps_its_own_result_row(tmp_path):
    journal = ResultJournal(tmp_path / "results.jsonl")

    async def interleave():
        closing, release = asyncio.Event(), asyncio.Event()

        async def slow_failed_close():
            closing.set()
            await release.wait()
            raise RuntimeError("first cleanup failed")

        async def close_ok():
            pass

        def row(job_id):
            return {"id": job_id, "request_identity": identity(),
                    "request_status": "completed", "raw": "{}"}

        first = asyncio.create_task(persist_then_cleanup(journal, row("first"), slow_failed_close))
        await closing.wait()
        await persist_then_cleanup(journal, row("second"), close_ok)
        release.set()
        with pytest.raises(RuntimeError, match="first cleanup failed"):
            await first

    asyncio.run(interleave())
    diagnostic = json.loads((tmp_path / "results-cleanup.jsonl").read_text())
    assert [row["id"] for row in journal.rows] == ["first", "second"]
    assert diagnostic["id"] == "first" and diagnostic["result_row"] == 0


def test_reassessment_versions_current_expectation_without_changing_original(tmp_path):
    source = tmp_path / "results.jsonl"
    source.write_text(json.dumps({"id": "case:1", "case": "case", "raw": "{}",
                                  "expected": "original expectation"}) + "\n")
    original = source.read_bytes()

    def assessor(row):
        assert row["expected"] == "original expectation"
        return {"received_current_expected": row["assessment_context"]["current_expected"]}

    first = reassess_saved(source, tmp_path / "assessment-1.json", assessor=assessor,
                           assessor_version="oracle-v2", expectations={"case": "corrected expectation"})
    second = reassess_saved(source, tmp_path / "assessment-2.json", assessor=assessor,
                            assessor_version="oracle-v2", expectations={"case": "another correction"})
    assert first[0]["original_expected"] == "original expectation"
    assert first[0]["current_expected"] == "corrected expectation"
    assert first[0]["assessment"]["received_current_expected"] == "corrected expectation"
    assert first[0]["expectation_version"] != second[0]["expectation_version"]
    assert first[0]["assessor_version"] == "oracle-v2"
    assert source.read_bytes() == original


def test_missing_reassessment_source_is_not_reported_as_empty_success(tmp_path):
    target = tmp_path / "assessment.json"
    with pytest.raises(FileNotFoundError):
        reassess_saved(tmp_path / "missing.jsonl", target, assessor=lambda row: {}, assessor_version="v1")
    assert not target.exists()


def test_endpoint_identity_preserves_explicit_api_versions_without_secret_query_values():
    endpoint = endpoint_identity("https://user:password@local.invalid/v1?api-version=one&api_key=secret#fragment")
    assert endpoint == ["https", "local.invalid", None, "/v1", [["api-version", "one"]]]
    assert endpoint != endpoint_identity("https://local.invalid/v1?api-version=two&api_key=secret")
    assert endpoint == endpoint_identity("https://other:changed@local.invalid/v1?api-version=one&api_key=changed")
    assert endpoint_identity("https://local.invalid/v1?api_version=one")[-1] == [["api_version", "one"]]


def test_endpoint_identity_rejects_unclassified_query_before_it_can_be_reused():
    with pytest.raises(ValueError, match="unclassified query") as raised:
        endpoint_identity("https://local.invalid/v1?deployment=blue-private&api_key=private-key")
    assert "blue-private" not in str(raised.value) and "private-key" not in str(raised.value)
    assert "deployment" not in str(raised.value)


def test_endpoint_identity_explicit_query_classification_separates_deployments_and_omits_credentials():
    options = {"behavior_query_keys": ("api-version", "deployment"),
               "credential_query_keys": ("api_key", "service_credential")}
    first = endpoint_identity(
        "https://local.invalid/v1?api-version=one&deployment=blue&api_key=private&service_credential=private-service", **options)
    second = endpoint_identity(
        "https://local.invalid/v1?api-version=one&deployment=green&api_key=private&service_credential=private-service", **options)
    assert identity(parameters={"endpoint": first}) != identity(parameters={"endpoint": second})
    assert first[-1] == [["api-version", "one"], ["deployment", "blue"]]
    assert "private" not in json.dumps(first) and "service_credential" not in json.dumps(first)
    with pytest.raises(ValueError, match="classification overlaps"):
        endpoint_identity("https://local.invalid/v1?deployment=private",
                          behavior_query_keys=("deployment",), credential_query_keys=("deployment",))

from voice_terminal.providers.deepseek import DeepSeekClient
from voice_terminal.session.context_frames import ContextFrame, ContextLane


def test_summary_profile_has_no_speech_contract_and_preserves_summary_lane():
    schema = {"type": "object", "properties": {"summary": {"type": "string"}},
              "required": ["summary"], "additionalProperties": False}
    payload = DeepSeekClient._responses_payload([
        ContextFrame.make(ContextLane.STATIC_INSTRUCTIONS, "system", "压缩历史资料"),
        ContextFrame.make(ContextLane.SUMMARY, "system", "先前摘要"),
        ContextFrame.make(ContextLane.HISTORY, "user", "原话"),
    ], model="deepseek-flash", schema=schema, schema_name="context_summary",
        reasoning_effort="low", max_output_tokens=100, voice_protocol=False)
    assert payload["instructions"] == "压缩历史资料"
    assert payload["reasoning"]["effort"] == "low"
    assert payload["text"]["format"]["strict"] is True
    assert payload["text"]["format"]["schema"] == schema
    assert [row["content"][0]["text"] for row in payload["input"]] == ["先前摘要", "原话"]

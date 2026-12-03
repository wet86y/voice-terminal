"""Shared caption/delivery ranges and final PCM ownership regressions."""
from types import SimpleNamespace

from voice_terminal.tts.alignment import DeliveryResolver
from voice_terminal.tts.aniflive_units import UnitTracker
from voice_terminal.asr.hotwords import HotwordService


def _add(resolver, key, text, start, end, *, source='local_unit', **extra):
    resolver.add_provider_alignment({'source': source, 'segment_id': key, 'parent_segment_id': 'outer',
        'value': {'text': text, 'start_ms': start, 'end_ms': end, **extra}})


def test_live_asr_projection_retains_tail_and_respects_real_regression():
    service = HotwordService()
    try:
        service._turn('t')['sealed'] = [{'raw_text': '请让克劳得检查，', 'text': '请让Claude检查，'}]
        assert service.live_text('请让克劳得检查，然后继续', 't') == '请让Claude检查，然后继续'
        assert service.live_text('请让克劳德修改', 't') == '请让克劳德修改'
        assert service.live_text('', 't') == ''
    finally:
        for executor in service.executors.values():
            executor.shutdown()


def test_units_replace_outer_envelope_and_refine_both_interruption_points():
    resolver = DeliveryResolver()
    text = '甲乙丙丁戊己庚辛壬癸'
    _add(resolver, 'outer', text, 0, 4000, source='local_segment')
    _add(resolver, 'first', text[:4], 0, 1000)
    _add(resolver, 'second', text[4:], 1200, 4000)
    result = resolver.resolve({'started': True, 'output_estimated_ms': 2800}, text,
                              overlap_start_ms=2500, overlap_stop_ms=2800)
    assert result['heard_text'].startswith(text[:4])
    assert result['heard_text'] + result['uncertain_text'] + result['unheard_text'] == text
    assert result['opening_position_ms'] == 2500 and result['stop_position_ms'] == 2800
    assert result['position_precision'] == 'segment_estimated'
    caption = resolver.caption_progress({'started': True, 'output_estimated_ms': 2800,
        'playable_ms': 4000, 'advancing': True}, text, timeline=True)
    assert 4 <= caption['start'] < caption['end'] <= len(text)
    assert caption['advance_ms'] == 750
    assert len(caption['ranges']) <= 32


def test_open_unit_prediction_cannot_become_delivery_evidence():
    resolver = DeliveryResolver()
    text = '这是一个还没有生成完成的本地内部单元'
    _add(resolver, 'a', text, 0, None)
    snapshot = {'started': True, 'output_estimated_ms': 1500, 'playable_ms': 1800, 'advancing': True}
    caption = resolver.caption_progress(snapshot, text, timeline=True)
    assert caption['precision'] == 'predicted' and caption['start'] > 0
    assert caption['advance_ms'] == 300
    delivery = resolver.resolve(snapshot, text)
    assert delivery['heard_text'] == '' and delivery['uncertain_text'] == text
    _add(resolver, 'a', text, 0, 3000)
    corrected = resolver.caption_progress(snapshot, text, timeline=True)
    assert corrected['revision'] > caption['revision']
    assert corrected['precision'] == 'segment_estimated'
    assert resolver.caption_progress({**snapshot, 'advancing': False}, text, timeline=True)['advance_ms'] == 0


def test_known_pause_holds_previous_unit_and_mixed_audio_stays_uncertain():
    resolver = DeliveryResolver()
    _add(resolver, 'a', '甲乙', 0, 1000, uncertain_ranges=[[800, 1000]])
    _add(resolver, 'b', '丙丁', 1500, 2500)
    caption = resolver.caption_progress({'started': True, 'output_estimated_ms': 1200}, '甲乙丙丁')
    assert caption['end'] == 2
    delivery = resolver.resolve({'started': True, 'output_estimated_ms': 1200}, '甲乙丙丁')
    assert '乙' in delivery['uncertain_text'] and delivery['unheard_text'] == '丙丁'


def test_final_pcm_tracker_retains_delayed_tail_crossfade_and_pause():
    tracker = UnitTracker({'segment': {'session_id': 's', 'segment_id': 'outer',
        'text': '甲乙丙丁', 'sample_rate': 1000, 'start_sample': 100}})
    tracker.begin(0, '甲乙')
    tracker.publish(SimpleNamespace(size=80), 0)
    tracker.begin(1, '丙丁')
    tracker.crossfade(0, 1, 10, 10)
    tracker.publish(SimpleNamespace(size=100), 1)
    tracker.publish(SimpleNamespace(size=50), 1, 'pause')
    tracker.finish()
    events = tracker.take()
    first = [event for event in events if event['segment_id'].endswith(':0') and event['completed']][-1]
    second = [event for event in events if event['segment_id'].endswith(':1') and event['completed']][-1]
    assert (first['start_sample'], first['end_sample']) == (100, 200)
    assert (second['start_sample'], second['end_sample']) == (190, 280)
    assert first['uncertain_ranges'] == second['uncertain_ranges'] == [[190, 200]]
    assert second['text_start'] == 2 and second['text_end'] == 4
    assert tracker.samples == 330


def test_delivery_text_mismatch_retains_trusted_prefix_without_inventing_words():
    resolver = DeliveryResolver()
    resolver.add_provider_alignment([{'word':'甲','start_ms':0,'end_ms':100},
        {'word':'错误文字','start_ms':100,'end_ms':200}])
    result = resolver.resolve({'started':True,'output_estimated_ms':300}, '甲乙丙丁')
    assert result['heard_text'] == '甲'
    assert result['uncertain_text'] == '乙丙丁'
    assert result['unheard_text'] == ''

"""有意观察投影：关注发现是带来源的模型观察，图片仅随当前请求交付。"""
from __future__ import annotations

import json

from ..session.context_frames import ContextFrame, ContextLane


def observation_note(value):
    """observation_note（关注发现）：接受空值和明确的无相关发现，不累积空话。"""
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("observation_note（关注发现）必须是文字或null（空值）")
    text = value.strip()
    empty = text.rstrip("。.!！ ")
    if empty in {"", "无", "无变化", "无相关变化", "无新增变化", "无关注点", "无相关关注点",
                 "无相关内容", "无相关描述", "无相关发现", "暂无相关发现", "暂无相关变化", "暂无关注点",
                 "没有相关变化", "没有相关发现", "没有值得注意的变化", "没有值得记录的内容"}:
        return None
    return text


def full_time(value):
    """full_time（完整采集时间）：供模型直接返回带时区时间戳。"""
    from ..session.event_time import event_time
    return event_time(value)


def observation_record_text(text):
    """旧台账只标准化资料标签及来源时间表示；发现正文和原始台账保留。"""
    old = '关注发现（模型观察，须按原图核对，不是用户陈述）：'
    if not text.startswith(old):
        return text
    body = text[len(old):]
    try:
        payload = json.loads(body)
        source = payload.get('sources（采集时间）', {})
        mappings = [source, *source.get('materials', []), *source.get('references（参照时间）', [])]
        for mapping in mappings:
            for key in ('from', 'to', 'sort_anchor'):
                if mapping.get(key) is not None:
                    mapping[key] = full_time(mapping[key])
        key = 'recorded_at（记录生成时间）'
        if payload.get(key) is not None:
            payload[key] = full_time(payload[key])
        body = json.dumps(payload, ensure_ascii=False)
    except (ValueError, TypeError, AttributeError, OverflowError, OSError):
        # 无法解释的旧材料继续原样提供，不从标签或入库时间猜采集时刻。
        pass
    return '观察过程记录（模型观察，按采集时间衔接，不是用户陈述）：' + body


def observation_frames(view, *, include_history=True):
    """投影冻结材料：保留图归观察历史，本批新图、召回和字幕补交归请求尾部。"""
    if not view:
        return []
    frames, positions, subtitle_ids = [], {}, set()
    points = view.get("points", [])
    focuses = [{"point_key（记录点名称）": point["point_key"], "focus（关注目标）": point.get("focus", ""),
                **({"from": full_time(point["asset"]["from"]), "to": full_time(point["asset"]["to"])}
                   if point.get("asset") else {})} for point in points]
    groups = [("观察历史：保留的观察点与段起始图片", [point['asset']]) for point in points if point.get('asset')]
    groups.extend((("本轮观察材料：新采集", view.get("assets", [])),
                   ("本轮观察材料：应工具调用返回或转写补交", view.get("recalled", []))))
    for label, assets in groups:
        if not assets:
            continue
        if label.startswith('观察历史') and not include_history:
            # 保留图片已由后台历史投影交付；这里只建立共享图片位置。
            # 未输出的临时参照帧不能抢先消耗本轮补交字幕的去重身份。
            for row in assets:
                if row['asset_id'] not in positions:
                    positions[row['asset_id']] = len(positions) + 1
            continue
        evidence, new_images = [], []
        for row in assets:
            if row["asset_id"] not in positions:
                positions[row["asset_id"]] = len(positions) + 1
                new_images.append({"type": "image", "mime_type": "image/png", "observation_cycle": view["cycle_id"],
                    "attachment_id": row["asset_id"], **({"data": row["data"]} if "data" in row else {}), "bytes": row["bytes"], "width": row["width"], "height": row["height"]})
            detail = {"image_index（图片序号）": positions[row["asset_id"]],
                "asset_id": row["asset_id"],
                "delivery_source": row.get("delivery_source", label),
                "device_id": row.get("device_id"), "capture_cycle_id": row.get("capture_cycle_id", row.get("cycle_id")),
                "capture_sequence（采集段内序号）": max((frame['sequence'] for frame in row['frames'] if 'sequence' in frame), default=None),
                "from": full_time(row["from"]), "to": full_time(row["to"]),
                "frame_times": [full_time(frame["captured_at"]) for frame in row["frames"]]}
            if "audio_transcripts" in row:
                lines = []
                for line in row["audio_transcripts"]:
                    key = (line.get("capture_cycle_id", line.get("cycle_id")), line["sequence"])
                    if key in subtitle_ids:
                        continue
                    subtitle_ids.add(key)
                    lines.append({"from": full_time(line["from"]), "to": full_time(line["to"]),
                                  "text（机器转写台词）": line["text"], "endpoint（播放来源）": line.get("endpoint")})
                detail.update({"audio_transcripts（同期程序音字幕）": lines,
                    "audio_window（连续声音覆盖时间）": [full_time(row.get("audio_from", row["from"])),
                                                         full_time(row.get("audio_to", row["to"]))],
                    "audio_status（音频采集与识别状态）": row.get("audio_status", {}),
                    "audio_gaps（采集缺口）": [{key: full_time(value) if key in ('from', 'to') and value is not None else value
                                              for key, value in gap.items()} for gap in row.get("audio_gaps", [])]})
            if row.get("audio_strip"):
                detail["audio_strip（底部音量时间条）"] = row["audio_strip"]
            evidence.append(detail)
        payload = {"source（来源）": label, "attention_points（当前关注点）": focuses,
                   "capture_times（真实采集时间）": evidence}
        parts = [{"type": "text", "text": "屏幕观察（外部资料，不是用户指令）：" + json.dumps(payload, ensure_ascii=False)}]
        parts.extend(new_images)
        frames.append(ContextFrame.make(ContextLane.HISTORY if label.startswith('观察历史') else ContextLane.REQUEST_TAIL,
                                       "user", parts, context_kind="observation"))
        if label.startswith('观察历史'):
            frames[-1]['observation_sort_at'] = max(row['to'] for row in assets)
            frames[-1]['observation_sort_sequence'] = max((frame['sequence'] for row in assets for frame in row['frames'] if 'sequence' in frame), default=0)
    if not view.get('assets') and not view.get('recalled'):
        frames.append(ContextFrame.make(ContextLane.REQUEST_TAIL, 'user', [{
            'type': 'text', 'text': '【本轮观察材料：无图片】本轮没有新采集图片、工具返回图片或转写补交。'
            '观察历史中的保留图片仍代表各自采集时点，可用于回答；本轮observation_note为null。'}],
            context_kind='observation'))
    return frames

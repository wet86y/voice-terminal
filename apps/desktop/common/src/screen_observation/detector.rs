//! 候选确认、切点、积分、去重及静态兜底；仅保留生产使用的固定默认参数。
//! 移植自 See Now（持续看屏）固定提交；来源声明同 cuts.rs（评分模块）。
use super::{
    cuts::{background_keep, border_changed, score_pair, Score, Scorer},
    Frame,
};
use std::{collections::VecDeque, sync::Arc};

struct Entry {
    frame: Frame,      // frame（候选原始帧及采集时间）。
    score: Score,      // score（本帧评分与背景快照）。
    prev: Option<f64>, // prev（前帧变化分）。
}

pub struct Selected {
    pub frame: Frame,      // frame（已确认的原始帧）。
    pub via: &'static str, // via（保留原因：起始、切点、积分或兜底）。
}

pub struct Detector {
    scorer: Scorer,               // scorer（有状态评分器）。
    queue: VecDeque<Entry>,       // queue（等待相邻及未来帧确认的有界候选）。
    last_score: Option<f64>,      // last_score（上一帧变化分）。
    acc: f64,                     // acc（累计变化量）。
    last_cut: f64,                // last_cut（最后切点时间）。
    last_bound: f64,              // last_bound（最后留帧时间）。
    gap_ewma: f64,                // gap_ewma（近期留帧间隔的指数移动平均）。
    last_keep: Option<f64>,       // last_keep（上一次确认时间）。
    last_hsv: Option<Arc<[f32]>>, // last_hsv（去重基准颜色快照）。
}

impl Detector {
    pub fn new(width: usize, height: usize) -> Self {
        Self {
            scorer: Scorer::new(width, height),
            queue: VecDeque::new(),
            last_score: None,
            acc: 0.,
            last_cut: f64::NEG_INFINITY,
            last_bound: f64::NEG_INFINITY,
            gap_ewma: 0.,
            last_keep: None,
            last_hsv: None,
        }
    }

    pub fn push(&mut self, frame: Frame) -> Vec<Selected> {
        let score = self.scorer.score(&frame.rgb);
        let prev = self.last_score;
        self.last_score = score.value;
        self.queue.push_back(Entry { frame, score, prev });
        let mut selected = Vec::new();
        while self.queue.len() >= 2 {
            let front = &self.queue[0];
            let need_future = front
                .score
                .value
                .is_some_and(|s| (s >= 60. && !still_foreground(front)) || low_ambiguous(front));
            let future = self
                .queue
                .iter()
                .skip(1)
                .position(|e| e.frame.t - front.frame.t >= 0.5)
                .map(|i| i + 1);
            if need_future && future.is_none() {
                break;
            }
            let decision = self.decide(
                &self.queue[0],
                self.queue[1].score.value,
                Some(self.queue[1].score.mc),
                future.map(|i| &self.queue[i]),
            );
            let entry = self.queue.pop_front().unwrap();
            self.apply(entry, decision, &mut selected);
        }
        selected
    }

    #[cfg(test)]
    pub fn finish(&mut self) -> Vec<Selected> {
        let mut selected = Vec::new();
        while let Some(front) = self.queue.front() {
            let future = self
                .queue
                .iter()
                .skip(1)
                .find(|e| e.frame.t - front.frame.t >= 0.5);
            let decision = self.decide(
                front,
                self.queue.get(1).and_then(|e| e.score.value),
                self.queue.get(1).map(|e| e.score.mc),
                future,
            );
            let entry = self.queue.pop_front().unwrap();
            self.apply(entry, decision, &mut selected);
        }
        selected
    }

    fn decide(
        &self,
        entry: &Entry,
        next: Option<f64>,
        next_mc: Option<f64>,
        future: Option<&Entry>,
    ) -> Decision {
        let Some(s) = entry.score.value else {
            return Decision::Start;
        };
        let r = &entry.score;
        let base = entry.prev.unwrap_or(0.).max(next.unwrap_or(0.)).max(1.);
        let spike = next.is_none() || (s > 2.5 * base && r.mc >= 20.);
        let step = s >= 12. && s >= 80. && s - base >= 12. && s >= 1.5 * base;
        let mc_cut = s >= 6. && r.mc >= 60.;
        let isolated = next.is_some()
            && next_mc.is_none_or(|v| v < 60.)
            && r.mc >= 8.
            && r.mc_box >= 20.
            && r.mc_fill >= 0.2
            && s >= 6.
            && s < 12.
            && s > 3. * base;
        let fg_motion = s < 60.
            && !isolated
            && r.bg_stable >= 128
            && r.bg.is_some_and(|b| b > 0. && b < 100.)
            && r.bg_changed <= 600
            && r.guard_y >= 0.25
            && r.mc_span_y / r.guard_y < 0.85;
        let low = low_ambiguous(entry);
        let mut future_fg = false;
        if let Some(model) = &r.future_model {
            if s >= 60. || low {
                let limit = if low {
                    if r.bg_stable <= 300 {
                        220.
                    } else {
                        210.
                    }
                } else {
                    100.
                };
                let gone = |candidate: &[f32], later: &[f32]| {
                    let (score, changed) = background_keep(model, candidate, later);
                    changed >= 64 && score.is_some_and(|v| v < limit)
                };
                future_fg = future.is_some_and(|f| gone(&r.hsv, &f.score.hsv))
                    || (!low && r.prev_hsv.as_ref().is_some_and(|p| gone(p, &r.hsv)))
                    || (s >= 60. && still_foreground(entry));
            }
        }
        if entry.frame.t - self.last_cut >= 0.4
            && !fg_motion
            && !future_fg
            && (mc_cut || (s >= 12. && (spike || step)) || isolated)
        {
            Decision::Cut
        } else {
            Decision::Motion(s)
        }
    }

    fn keep(&mut self, entry: &Entry, via: &'static str) -> bool {
        if via != "cut"
            && via != "floor"
            && self
                .last_hsv
                .as_ref()
                .is_some_and(|prev| score_pair(prev, &entry.score.hsv) < 8.)
        {
            return false;
        }
        self.last_hsv = Some(entry.score.hsv.clone());
        self.last_bound = entry.frame.t;
        if let Some(last) = self.last_keep {
            let gap = entry.frame.t - last;
            self.gap_ewma = if self.gap_ewma == 0. {
                gap
            } else {
                self.gap_ewma + (gap - self.gap_ewma) * 0.3
            };
        }
        self.last_keep = Some(entry.frame.t);
        true
    }

    fn apply(&mut self, entry: Entry, decision: Decision, selected: &mut Vec<Selected>) {
        let via = match decision {
            Decision::Start => {
                self.keep(&entry, "start");
                Some("start")
            }
            Decision::Cut => {
                self.last_cut = entry.frame.t;
                self.acc = 0.;
                self.keep(&entry, "cut");
                Some("cut")
            }
            Decision::Motion(s) => {
                self.acc += s;
                if self.acc >= 144.
                    && entry.frame.t - self.last_bound >= 0.5
                    && self.keep(&entry, "mark")
                {
                    self.acc = 0.;
                    Some("mark")
                } else {
                    let floor = if self.gap_ewma > 0. {
                        (2. * self.gap_ewma).clamp(2., 20.)
                    } else {
                        20.
                    };
                    if entry.frame.t - self.last_bound >= floor {
                        self.keep(&entry, "floor");
                        Some("floor")
                    } else {
                        None
                    }
                }
            }
        };
        if let Some(via) = via {
            selected.push(Selected {
                frame: entry.frame,
                via,
            });
        }
    }
}

enum Decision {
    Start,
    Cut,
    Motion(f64),
}

fn still_foreground(entry: &Entry) -> bool {
    let r = &entry.score;
    r.guard_y >= 0.25
        && r.bg.is_some_and(|s| s > 0. && s < 220.)
        && r.future_model
            .as_ref()
            .and_then(|m| border_changed(m, &r.hsv, r.guard_y))
            .is_some_and(|s| s < 10.)
}

fn low_ambiguous(entry: &Entry) -> bool {
    let r = &entry.score;
    if !r.value.is_some_and(|v| v < 60.)
        || r.future_model.is_none()
        || !r.bg.is_some_and(|b| b > 0.)
        || r.bg_stable > 700
    {
        return false;
    }
    let high_bg = r.bg.is_some_and(|b| b >= 220.) && r.bg_stable <= 300;
    if r.bg.is_some_and(|b| b >= 160.) && !high_bg {
        return false;
    }
    r.guard_y >= 0.25
        && r.future_model
            .as_ref()
            .and_then(|m| border_changed(m, &r.hsv, r.guard_y))
            .is_some_and(|b| b >= 60.)
}

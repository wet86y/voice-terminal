//! See Now（持续看屏）0.2.6 评分算法的原生移植。
//! 来源固定提交 59c4d1a1b4bab0f6efec896f8bed578c352aca23；许可证及声明见 vendor（上游来源）目录。
//! 只实现客户端实际使用的默认口径：12 帧/秒、绝对差、亮度补偿和半径 4 的运动守卫。
use std::{collections::VecDeque, sync::Arc};

pub const SCAN_W: usize = 64; // SCAN_W（评分网格宽度）。
pub const SCAN_H: usize = 36; // SCAN_H（评分网格高度）。
const CELLS: usize = SCAN_W * SCAN_H; // CELLS（网格数量）。
type Hsv = Arc<[f32]>; // Hsv（色相、饱和度、亮度快照）；与原 Float32Array（单精度数组）一致。

pub struct Model {
    median: Vec<f32>, // median（参考背景的逐通道中位数）。
}

pub struct Score {
    pub value: Option<f64>,          // value（归一化变化分）。
    pub mc: f64,                     // mc（运动补偿后变化占比，0至255）。
    pub mc_box: f64,                 // mc_box（变化包围框面积刻度）。
    pub mc_fill: f64,                // mc_fill（包围框填充比例）。
    pub mc_span_y: f64,              // mc_span_y（变化高度比例）。
    pub guard_y: f64,                // guard_y（前景守卫使用的有效高度）。
    pub bg: Option<f64>,             // bg（稳定背景变化分）。
    pub bg_stable: usize,            // bg_stable（稳定背景格数）。
    pub bg_changed: usize,           // bg_changed（变化的稳定背景格数）。
    pub future_model: Option<Model>, // future_model（未来帧确认的参考背景）。
    pub prev_hsv: Option<Hsv>,       // prev_hsv（上一帧颜色快照）。
    pub hsv: Hsv,                    // hsv（当前帧颜色快照）。
}

fn diff(a: &[f32], b: &[f32], pa: usize, pb: usize) -> f64 {
    let dh = (a[pa] as f64 - b[pb] as f64).abs();
    let weight = (a[pa + 1] as f64).min(b[pb + 1] as f64) / 255.;
    (dh.min(255. - dh) * weight
        + (a[pa + 1] as f64 - b[pb + 1] as f64).abs()
        + (a[pa + 2] as f64 - b[pb + 2] as f64).abs())
        / 3.
}

pub fn score_pair(a: &[f32], b: &[f32]) -> f64 {
    // 保留原实现的运算顺序；存储为单精度，算术与累加用双精度。
    let mut sum = 0.;
    for p in (0..a.len()).step_by(3) {
        let dh = (b[p] as f64 - a[p] as f64).abs();
        let weight = (b[p + 1] as f64).min(a[p + 1] as f64) / 255.;
        sum += dh.min(255. - dh) * weight
            + (b[p + 1] as f64 - a[p + 1] as f64).abs()
            + (b[p + 2] as f64 - a[p + 2] as f64).abs();
    }
    sum / a.len() as f64
}

fn grid_hsv(rgb: &[u8], width: usize, height: usize) -> Hsv {
    let mut out = vec![0f32; CELLS * 3];
    let sx = width as f64 / SCAN_W as f64;
    let sy = height as f64 / SCAN_H as f64;
    for gy in 0..SCAN_H {
        let y0 = ((gy as f64 + 0.25) * sy) as usize;
        let y1 = ((gy as f64 + 0.75) * sy) as usize;
        for gx in 0..SCAN_W {
            let x0 = ((gx as f64 + 0.25) * sx) as usize;
            let x1 = ((gx as f64 + 0.75) * sx) as usize;
            let positions = [
                (y0 * width + x0) * 3,
                (y0 * width + x1) * 3,
                (y1 * width + x0) * 3,
                (y1 * width + x1) * 3,
            ];
            let mut color = [0.; 3];
            for ch in 0..3 {
                color[ch] = positions.iter().map(|p| rgb[p + ch] as f64).sum::<f64>() * 0.25 / 255.;
            }
            let [r, g, b] = color;
            let max = r.max(g).max(b);
            let min = r.min(g).min(b);
            let d = max - min;
            let mut h = 0.;
            if d != 0. {
                h = if max == r {
                    ((g - b) / d) % 6.
                } else if max == g {
                    (b - r) / d + 2.
                } else {
                    (r - g) / d + 4.
                };
                h *= 60.;
                if h < 0. {
                    h += 360.;
                }
            }
            let p = (gy * SCAN_W + gx) * 3;
            out[p] = ((h / 360.) * 255.) as f32;
            out[p + 1] = (if max == 0. { 0. } else { (d / max) * 255. }) as f32;
            out[p + 2] = (max * 255.) as f32;
        }
    }
    out.into()
}

fn guard_height(hsv: &[f32]) -> f64 {
    let dark = |y: usize| {
        let values = (0..SCAN_W).map(|x| hsv[(y * SCAN_W + x) * 3 + 2] as f64);
        let sum = values.clone().sum::<f64>();
        values.fold(0f64, f64::max) < 24. && sum / (SCAN_W as f64) < 12.
    };
    let mut top = 0;
    let mut bottom = 0;
    while top < SCAN_H && dark(top) {
        top += 1;
    }
    while top + bottom < SCAN_H && dark(SCAN_H - 1 - bottom) {
        bottom += 1;
    }
    let ratio = (SCAN_H - top - bottom) as f64 / SCAN_H as f64;
    if ratio >= 0.25 {
        return ratio;
    }
    let bright = (9..27).any(|y| (0..SCAN_W).any(|x| hsv[(y * SCAN_W + x) * 3 + 2] >= 48.));
    if bright {
        1.
    } else {
        ratio
    }
}

fn motion(prev: &[f32], cur: &[f32]) -> (f64, f64, f64, f64) {
    let (mut count, mut min_x, mut min_y, mut max_x, mut max_y) = (0, SCAN_W, SCAN_H, 0, 0);
    for y in 0..SCAN_H {
        for x in 0..SCAN_W {
            let p = (y * SCAN_W + x) * 3;
            let mut matched = diff(cur, prev, p, p) <= 15.;
            if !matched {
                'search: for dy in -4isize..=4 {
                    let yy = y as isize + dy;
                    if !(0..SCAN_H as isize).contains(&yy) {
                        continue;
                    }
                    for dx in -4isize..=4 {
                        let xx = x as isize + dx;
                        if !(0..SCAN_W as isize).contains(&xx) || (dx == 0 && dy == 0) {
                            continue;
                        }
                        if diff(cur, prev, (yy as usize * SCAN_W + xx as usize) * 3, p) <= 15. {
                            matched = true;
                            break 'search;
                        }
                    }
                }
            }
            if !matched {
                count += 1;
                min_x = min_x.min(x);
                min_y = min_y.min(y);
                max_x = max_x.max(x);
                max_y = max_y.max(y);
            }
        }
    }
    if count == 0 {
        return (0., 0., 0., 0.);
    }
    let w = max_x - min_x + 1;
    let h = max_y - min_y + 1;
    (
        count as f64 / CELLS as f64 * 255.,
        (w * h) as f64 / CELLS as f64 * 255.,
        count as f64 / (w * h) as f64,
        h as f64 / SCAN_H as f64,
    )
}

fn background(
    history: &VecDeque<Hsv>,
    cur: &[f32],
    with_model: bool,
) -> (Option<f64>, usize, usize, Option<Model>) {
    let mut median = if with_model {
        vec![0.; CELLS * 3]
    } else {
        Vec::new()
    };
    let mut values = vec![0f32; history.len()];
    let (mut stable, mut changed) = (0, 0);
    for c in 0..CELLS {
        let p = c * 3;
        let mut range = 0f64;
        let mut med = [0f32; 3];
        for ch in 0..3 {
            for (i, frame) in history.iter().enumerate() {
                values[i] = frame[p + ch];
            }
            values.sort_unstable_by(f32::total_cmp);
            med[ch] = values[history.len() / 2];
            range = range.max(values[values.len() - 1] as f64 - values[0] as f64);
            if with_model {
                median[p + ch] = med[ch];
            }
        }
        if range > 24. {
            continue;
        }
        stable += 1;
        if diff(cur, &med, p, 0) > 15. {
            changed += 1;
        }
    }
    let score = (stable > 0).then(|| changed as f64 / stable as f64 * 255.);
    (
        score,
        stable,
        changed,
        with_model.then_some(Model { median }),
    )
}

pub fn background_keep(model: &Model, candidate: &[f32], future: &[f32]) -> (Option<f64>, usize) {
    let (mut changed, mut kept) = (0, 0);
    // 与上游一致：确认时检查所有格，而非只检查参考模型里的稳定格。
    for p in (0..CELLS * 3).step_by(3) {
        if diff(candidate, &model.median, p, p) > 15. {
            changed += 1;
            if diff(future, &model.median, p, p) > 15. {
                kept += 1;
            }
        }
    }
    (
        (changed > 0).then(|| kept as f64 / changed as f64 * 255.),
        changed,
    )
}

pub fn border_changed(model: &Model, candidate: &[f32], active_y: f64) -> Option<f64> {
    if active_y < 0.25 {
        return None;
    }
    let bar = if active_y >= 0.999 {
        0
    } else {
        ((1. - active_y) * SCAN_H as f64 / 2.).round() as usize
    };
    let thick = 4.min((SCAN_H - bar * 2) / 4).max(1);
    let y0 = bar + thick;
    let y1 = SCAN_H - bar - thick;
    if y1 <= y0 {
        return None;
    }
    let (mut count, mut changed) = (0, 0);
    for y in bar..SCAN_H - bar {
        for x in 0..SCAN_W {
            if y >= y0 && y < y1 && x >= thick && x < SCAN_W - thick {
                continue;
            }
            count += 1;
            if diff(
                candidate,
                &model.median,
                (y * SCAN_W + x) * 3,
                (y * SCAN_W + x) * 3,
            ) > 15.
            {
                changed += 1;
            }
        }
    }
    (count > 0).then(|| changed as f64 / count as f64 * 255.)
}

pub struct Scorer {
    width: usize,              // width（输入画布宽度）。
    height: usize,             // height（输入画布高度）。
    prev: Option<Hsv>,         // prev（前帧颜色快照）。
    history: VecDeque<Hsv>,    // history（六帧背景窗口）。
    reference: VecDeque<Hsv>,  // reference（二十四帧参考窗口）。
    rows: Vec<[f32; SCAN_H]>,  // rows（黑边窗口逐行亮度和）。
    peaks: Vec<[f32; SCAN_H]>, // peaks（黑边窗口逐行峰值）。
    slot: usize,               // slot（滚动写入位置）。
    frames: usize,             // frames（窗口已有帧数）。
}

impl Scorer {
    pub fn new(width: usize, height: usize) -> Self {
        Self {
            width,
            height,
            prev: None,
            history: VecDeque::new(),
            reference: VecDeque::new(),
            rows: vec![[0.; SCAN_H]; 24],
            peaks: vec![[0.; SCAN_H]; 24],
            slot: 0,
            frames: 0,
        }
    }

    fn normalization(&mut self, hsv: &[f32]) -> (f64, f64) {
        let slot = self.slot;
        for y in 0..SCAN_H {
            let values = (0..SCAN_W).map(|x| hsv[(y * SCAN_W + x) * 3 + 2] as f64);
            self.rows[slot][y] = values.clone().sum::<f64>() as f32;
            self.peaks[slot][y] = values.fold(0f64, f64::max) as f32;
        }
        self.slot = (slot + 1) % 24;
        self.frames = (self.frames + 1).min(24);
        let mut sums = [0f32; SCAN_H];
        let mut peaks = [0f32; SCAN_H];
        for y in 0..SCAN_H {
            sums[y] = (0..self.frames)
                .map(|k| self.rows[k][y] as f64)
                .sum::<f64>() as f32;
            peaks[y] = (0..self.frames)
                .map(|k| self.peaks[k][y])
                .fold(0f32, f32::max);
        }
        let dark = |y: usize| (sums[y] as f64 / self.frames as f64) < 16. && peaks[y] < 24.;
        let (mut top, mut bottom) = (0, 0);
        while top < SCAN_H && dark(top) {
            top += 1;
        }
        while top + bottom < SCAN_H && dark(SCAN_H - 1 - bottom) {
            bottom += 1;
        }
        let sum = self.rows[slot][top..SCAN_H - bottom]
            .iter()
            .map(|v| *v as f64)
            .sum::<f64>();
        let mean = sum / ((SCAN_H - top - bottom).max(1) * SCAN_W) as f64;
        let frac = (top + bottom) as f64 / SCAN_H as f64;
        let bar = if frac >= 0.35 {
            0.
        } else {
            (frac * 1000.).round() / 1000.
        };
        (mean, bar)
    }

    pub fn score(&mut self, rgb: &[u8]) -> Score {
        let hsv = grid_hsv(rgb, self.width, self.height);
        let guard_y = guard_height(&hsv);
        let (mean, bar) = self.normalization(&hsv);
        let (bg, bg_stable, bg_changed, _) = if self.history.len() >= 6 {
            background(&self.history, &hsv, false)
        } else {
            (None, 0, 0, None)
        };
        let (value, mc, mc_box, mc_fill, mc_span_y) = if let Some(prev) = &self.prev {
            let raw = score_pair(prev, &hsv);
            let gain = if mean <= 0. {
                1.
            } else {
                (96. / mean.max(40.)).clamp(1., 1.85)
            };
            let value = if raw <= 0. || raw < 2. || (gain == 1. && bar == 0.) {
                raw
            } else {
                raw * gain / (1. - bar).max(0.05)
            };
            let (mc, bbox, fill, span) = motion(prev, &hsv);
            (Some(value), mc, bbox, fill, span)
        } else {
            (None, 0., 0., 0., 0.)
        };
        let future_model = if value.is_some_and(|s| s >= 12.) && self.reference.len() >= 8 {
            background(&self.reference, &hsv, true).3
        } else {
            None
        };
        let prev_hsv = self.prev.replace(hsv.clone());
        self.history.push_back(hsv.clone());
        if self.history.len() > 6 {
            self.history.pop_front();
        }
        self.reference.push_back(hsv.clone());
        if self.reference.len() > 24 {
            self.reference.pop_front();
        }
        Score {
            value,
            mc,
            mc_box,
            mc_fill,
            mc_span_y,
            guard_y,
            bg,
            bg_stable,
            bg_changed,
            future_model,
            prev_hsv,
            hsv,
        }
    }
}

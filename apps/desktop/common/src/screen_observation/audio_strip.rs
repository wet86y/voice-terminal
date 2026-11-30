//! 音量时间条：设备单调时钟上的能量格、低电平与采集缺口，独立于语音识别。
use std::collections::BTreeMap;

pub(crate) const STRIP_HEIGHT: usize = 30; // STRIP_HEIGHT（标准画布底部条带像素）。
const STEP_US: u64 = 100_000; // STEP_US（每个能量格100毫秒）。
const KEEP_US: u64 = 600_000_000; // KEEP_US（封图前音量格的有界十分钟窗口）。

#[derive(Default)]
pub(crate) struct AudioTimeline {
    levels: BTreeMap<u64, f32>, // levels（时间格到dBFS：相对满幅的分贝）。
    breaks: BTreeMap<u64, ()>, // breaks（已知采集不连续时刻）。
}

pub(crate) struct AudioStrip {
    pub from: u64,
    pub to: u64,
    pub db: Vec<Option<f32>>, // db（等宽时间列，None表示无数据，不能冒充静音）。
    pub cuts: Vec<u64>,
}

impl AudioTimeline {
    pub fn push(&mut self, at: u64, samples: &[i16], broken: bool) {
        if at == 0 || samples.is_empty() { return; }
        let slot = at / STEP_US;
        let rms = (samples.iter().map(|sample| (*sample as f64 / 32768.).powi(2)).sum::<f64>()
            / samples.len() as f64).sqrt();
        let db = (20. * rms.max(1e-6).log10()) as f32;
        self.levels.entry(slot).and_modify(|old| *old = old.max(db)).or_insert(db);
        if broken { self.breaks.insert(slot, ()); }
        let oldest = at.saturating_sub(KEEP_US) / STEP_US;
        self.levels = self.levels.split_off(&oldest);
        self.breaks = self.breaks.split_off(&oldest);
    }

    pub fn snapshot(&self, from: u64, to: u64, width: usize, cuts: Vec<u64>) -> AudioStrip {
        let span = to.saturating_sub(from).max(1);
        let db = (0..width).map(|x| {
            let begin = from + span * x as u64 / width as u64;
            let end = from + span * (x + 1) as u64 / width as u64;
            let left = begin / STEP_US;
            let right = end.saturating_sub(1).max(begin) / STEP_US;
            if self.breaks.range(left..=right).next().is_some() { return None; }
            self.levels.range(left..=right).map(|(_, value)| *value).reduce(f32::max)
        }).collect();
        AudioStrip { from, to, db, cuts }
    }
}

pub(crate) fn draw(rgb: &mut [u8], width: usize, frame_height: usize, strip: &AudioStrip) {
    let mut audible = strip.db.iter().flatten().copied().filter(|value| *value > -70.).collect::<Vec<_>>();
    audible.sort_by(f32::total_cmp);
    let hi = audible.get(audible.len() * 97 / 100).copied().unwrap_or(-10.);
    let lo = audible.get(audible.len() / 10).copied().unwrap_or(-60.).min(hi - 12.);
    let range = (hi - lo).max(6.);
    for x in 0..width {
        let level = strip.db[x];
        let base = match level { None => [57, 35, 65], Some(db) if db <= -55. => [48, 48, 48], _ => [20, 24, 29] };
        let bar = level.map(|db| (((db-lo)/range).clamp(0., 1.) * (STRIP_HEIGHT-3) as f32).round() as usize).unwrap_or(0);
        for y in 0..STRIP_HEIGHT {
            let color = if y == 0 { [78, 84, 91] } else if y >= STRIP_HEIGHT-bar { [78, 177, 205] } else { base };
            let offset = ((frame_height+y)*width+x)*3;
            rgb[offset..offset+3].copy_from_slice(&color);
        }
    }
    for cut in &strip.cuts {
        if *cut < strip.from || *cut > strip.to { continue; }
        let x = ((*cut-strip.from) as u128 * (width-1) as u128 / strip.to.saturating_sub(strip.from).max(1) as u128) as usize;
        for y in 1..11 {
            let offset = ((frame_height+y)*width+x)*3;
            rgb[offset..offset+3].copy_from_slice(&[241, 196, 83]);
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn energy_includes_non_speech_and_distinguishes_missing_silent_and_gap() {
        let mut timeline = AudioTimeline::default();
        timeline.push(1_000_000, &[0; 320], false);
        timeline.push(1_100_000, &[16384; 320], false);
        timeline.push(1_300_000, &[16384; 320], true);
        let strip = timeline.snapshot(1_000_000, 1_500_000, 5, vec![]);
        assert_eq!(strip.db[0],Some(-120.));
        assert!(strip.db.iter().flatten().any(|db| (*db + 6.0206).abs() < 0.01));
        assert!(strip.db[2].is_none() && strip.db[4].is_none());
        timeline.push(700_000_000, &[1; 320], false);
        assert!(timeline.snapshot(1_000_000, 1_500_000, 5, vec![]).db.iter().all(Option::is_none));
    }

    #[test]
    fn strip_preserves_picture_pixels_and_marks_cuts() {
        let width=64; let height=36;
        let mut rgb=vec![91; width*(height+STRIP_HEIGHT)*3];
        let picture=rgb[..width*height*3].to_vec();
        draw(&mut rgb,width,height,&AudioStrip{from:1,to:65,db:vec![Some(-30.);width],cuts:vec![33]});
        assert_eq!(&rgb[..width*height*3],picture);
        assert!(rgb[width*height*3..].chunks_exact(3).any(|pixel| pixel==[241,196,83]));
    }
}

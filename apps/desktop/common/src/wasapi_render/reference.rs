use crate::wasapi_capture::CaptureFormat;
use std::{
    collections::VecDeque,
    sync::Arc,
    time::{Duration, Instant},
};

const CAPTURE_SAMPLES: usize = 320; // One 20 ms, 16 kHz microphone block.
const MAX_AGE_MS: u64 = 500;

#[derive(Default)]
pub(super) struct SubmittedReference {
    blocks: VecDeque<SubmittedBlock>,
    last_submit: Option<Instant>,
}

struct SubmittedBlock {
    start: u64,
    end: u64,
    content: Arc<[u8]>, // The trailing WASAPI underrun silence occupies time without an allocation.
}

pub(super) struct ReferenceSlice {
    bytes: Arc<[u8]>,
    first: usize,
    frames: usize,
}

fn sample_at(time_us: u64, rate: u32) -> u64 {
    (time_us * u64::from(rate) + 500_000) / 1_000_000
}

impl SubmittedReference {
    pub(super) fn clear(&mut self) {
        self.blocks.clear();
        self.last_submit = None;
    }

    pub(super) fn submit(
        &mut self,
        estimated_start: u64,
        frames: u32,
        rate: u32,
        padding: u32,
        content: Arc<[u8]>,
    ) {
        // Consecutive successful endpoint writes share one sample position.
        // QPC and padding are read separately and can differ by a small part of a callback.
        let start = match self.blocks.back() {
            Some(last)
                if last.end.abs_diff(estimated_start) <= 1
                    || (padding > 0 && last.end.abs_diff(estimated_start) < u64::from(frames)) =>
            {
                last.end
            }
            Some(last) if estimated_start < last.end => {
                self.clear();
                estimated_start
            }
            _ => estimated_start,
        };
        let end = start + u64::from(frames);
        let oldest = end.saturating_sub(u64::from(rate) * MAX_AGE_MS / 1000);
        while self.blocks.front().is_some_and(|block| block.end <= oldest) {
            self.blocks.pop_front();
        }
        self.blocks.push_back(SubmittedBlock {
            start,
            end,
            content,
        });
        self.last_submit = Some(Instant::now());
    }

    pub(super) fn window(&self, adc_us: u64, rate: u32) -> Option<Vec<ReferenceSlice>> {
        if self.last_submit?.elapsed() > Duration::from_millis(MAX_AGE_MS) {
            return None;
        }
        let mut at = sample_at(adc_us, rate);
        let until = sample_at(adc_us + 20_000, rate);
        let newest = self.blocks.back()?.end;
        if newest.saturating_sub(at) > u64::from(rate) * MAX_AGE_MS / 1000 {
            return None;
        }
        let mut result = Vec::with_capacity(3);
        let first = self.blocks.partition_point(|block| block.end <= at);
        for block in self.blocks.range(first..) {
            if block.start > at {
                return None;
            }
            let end = until.min(block.end);
            result.push(ReferenceSlice {
                bytes: Arc::clone(&block.content),
                first: (at - block.start) as usize,
                frames: (end - at) as usize,
            });
            at = end;
            if at == until {
                return Some(result);
            }
        }
        None
    }
}

/// Decode only the microphone's interval, outside the render queue lock.
pub(super) fn to_capture_rate(
    slices: &[ReferenceSlice],
    format: CaptureFormat,
) -> [i16; CAPTURE_SAMPLES] {
    let width = usize::from(format.block_align);
    let mut mono = Vec::with_capacity(slices.iter().map(|s| s.frames).sum());
    for slice in slices {
        for index in slice.first..slice.first + slice.frames {
            let start = index * width;
            let value = slice
                .bytes
                .get(start..start + width)
                .map_or(0.0, |frame| format.decode_mono(frame));
            mono.push(value);
        }
    }
    let mut output = [0; CAPTURE_SAMPLES];
    for (i, sample) in output.iter_mut().enumerate() {
        let first = i * mono.len() / CAPTURE_SAMPLES;
        let end = ((i + 1) * mono.len() / CAPTURE_SAMPLES).max(first + 1);
        let mean = mono[first..end].iter().sum::<f32>() / (end - first) as f32;
        *sample = (mean * 32768.0).round().clamp(-32768.0, 32767.0) as i16;
    }
    output
}

pub(super) fn first_output_sample(qpc_us: u64, padding: u32, rate: u32) -> u64 {
    sample_at(qpc_us, rate) + u64::from(padding)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::wasapi_capture::SampleEncoding;

    #[test]
    fn submitted_reference_uses_actual_pcm_and_endpoint_silence_across_writes() {
        let format = CaptureFormat {
            sample_rate: 48_000,
            channels: 2,
            block_align: 8,
            encoding: SampleEncoding::Float32,
        };
        let mut reference = SubmittedReference::default();
        let start = first_output_sample(990_000, 480, format.sample_rate);
        let first: Vec<u8> = 0.5_f32.to_le_bytes().repeat(480 * 2);
        reference.submit(start, 480, format.sample_rate, 480, first.into());
        assert!(reference.window(1_000_000, format.sample_rate).is_none());
        // Only half of the second endpoint write contains audio. The other
        // half was submitted as silence, regardless of earlier enqueues.
        let second: Vec<u8> = 0.25_f32.to_le_bytes().repeat(240 * 2);
        reference.submit(start + 480, 480, format.sample_rate, 480, second.into());
        let result = to_capture_rate(
            &reference.window(1_000_000, format.sample_rate).unwrap(),
            format,
        );
        assert_eq!(&result[..160], &[16384; 160]);
        assert_eq!(&result[160..240], &[8192; 80]);
        assert_eq!(&result[240..], &[0; 80]);
        reference.submit(start + 1920, 480, format.sample_rate, 0, Arc::from([]));
        assert!(reference.window(1_015_000, format.sample_rate).is_none());
        reference.clear();
        assert!(reference.window(1_000_000, format.sample_rate).is_none());
    }
}

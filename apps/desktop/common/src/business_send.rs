//! 文件 SSH 共享出口：优先级覆盖所有逻辑信道，按累计消费反馈限制提前提交量。
use std::{sync::{Arc, Mutex}, time::{Duration, Instant}};
use tokio::sync::Notify;

pub const SCREEN: usize = 0;
pub const SMALL: usize = 1;
pub const BULK: usize = 2;
pub const DELIVERY_BYTES: u64 = 10 * 1024 * 1024;
pub const CREDIT_BATCH: usize = 128 * 1024;
const MIN_BULK: usize = 256 * 1024;
const MAX_BULK: usize = 1024 * 1024;
const MATERIAL_WINDOW: usize = 1024 * 1024;

struct State {
    active: [usize; 3],
    outstanding: usize,
    bulk_window: usize,
    sample_start: Instant,
    consumed: usize,
    feedback: Duration,
}
pub struct SendBudget { state: Mutex<State>, pub changed: Notify }
impl Default for SendBudget {
    fn default() -> Self {
        Self { state: Mutex::new(State { active: [0; 3], outstanding: 0,
            bulk_window: 512 * 1024, sample_start: Instant::now(), consumed: 0,
            feedback: Duration::from_millis(4) }), changed: Notify::new() }
    }
}
impl SendBudget {
    pub fn activate(self: &Arc<Self>, priority: usize) -> PriorityLease {
        self.state.lock().unwrap().active[priority] += 1;
        self.changed.notify_waiters();
        PriorityLease { budget: self.clone(), priority }
    }
    #[cfg(test)]
    pub async fn reserve(self: &Arc<Self>, priority: usize, bytes: usize) -> Flight {
        loop {
            let changed = self.changed.notified();
            tokio::pin!(changed);
            changed.as_mut().enable();
            if let Some(flight) = self.try_reserve(priority, bytes) { return flight; }
            changed.await;
        }
    }
    pub fn try_reserve(self: &Arc<Self>, priority: usize, bytes: usize) -> Option<Flight> {
        let mut state = self.state.lock().unwrap();
        let first = state.active.iter().position(|&n| n > 0).unwrap_or(priority);
        let window = if priority == BULK { state.bulk_window } else { MATERIAL_WINDOW };
        if priority > first || state.outstanding + bytes > window { return None; }
        if state.outstanding == 0 { state.sample_start = Instant::now(); state.consumed = 0; }
        state.outstanding += bytes;
        Some(Flight { budget: self.clone(), bytes, sent: Instant::now() })
    }
    fn release(&self, bytes: usize, feedback: Option<Duration>) {
        {
            let mut state = self.state.lock().unwrap();
            state.outstanding -= bytes;
            if let Some(feedback) = feedback {
                // 只估计已有连续传输的消费反馈；不发测速包，不等待探测或把它称作链路带宽。
                state.feedback = state.feedback.mul_f64(0.875) + feedback.mul_f64(0.125);
                state.consumed += bytes;
                let elapsed = state.sample_start.elapsed();
                if state.consumed >= 512 * 1024 && !elapsed.is_zero() {
                    let rate = state.consumed as f64 / elapsed.as_secs_f64();
                    let target = (rate * (state.feedback.as_secs_f64() + 0.010)) as usize;
                    let target = target.clamp(MIN_BULK, MAX_BULK);
                    state.bulk_window = (state.bulk_window * 3 + target) / 4;
                    state.sample_start = Instant::now(); state.consumed = 0;
                }
            }
        }
        self.changed.notify_waiters();
    }
    #[cfg(test)]
    pub fn snapshot(&self) -> (usize, usize, [usize; 3]) {
        let state = self.state.lock().unwrap(); (state.outstanding, state.bulk_window, state.active)
    }
}
pub struct PriorityLease { budget: Arc<SendBudget>, priority: usize }
impl Drop for PriorityLease {
    fn drop(&mut self) {
        self.budget.state.lock().unwrap().active[self.priority] -= 1;
        self.budget.changed.notify_waiters();
    }
}
pub struct Flight { budget: Arc<SendBudget>, pub bytes: usize, sent: Instant }
impl Flight {
    pub fn consume(&mut self, bytes: usize) {
        self.bytes -= bytes;
        self.budget.release(bytes, Some(self.sent.elapsed()));
    }
}
impl Drop for Flight { fn drop(&mut self) { self.budget.release(self.bytes, None); } }

#[cfg(test)]
mod tests {
    use super::*;
    use futures_util::FutureExt;
    #[tokio::test]
    async fn shared_exit_pauses_bulk_and_resumes_without_replaying_bytes() {
        let budget = Arc::new(SendBudget::default());
        let bulk = budget.activate(BULK);
        let first = budget.reserve(BULK, 64 * 1024).await;
        let small = budget.activate(SMALL);
        assert!(budget.reserve(BULK, 64 * 1024).now_or_never().is_none());
        let screen = budget.activate(SCREEN);
        assert!(budget.reserve(SMALL, 64 * 1024).now_or_never().is_none());
        let mut image = budget.reserve(SCREEN, 64 * 1024).await;
        image.consume(64 * 1024);
        drop((image, screen));
        let ordinary = budget.reserve(SMALL, 64 * 1024).await;
        drop((ordinary, small));
        let resumed = budget.reserve(BULK, 64 * 1024).await;
        drop((resumed, first, bulk));
        assert_eq!(budget.snapshot().0, 0);
        assert_eq!(budget.snapshot().2, [0; 3]);
    }
    #[tokio::test]
    async fn shared_budget_is_bounded_and_cancellation_returns_capacity() {
        let budget = Arc::new(SendBudget::default());
        let bulk = budget.activate(BULK);
        let flights = [budget.reserve(BULK, 256 * 1024).await, budget.reserve(BULK, 256 * 1024).await];
        assert!(budget.reserve(BULK, 1).now_or_never().is_none());
        let waiting = budget.clone();
        let task = tokio::spawn(async move { waiting.reserve(BULK, 64 * 1024).await });
        drop(flights);
        drop(task.await.unwrap()); drop(bulk);
        assert_eq!(budget.snapshot().0, 0);
    }
}

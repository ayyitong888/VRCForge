use std::time::{Duration, Instant};

#[derive(Default)]
pub(crate) struct RendererRecovery {
    pending: bool,
    last_exit: Option<Instant>,
}

impl RendererRecovery {
    pub(crate) fn record_exit(&mut self, now: Instant) -> bool {
        self.pending = true;
        let previous = self.last_exit.replace(now);
        previous.is_none_or(|last| now.duration_since(last) >= Duration::from_secs(60))
    }

    pub(crate) fn take(&mut self) -> bool {
        std::mem::take(&mut self.pending)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn renderer_recovery_is_consumed_once_and_rapid_exits_require_user_retry() {
        let mut recovery = RendererRecovery::default();
        let now = Instant::now();
        assert!(!recovery.take());
        assert!(recovery.record_exit(now));
        assert!(recovery.take());
        assert!(!recovery.take());
        assert!(!recovery.record_exit(now + Duration::from_secs(5)));
        assert!(recovery.take());
        assert!(!recovery.record_exit(now + Duration::from_secs(62)));
        assert!(recovery.record_exit(now + Duration::from_secs(123)));
        assert!(recovery.take());
        assert!(!recovery.take());
    }
}

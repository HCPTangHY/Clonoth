//! Taskbar policy shared by the Windows host and portable regression tests.
use std::collections::BTreeSet;
use std::time::{Duration, Instant};

#[derive(Debug, PartialEq)]
pub enum Failure {
    Retry,
    Offline,
    Alert,
}

// One streak per server. Only a fresh failed probe can trigger a notification.
pub struct Outage {
    first: Instant,
    failures: u8,
    notify: bool,
}

impl Outage {
    pub fn new(now: Instant, was_online: bool) -> Self {
        Self {
            first: now,
            failures: 0,
            notify: was_online,
        }
    }

    pub fn failed(&mut self, now: Instant) -> Failure {
        self.failures = self.failures.saturating_add(1);
        if self.failures < 3 {
            return Failure::Retry;
        }
        if self.notify && now.duration_since(self.first) >= Duration::from_secs(30) {
            self.notify = false;
            return Failure::Alert;
        }
        Failure::Offline
    }
}

#[derive(Debug, Copy, Clone, PartialEq, Eq)]
pub enum Flash {
    Brief(u32),
    UntilFocus,
}

pub fn alert(kind: &str) -> Option<(&'static str, Flash)> {
    use Flash::*;
    Some(match kind {
        "finish" | "reply" => ("有新的回复", Brief(3)),
        "ask" => ("等待你的回复", UntilFocus),
        "approval" => ("等待审批", UntilFocus),
        "fail" | "failure" => ("任务失败", Brief(5)),
        "schedule" => ("定时任务已完成", Brief(3)),
        "goal" | "goal_completed" => ("目标状态已更新", Brief(3)),
        "goal_blocked" => ("目标执行受阻", Brief(5)),
        "goal_needs_user" => ("目标需要你处理", UntilFocus),
        "disconnect" => ("服务连接中断", Brief(5)),
        _ => return None,
    })
}

// Prefer a visible window on this conversation. When none is selected, the
// first visible copy to report the event can claim it through the event cache.
pub fn should_handle<'a>(
    mut visible_peers: impl Iterator<Item = (&'a str, Option<&'a str>)>,
    source: &str,
    visible: bool,
    session: Option<&str>,
    last: Option<&str>,
) -> bool {
    if !visible {
        return visible_peers.next().is_none();
    }
    let Some(sid) = session else { return true };
    visible_peers
        .filter(|(_, current)| *current == Some(sid))
        .max_by_key(|(id, _)| Some(*id) == last)
        .is_none_or(|(id, _)| id == source)
}

// A short reply in another conversation must not interrupt an outstanding approval.
#[derive(Default)]
pub struct Attention {
    waiting: BTreeSet<u32>,
    brief: Option<u32>,
}

impl Attention {
    pub fn start(&mut self, id: u32, flash: Flash) -> bool {
        match flash {
            Flash::UntilFocus => {
                self.brief = None;
                self.waiting.insert(id) && self.waiting.len() == 1
            }
            Flash::Brief(_) if self.waiting.is_empty() => {
                self.brief = Some(id);
                true
            }
            _ => false,
        }
    }

    // None means the window was focused, hidden, or flashing was disabled.
    pub fn clear(&mut self, id: Option<u32>) -> bool {
        if let Some(id) = id {
            if self.brief == Some(id) {
                self.brief = None;
                return true;
            }
            return self.waiting.remove(&id) && self.waiting.is_empty();
        }
        let active = self.brief.is_some() || !self.waiting.is_empty();
        *self = Self::default();
        active
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn disconnect_needs_three_failures_and_thirty_seconds() {
        use Failure::*;
        let start = Instant::now();
        let at = |seconds| start + Duration::from_secs(seconds);
        let mut outage = Outage::new(start, true);
        assert_eq!(outage.failed(start), Retry);
        assert_eq!(outage.failed(at(6)), Retry);
        assert_eq!(outage.failed(at(12)), Offline);
        assert_eq!(outage.failed(at(29)), Offline);
        assert_eq!(outage.failed(at(30)), Alert);
        assert_eq!(outage.failed(at(60)), Offline);
        let mut startup = Outage::new(start, false);
        assert_eq!(startup.failed(start), Retry);
        assert_eq!(startup.failed(at(31)), Retry);
        assert_eq!(startup.failed(at(37)), Offline);
    }

    #[test]
    fn user_events_only() {
        for kind in ["approval", "ask", "goal_needs_user"] {
            assert_eq!(alert(kind).unwrap().1, Flash::UntilFocus);
        }
        assert_eq!(alert("finish").unwrap().1, Flash::Brief(3));
        assert_eq!(alert("fail").unwrap().1, Flash::Brief(5));
        assert!(alert("tool_result").is_none());
    }

    #[test]
    fn visible_session_precedes_tray_and_unrelated_windows() {
        let peers = [("a", Some("one")), ("b", Some("two")), ("c", Some("two"))];
        let receives =
            |id, visible, sid| should_handle(peers.into_iter(), id, visible, Some(sid), Some("b"));
        assert!(receives("a", true, "one"));
        assert!(receives("b", true, "two"));
        assert!(!receives("b", true, "one"));
        assert!(!receives("c", true, "two"));
        assert!(!receives("hidden", false, "other"));
        assert!(receives("a", true, "other"));
        assert!(should_handle(
            std::iter::empty(),
            "hidden",
            false,
            None,
            None
        ));
    }

    #[test]
    fn independent_approvals_and_late_acknowledgements() {
        let mut state = Attention::default();
        assert!(state.start(1, Flash::Brief(3)));
        assert!(state.start(2, Flash::UntilFocus));
        assert!(!state.start(3, Flash::UntilFocus));
        assert!(!state.start(4, Flash::Brief(5)));
        assert!(!state.clear(Some(1)));
        assert!(!state.clear(Some(2)));
        assert!(state.clear(Some(3)));
        assert!(!state.clear(Some(4)));
    }

    #[test]
    fn focusing_clears_only_existing_requests() {
        let mut state = Attention::default();
        assert!(state.start(10, Flash::UntilFocus));
        assert!(state.clear(None));
        assert!(!state.clear(None));
        assert!(state.start(11, Flash::Brief(3)));
        assert!(state.start(12, Flash::Brief(5)));
        assert!(!state.clear(Some(10)));
        assert!(!state.clear(Some(11)));
        assert!(state.clear(Some(12)));
    }
}

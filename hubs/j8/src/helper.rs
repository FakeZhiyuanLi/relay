//! The helper: one program that `--helper COMMAND...` names, for what JavaScript must not or cannot do itself (calling Claude
//! with Anthropic's own library, which holds the sign-in). Each question is a line `NUMBER JSON` on its stdin, each answer a
//! line `NUMBER JSON` on its stdout, in any order. It ends when its stdin does, so it never outlives this process.

use std::collections::HashMap;
use std::future::Future;
use std::io::{BufRead as _, BufReader, Write as _};
use std::pin::Pin;
use std::process::{ChildStdin, Command, Stdio};
use std::sync::{Mutex, MutexGuard, PoisonError};
use std::task::{Context, Poll, Waker};

#[derive(Default)]
struct Helper {
    stdin: Option<ChildStdin>,
    last: u64,
    /// The questions without an answer: how to wake the one who asked, once it waits.
    open: HashMap<u64, Option<Waker>>,
    answers: HashMap<u64, String>,
}

static HELPER: Mutex<Option<Helper>> = Mutex::new(None);

fn helper() -> MutexGuard<'static, Option<Helper>> {
    HELPER.lock().unwrap_or_else(PoisonError::into_inner)
}

/// Starts the program and the thread that reads its answers.
pub fn start(command: &[std::ffi::OsString]) -> std::io::Result<()> {
    let mut child = Command::new(&command[0]).args(&command[1..]).stdin(Stdio::piped()).stdout(Stdio::piped()).spawn()?;
    *helper() = Some(Helper { stdin: child.stdin.take(), ..Helper::default() });
    let out = child.stdout.take().ok_or(std::io::ErrorKind::BrokenPipe)?;
    std::thread::spawn(move || {
        for line in BufReader::new(out).lines() {
            let Ok(line) = line else { break };
            let Some((n, answer)) = line.split_once(' ').and_then(|(n, a)| Some((n.parse().ok()?, a))) else { continue };
            settle(|h| h.open.remove(&n).map(|w| (n, w, answer.to_owned())).into_iter().collect());
        }
        let _ = child.wait();
        // It is gone: who still waits gets no answer, and neither does anybody who asks later.
        let left = helper().as_mut().map(|h| { h.stdin = None; std::mem::take(&mut h.open) });
        for waker in left.into_iter().flatten().filter_map(|(_, w)| w) {
            waker.wake();
        }
    });
    Ok(())
}

/// Keeps the answers that `pick` gives and wakes who waits for them, outside the lock.
fn settle(pick: impl FnOnce(&mut Helper) -> Vec<(u64, Option<Waker>, String)>) {
    let mut wakers = Vec::new();
    if let Some(h) = helper().as_mut() {
        for (n, waker, answer) in pick(h) {
            h.answers.insert(n, answer);
            wakers.extend(waker);
        }
    }
    wakers.into_iter().for_each(Waker::wake);
}

/// `helper(json)`: the answer, or `None` when there is no helper (any more).
pub struct Answer(Option<u64>);

impl Answer {
    /// Asks. The text must be one line, as JSON.stringify writes it.
    pub fn to(question: &str) -> Self {
        let mut guard = helper();
        let Some(h) = guard.as_mut().filter(|_| !question.contains('\n')) else { return Self(None) };
        h.last += 1;
        let n = h.last;
        let sent = h.stdin.as_mut().is_some_and(|i| i.write_all(format!("{n} {question}\n").as_bytes()).and_then(|()| i.flush()).is_ok());
        if sent {
            h.open.insert(n, None);
        }
        Self(sent.then_some(n))
    }
}

impl Future for Answer {
    type Output = Option<String>;

    fn poll(self: Pin<&mut Self>, cx: &mut Context<'_>) -> Poll<Self::Output> {
        let mut guard = helper();
        let (Some(n), Some(h)) = (self.0, guard.as_mut()) else { return Poll::Ready(None) };
        if let Some(answer) = h.answers.remove(&n) {
            return Poll::Ready(Some(answer));
        }
        match h.open.get_mut(&n) {
            Some(waker) => {
                *waker = Some(cx.waker().clone());
                Poll::Pending
            }
            None => Poll::Ready(None),
        }
    }
}

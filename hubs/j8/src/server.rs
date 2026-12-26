//! The HTTP server: a thread for each connection, and the queue between those threads and JavaScript.
//!
//! A connection's thread reads a request, puts it in the queue and sleeps until `reply(id, ...)` gives it the answer; only
//! then does it read the connection's next request. JavaScript takes requests with `next(wait_ms)`, a future (`Next`).

use std::collections::{HashMap, VecDeque};
use std::future::Future;
use std::io::{BufReader, Read as _, Write as _};
use std::net::{Shutdown, TcpListener, TcpStream};
use std::pin::Pin;
use std::sync::atomic::{AtomicBool, AtomicUsize, Ordering};
use std::sync::mpsc::{self, Receiver, Sender, SyncSender};
use std::sync::{Condvar, LazyLock, Mutex, MutexGuard, PoisonError};
use std::task::{Context, Poll, Waker};
use std::time::{Duration, Instant};

use crate::http::{self, Reply, Request, Stop};
use crate::json;

const MAX_CONNECTIONS: usize = 64;
/// For each read from a connection and each write to it. Waiting for JavaScript's reply has no limit.
const SOCKET_TIMEOUT: Duration = Duration::from_secs(20);

/// Pieces of a stream that wait for a slow reader; with more than this the reader counts as gone.
const MAX_PIECES: usize = 256;

/// What a connection gets for its request.
enum Answer {
    Whole(Reply),
    /// The head, and where the pieces of the body come from. The end of the pieces ends the connection.
    Stream(Reply, Receiver<String>),
}

#[derive(Default)]
struct Queue {
    last_request: u64,
    last_sleeper: u64,
    /// Requests nobody has taken yet, as JSON, in arrival order.
    waiting: VecDeque<String>,
    /// Where the reply to each unanswered request goes.
    unanswered: HashMap<u64, Sender<Answer>>,
    /// The open streams.
    streams: HashMap<u64, SyncSender<String>>,
    /// The `Next` futures that found no request: when each gives up, and how to wake it.
    sleepers: HashMap<u64, (Option<Instant>, Waker)>,
}

static QUEUE: LazyLock<Mutex<Queue>> = LazyLock::new(Mutex::default);
/// Tells the clock thread that a sleeper was added.
static SLEEPER_ADDED: Condvar = Condvar::new();

fn queue() -> MutexGuard<'static, Queue> {
    QUEUE.lock().unwrap_or_else(PoisonError::into_inner)
}

// ---------------------------------------------------------------- JavaScript's side

/// `next(wait_ms)`: the next request, or `None` when the time is over. j8 polls it again when its waker is called, by
/// `ask` for a new request or by the clock thread at the deadline; it may also poll it at other times.
pub struct Next {
    id: u64,
    until: Option<Instant>,
}

impl Next {
    pub fn new(wait_ms: f64) -> Self {
        // Below 0: no limit. So is a time too large for a Duration or an Instant.
        let wait = Duration::try_from_secs_f64(wait_ms / 1000.0).ok();
        let mut q = queue();
        q.last_sleeper += 1;
        Self { id: q.last_sleeper, until: wait.and_then(|d| Instant::now().checked_add(d)) }
    }
}

impl Future for Next {
    type Output = Option<String>;

    fn poll(self: Pin<&mut Self>, cx: &mut Context<'_>) -> Poll<Self::Output> {
        let mut q = queue();
        q.sleepers.remove(&self.id);
        if let Some(request) = q.waiting.pop_front() {
            return Poll::Ready(Some(request));
        }
        if self.until.is_some_and(|t| t <= Instant::now()) {
            return Poll::Ready(None);
        }
        q.sleepers.insert(self.id, (self.until, cx.waker().clone()));
        SLEEPER_ADDED.notify_one();
        Poll::Pending
    }
}

/// Starts the thread that wakes each sleeper at its deadline.
pub fn start_clock() {
    std::thread::spawn(|| {
        let mut q = queue();
        loop {
            let now = Instant::now();
            for (_, (_, waker)) in q.sleepers.extract_if(|_, (until, _)| until.is_some_and(|t| t <= now)) {
                waker.wake();
            }
            let nearest = q.sleepers.values().filter_map(|(until, _)| *until).min();
            q = match nearest {
                Some(t) => SLEEPER_ADDED.wait_timeout(q, t - now).unwrap_or_else(PoisonError::into_inner).0,
                None => SLEEPER_ADDED.wait(q).unwrap_or_else(PoisonError::into_inner),
            };
        }
    });
}

/// `reply(id, status, headers_json, body)`. An id that is not (or no longer) waiting is ignored.
pub fn reply(id: f64, status: f64, headers_json: &str, body: String) -> Result<(), String> {
    let (id, reply) = make(id, status, headers_json, body)?;
    let sender = queue().unanswered.remove(&id);
    if let Some(sender) = sender {
        let _ = sender.send(Answer::Whole(reply));
    }
    Ok(())
}

/// `stream(id, status, headers_json)`: the answer's body follows with `push`.
pub fn stream(id: f64, status: f64, headers_json: &str) -> Result<(), String> {
    let (id, head) = make(id, status, headers_json, String::new())?;
    let (pieces, receiver) = mpsc::sync_channel(MAX_PIECES);
    let mut q = queue();
    if let Some(sender) = q.unanswered.remove(&id)
        && sender.send(Answer::Stream(head, receiver)).is_ok()
    {
        q.streams.insert(id, pieces);
    }
    Ok(())
}

/// `push(id, text)`: the stream's next piece; false when there is no such stream (any more).
pub fn push(id: f64, text: String) -> bool {
    #[expect(clippy::cast_possible_truncation, clippy::cast_sign_loss, reason = "a wrong id finds nothing")]
    let id = id as u64;
    let mut q = queue();
    let sent = q.streams.get(&id).is_some_and(|s| s.try_send(text).is_ok());
    if !sent {
        q.streams.remove(&id);
    }
    sent
}

/// The request's number and the answer from what JavaScript gave, checked.
fn make(id: f64, status: f64, headers_json: &str, body: String) -> Result<(u64, Reply), String> {
    if status.fract() != 0.0 || !(200.0..=599.0).contains(&status) {
        return Err(format!("{status} is not a status from 200 to 599"));
    }
    let headers = json::strings(headers_json).map_err(|e| format!("the headers are not a JSON object of strings: {e}"))?;
    #[expect(clippy::cast_possible_truncation, clippy::cast_sign_loss, reason = "a status is checked above; a wrong id finds nothing")]
    let (id, status) = (id as u64, status as u16);
    Ok((id, Reply { status, headers, body }))
}

// ---------------------------------------------------------------- the connections' side

/// Puts a request in the queue and waits for its reply.
fn ask(request: &Request) -> Option<Answer> {
    let (sender, receiver) = mpsc::channel();
    let sleepers = {
        let mut q = queue();
        q.last_request += 1;
        let id = q.last_request;
        q.waiting.push_back(request.to_json(id));
        q.unanswered.insert(id, sender);
        std::mem::take(&mut q.sleepers)
    };
    for (_, (_, waker)) in sleepers {
        waker.wake(); // the first one polled takes the request, the others go to sleep again
    }
    receiver.recv().ok()
}

/// One of the `MAX_CONNECTIONS` places; it is free again when this is dropped, also after a panic.
struct Place;

static TAKEN: AtomicUsize = AtomicUsize::new(0);

impl Place {
    fn take() -> Option<Self> {
        TAKEN.try_update(Ordering::SeqCst, Ordering::SeqCst, |n| (n < MAX_CONNECTIONS).then_some(n + 1)).ok().map(|_| Self)
    }
}

impl Drop for Place {
    fn drop(&mut self) {
        TAKEN.fetch_sub(1, Ordering::SeqCst);
    }
}

/// Starts the server and gives its port.
pub fn listen(host: &str, port: u16) -> Result<u16, String> {
    static LISTENING: AtomicBool = AtomicBool::new(false);
    let failed = |e: std::io::Error| format!("cannot listen on {host}:{port}: {e}");
    if LISTENING.load(Ordering::SeqCst) {
        return Err("the server is already listening".to_owned());
    }
    let listener = TcpListener::bind((host, port)).map_err(failed)?;
    let bound = listener.local_addr().map_err(failed)?.port();
    LISTENING.store(true, Ordering::SeqCst);
    std::thread::spawn(move || {
        loop {
            match listener.accept() {
                Ok((stream, _)) => {
                    // No place left: `stream` is dropped, which closes the connection.
                    if let Some(place) = Place::take() {
                        // If no thread can start, the closure is dropped, and the connection and the place with it.
                        let _ = std::thread::Builder::new().stack_size(256 * 1024).spawn(move || {
                            let _place = place;
                            let _ = serve(&stream);
                        });
                    }
                }
                Err(_) => std::thread::sleep(Duration::from_millis(50)), // out of file descriptors: some will be free soon
            }
        }
    });
    Ok(bound)
}

/// Serves one connection until it closes. An error means that the client is gone.
fn serve(stream: &TcpStream) -> std::io::Result<()> {
    stream.set_read_timeout(Some(SOCKET_TIMEOUT))?;
    stream.set_write_timeout(Some(SOCKET_TIMEOUT))?;
    stream.set_nodelay(true)?;
    let mut out = stream;
    // One reader for the whole connection: it keeps the bytes that came after a request for the next one.
    let mut input = BufReader::new(stream);
    loop {
        let request = match http::read_request(&mut input, || out.write_all(b"HTTP/1.1 100 Continue\r\n\r\n")) {
            Ok(request) => request,
            Err(Stop::Gone) => return Ok(()),
            Err(Stop::Refuse(status, text)) => {
                out.write_all(&Reply::refusal(status, text).to_bytes(false, true))?;
                return hang_up(stream);
            }
        };
        let reply = match ask(&request) {
            None => return Ok(()),
            Some(Answer::Whole(reply)) => reply,
            Some(Answer::Stream(head, pieces)) => {
                out.write_all(&head.stream_head())?;
                // An error means that the reader is gone: `pieces` is dropped, and the next push says so.
                for piece in pieces {
                    out.write_all(piece.as_bytes())?;
                }
                return hang_up(stream);
            }
        };
        out.write_all(&reply.to_bytes(request.method == "HEAD", request.close))?;
        if request.close {
            return hang_up(stream);
        }
    }
}

/// Closes a connection so that the client gets the last reply: closing with unread bytes (the rest of a body that is too
/// large) would make the system throw the reply away. So: say that no more comes, then drop what the client still sends,
/// for at most a second.
fn hang_up(mut stream: &TcpStream) -> std::io::Result<()> {
    stream.shutdown(Shutdown::Write)?;
    let until = Instant::now() + Duration::from_secs(1);
    let mut dropped = [0; 8192];
    loop {
        let left = until.saturating_duration_since(Instant::now());
        if left.is_zero() {
            return Ok(());
        }
        stream.set_read_timeout(Some(left))?;
        if stream.read(&mut dropped)? == 0 {
            return Ok(());
        }
    }
}

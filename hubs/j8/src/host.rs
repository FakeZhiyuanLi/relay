//! The module `relay:host`: every function JavaScript gets from this program. HOST.md is its specification.

use std::io::{BufRead as _, Read as _, Write as _};
use std::sync::{LazyLock, OnceLock};
use std::time::{Instant, SystemTime, UNIX_EPOCH};

use j8::frame::{Error, ErrorKind, Scope, Value};
use j8::{Glue, IntoJs};

use crate::{helper, http, json, server, sql};

const MAX_STARTUP: u64 = 4 * 1024 * 1024;

/// The first line of stdin, once it is there.
static STARTUP: OnceLock<Result<String, &str>> = OnceLock::new();
static START: LazyLock<Instant> = LazyLock::new(Instant::now);

/// `None` is null in JavaScript (j8 makes an `Option`'s `None` undefined).
struct OrNull(Option<String>);

impl<'scope> IntoJs<'scope> for OrNull {
    fn into_js(self, a: &mut Scope<'scope, '_>) -> Result<Value<'scope>, Error> {
        match self.0 {
            Some(text) => text.into_js(a),
            None => Ok(Value::Null),
        }
    }
}

/// Makes `Err(text)` a JavaScript Error.
fn thrown<T>(a: &mut Scope<'_, '_>, result: Result<T, String>) -> Result<T, Error> {
    result.map_err(|text| a.throw(ErrorKind::Error, &text))
}

/// Writes one line on stdout. A reader that is gone is no error here: then stdin ends too, and with it the process.
pub fn print_line(text: &str) {
    let mut out = std::io::stdout().lock();
    let _ = writeln!(out, "{text}").and_then(|()| out.flush());
}

/// Starts the thread that reads stdin: the first line is for `startup()`, the end ends the process.
pub fn watch_stdin() {
    LazyLock::force(&START);
    std::thread::spawn(|| {
        let mut stdin = std::io::stdin().lock();
        let mut line = Vec::new();
        let _ = stdin.by_ref().take(MAX_STARTUP + 1).read_until(b'\n', &mut line);
        if line.pop_if(|b| *b == b'\n').is_some() {
            let _ = STARTUP.set(String::from_utf8(line).map_err(|_| "the first line of stdin is not valid UTF-8"));
        } else if line.len() as u64 > MAX_STARTUP {
            let _ = STARTUP.set(Err("the first line of stdin is longer than 4 MB"));
        }
        // What follows the first line is ignored. An error counts as the end.
        let _ = std::io::copy(&mut stdin, &mut std::io::sink());
        std::process::exit(0)
    });
}

pub struct RelayHost;

#[j8::module("relay:host")]
impl RelayHost {
    /// Waits for the first line of stdin.
    fn startup(a: &mut Scope<'_, '_>) -> Result<String, Error> {
        thrown(a, STARTUP.wait().clone().map_err(str::to_owned))
    }

    fn listen(a: &mut Scope<'_, '_>, host: &str, port: f64, max_body: f64) -> Result<f64, Error> {
        http::set_max_body(max_body);
        #[expect(clippy::cast_possible_truncation, clippy::cast_sign_loss, reason = "checked just before")]
        let bound = if port.fract() == 0.0 && (0.0..=65535.0).contains(&port) { server::listen(host, port as u16) } else { Err(format!("{port} is not a port number")) };
        thrown(a, bound.map(f64::from))
    }

    fn next<'scope>(a: &mut Scope<'scope, '_>, wait_ms: f64) -> Result<Value<'scope>, Error> {
        if wait_ms.is_nan() {
            return Err(a.throw(ErrorKind::Type, "next(wait_ms) needs a number"));
        }
        let request = server::Next::new(wait_ms);
        Glue::spawn(a, async move { Glue::settle(OrNull(request.await)) })
    }

    fn helper<'scope>(a: &mut Scope<'scope, '_>, question: &str) -> Result<Value<'scope>, Error> {
        let answer = helper::Answer::to(question);
        Glue::spawn(a, async move { Glue::settle(OrNull(answer.await)) })
    }

    fn reply(a: &mut Scope<'_, '_>, id: f64, status: f64, headers_json: &str, body: String) -> Result<(), Error> {
        thrown(a, server::reply(id, status, headers_json, body))
    }

    fn stream(a: &mut Scope<'_, '_>, id: f64, status: f64, headers_json: &str) -> Result<(), Error> {
        thrown(a, server::stream(id, status, headers_json))
    }

    fn push(id: f64, text: String) -> bool {
        server::push(id, text)
    }

    fn now() -> f64 {
        SystemTime::now().duration_since(UNIX_EPOCH).unwrap_or_default().as_secs_f64()
    }

    fn mono() -> f64 {
        START.elapsed().as_secs_f64() * 1000.0
    }

    /// As Python's `hmac.compare_digest`: with different lengths, b is compared with itself and the answer is false.
    fn same(a: &str, b: &str) -> bool {
        let (a, b) = (a.as_bytes(), b.as_bytes());
        let (left, start) = if a.len() == b.len() { (a, 0) } else { (b, 1) };
        // black_box: the compiler must not end the loop at the first difference.
        left.iter().zip(b).fold(start, |diff, (x, y)| std::hint::black_box(diff | (x ^ y))) == 0
    }

    #[js(name = "sql_open")]
    fn sql_open(a: &mut Scope<'_, '_>, path: &str) -> Result<(), Error> {
        thrown(a, sql::open(path))
    }

    #[js(name = "sql_script")]
    fn sql_script(a: &mut Scope<'_, '_>, text: &str) -> Result<(), Error> {
        thrown(a, sql::script(text))
    }

    fn sql(a: &mut Scope<'_, '_>, query: &str, params: &str) -> Result<String, Error> {
        let ran = json::scalars(params).map_err(|e| format!("the SQL parameters are not a JSON array of plain values: {e}"));
        thrown(a, ran.and_then(|params| sql::run(query, params)))
    }

    fn print(text: &str) {
        print_line(text);
    }

    /// One line on stderr.
    fn warn(text: &str) {
        let _ = writeln!(std::io::stderr(), "{text}");
    }

    fn exit(code: i32) {
        std::process::exit(code)
    }
}

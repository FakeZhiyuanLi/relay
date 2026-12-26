//! HTTP/1.1 messages: reading a request, writing a reply. No sockets here, so the tests can feed it any bytes.
//!
//! This is a security boundary. Request smuggling needs two readers that disagree about where a request ends, so there is
//! one way to say it here, and everything unusual is refused instead of repaired:
//!   - a line ends with CR LF; a CR, LF or other control character anywhere else in the head is refused;
//!   - a header is `name: value` with nothing between the name and the colon; a line that starts with a space (an old
//!     way to continue a header) is refused;
//!   - the body is as long as the only Content-Length says (digits, nothing else), or empty without one; any
//!     Transfer-Encoding is refused, and so is a second Content-Length, even an equal one;
//!   - the body is always read, for every method, so the next byte is the start of the next request;
//!   - a body that is too long is not read, and the connection closes after the reply;
//!   - after a refusal the connection closes: nothing after a request that was not understood is read as a request.

use std::fmt::Write as _;
use std::io::{self, BufRead, Read as _};
use std::sync::atomic::{AtomicUsize, Ordering};

use crate::json;

pub const MAX_HEAD: usize = 32 * 1024; // the request line and the headers, with their line ends
pub const MAX_HEADERS: usize = 100;
pub const MAX_BODY: usize = 64 * 1024; // unless `listen` is told otherwise
const LARGEST_BODY: f64 = (4 * 1024 * 1024) as f64;

static BODY_LIMIT: AtomicUsize = AtomicUsize::new(MAX_BODY);

/// Sets the largest body; anything that is not a size from 1 byte to 4 MB is ignored.
pub fn set_max_body(bytes: f64) {
    if (1.0..=LARGEST_BODY).contains(&bytes) {
        #[expect(clippy::cast_possible_truncation, clippy::cast_sign_loss, reason = "checked just before")]
        BODY_LIMIT.store(bytes as usize, Ordering::Relaxed);
    }
}

#[derive(Debug, PartialEq)]
pub struct Request {
    pub method: String,
    pub target: String,
    /// Names in lower case, in order, duplicates included.
    pub headers: Vec<(String, String)>,
    pub body: String,
    /// Why there is no body: JavaScript refuses such a request itself, after it has checked the token.
    pub problem: Option<&'static str>,
    /// The connection closes after the reply.
    pub close: bool,
}

/// Why there is no request.
#[derive(Debug, PartialEq)]
pub enum Stop {
    /// The client left, or was silent for too long: nobody to answer.
    Gone,
    /// The answer (status and text); then the connection closes.
    Refuse(u16, &'static str),
}

impl From<io::Error> for Stop {
    fn from(_: io::Error) -> Self {
        Self::Gone
    }
}

fn bad<T>(text: &'static str) -> Result<T, Stop> {
    Err(Stop::Refuse(400, text))
}

/// Reads one line of the head and gives it without its CR LF. `left` is what remains of `MAX_HEAD`.
fn read_line(input: &mut impl BufRead, left: &mut usize) -> Result<Vec<u8>, Stop> {
    let mut line = Vec::new();
    *left -= input.by_ref().take(*left as u64).read_until(b'\n', &mut line)?;
    if line.last() != Some(&b'\n') {
        return Err(if *left == 0 { Stop::Refuse(431, "the request's headers are too large") } else { Stop::Gone });
    }
    line.pop();
    if line.pop() != Some(b'\r') {
        return bad("a line of the request does not end with CR LF");
    }
    if line.iter().any(|b| b.is_ascii_control() && *b != b'\t') {
        return bad("the request has a control character");
    }
    Ok(line)
}

/// A method or a header name: letters, digits and these signs, at least one (RFC 9110, "token").
fn is_token(bytes: &[u8]) -> bool {
    !bytes.is_empty() && bytes.iter().all(|b| b.is_ascii_alphanumeric() || b"!#$%&'*+-.^_`|~".contains(b))
}

/// One character for each byte (Latin-1), as Python's http.server reads a head.
fn latin1(bytes: &[u8]) -> String {
    bytes.iter().copied().map(char::from).collect()
}

/// Reads the next request. `go_on` is called when the client waits for `100 Continue` before it sends the body.
pub fn read_request(input: &mut impl BufRead, go_on: impl FnOnce() -> io::Result<()>) -> Result<Request, Stop> {
    let mut left = MAX_HEAD;

    // The request line: three parts with one space between them.
    let line = read_line(input, &mut left)?;
    let parts: Vec<&[u8]> = line.split(|b| *b == b' ').collect();
    let [method, target, version] = parts[..] else { return bad("the request line is malformed") };
    if !is_token(method) || target.is_empty() || !target.iter().all(u8::is_ascii_graphic) {
        return bad("the request line is malformed");
    }
    let old = match version {
        b"HTTP/1.1" => false,
        b"HTTP/1.0" => true,
        [b'H', b'T', b'T', b'P', b'/', a, b'.', b] if a.is_ascii_digit() && b.is_ascii_digit() => {
            return Err(Stop::Refuse(505, "the HTTP version is not 1.1 or 1.0"));
        }
        _ => return bad("the HTTP version is not 1.1 or 1.0"),
    };

    // The headers, up to the empty line.
    let mut headers: Vec<(String, String)> = Vec::new();
    loop {
        let line = read_line(input, &mut left)?;
        if line.is_empty() {
            break;
        }
        if headers.len() == MAX_HEADERS {
            return Err(Stop::Refuse(431, "the request has too many headers"));
        }
        let Some(colon) = line.iter().position(|b| *b == b':') else { return bad("a header has no colon") };
        let (name, value) = (&line[..colon], &line[colon + 1..]);
        if !is_token(name) {
            return bad("a header's name is malformed");
        }
        headers.push((latin1(name).to_ascii_lowercase(), latin1(value.trim_ascii())));
    }
    let values = |name: &'static str| headers.iter().filter(move |(n, _)| n == name).map(|(_, v)| v.as_str());

    // The body.
    if values("transfer-encoding").next().is_some() {
        return bad("Transfer-Encoding is not supported");
    }
    if values("content-length").count() > 1 {
        return bad("the request has more than one Content-Length");
    }
    let length = match values("content-length").next() {
        None => 0,
        Some(v) if v.is_empty() || !v.bytes().all(|b| b.is_ascii_digit()) => return bad("Content-Length is not a number"),
        Some(v) => v.parse().unwrap_or(usize::MAX), // digits only, so an error is a number that does not fit
    };
    let mut close = old || values("connection").flat_map(|v| v.split(',')).any(|v| v.trim().eq_ignore_ascii_case("close"));
    let mut problem = None;
    let mut body = String::new();
    let limit = BODY_LIMIT.load(Ordering::Relaxed);
    if length > limit {
        problem = Some(if limit == MAX_BODY { "the body is larger than 65536 bytes" } else { "the body is larger than the limit" });
        close = true; // what follows is the body, not a request
    } else {
        if !old && values("expect").any(|v| v.eq_ignore_ascii_case("100-continue")) {
            go_on()?;
        }
        let mut bytes = vec![0; length];
        input.read_exact(&mut bytes)?;
        match String::from_utf8(bytes) {
            Ok(text) => body = text,
            Err(_) => problem = Some("the body is not valid JSON"),
        }
    }
    Ok(Request { method: latin1(method), target: latin1(target), headers, body, problem, close })
}

impl Request {
    /// The request as JavaScript gets it. Of a header sent twice, the first counts, as in Python's `headers.get`.
    pub fn to_json(&self, id: u64) -> String {
        let mut out = format!("{{\"id\": {id}, \"method\": ");
        json::push_string(&mut out, &self.method);
        out.push_str(", \"target\": ");
        json::push_string(&mut out, &self.target);
        out.push_str(", \"headers\": {");
        for (i, (name, value)) in self.headers.iter().enumerate() {
            if self.headers[..i].iter().any(|(n, _)| n == name) {
                continue;
            }
            if i > 0 {
                out.push_str(", ");
            }
            json::push_string(&mut out, name);
            out.push_str(": ");
            json::push_string(&mut out, value);
        }
        out.push_str("}, \"body\": ");
        json::push_string(&mut out, &self.body);
        if let Some(text) = self.problem {
            out.push_str(", \"problem\": ");
            json::push_string(&mut out, text);
        }
        out.push('}');
        out
    }
}

#[derive(Debug)]
pub struct Reply {
    pub status: u16,
    pub headers: Vec<(String, String)>,
    pub body: String,
}

impl Reply {
    /// The host's own answer to a request it refuses.
    pub fn refusal(status: u16, text: &str) -> Self {
        let mut body = "{\"error\": ".to_owned();
        json::push_string(&mut body, text);
        body.push('}');
        Self { status, headers: vec![("Content-Type".to_owned(), "application/json; charset=utf-8".to_owned())], body }
    }

    /// The head of an answer whose body follows piece by piece and ends with the connection.
    pub fn stream_head(&self) -> Vec<u8> {
        let mut out = self.start();
        out.push_str("Connection: close\r\n\r\n");
        out.into_bytes()
    }

    /// The status line and the headers. A header that could break the head (a name that is no token, a value with CR, LF or NUL) is
    /// left out, and so is one that is the host's business: the length, the encoding and the end of the connection.
    fn start(&self) -> String {
        let mut out = format!("HTTP/1.1 {} {}\r\n", self.status, reason(self.status));
        for (name, value) in &self.headers {
            let ours = ["content-length", "transfer-encoding", "connection"].iter().any(|n| name.eq_ignore_ascii_case(n));
            if is_token(name.as_bytes()) && !ours && !value.contains(['\r', '\n', '\0']) {
                _ = write!(out, "{name}: {value}\r\n");
            }
        }
        out
    }

    /// The bytes to send.
    pub fn to_bytes(&self, to_head: bool, close: bool) -> Vec<u8> {
        let mut out = self.start();
        // 204 and 304 never have a body, so a client does not read one.
        let bodyless = matches!(self.status, 204 | 304);
        if !bodyless {
            _ = write!(out, "Content-Length: {}\r\n", self.body.len());
        }
        out.push_str(if close { "Connection: close\r\n\r\n" } else { "Connection: keep-alive\r\n\r\n" });
        if !bodyless && !to_head {
            out.push_str(&self.body);
        }
        out.into_bytes()
    }
}

fn reason(status: u16) -> &'static str {
    match status {
        200 => "OK",
        201 => "Created",
        202 => "Accepted",
        204 => "No Content",
        301 => "Moved Permanently",
        302 => "Found",
        303 => "See Other",
        304 => "Not Modified",
        400 => "Bad Request",
        401 => "Unauthorized",
        403 => "Forbidden",
        404 => "Not Found",
        405 => "Method Not Allowed",
        409 => "Conflict",
        413 => "Content Too Large",
        415 => "Unsupported Media Type",
        422 => "Unprocessable Content",
        429 => "Too Many Requests",
        431 => "Request Header Fields Too Large",
        500 => "Internal Server Error",
        501 => "Not Implemented",
        502 => "Bad Gateway",
        503 => "Service Unavailable",
        504 => "Gateway Timeout",
        505 => "HTTP Version Not Supported",
        _ => "Other",
    }
}

#[cfg(test)]
mod tests {
    use std::io::{BufReader, Read};

    use super::*;

    /// Gives `data` in pieces of `step` bytes, as a slow network would.
    struct Pieces<'a> {
        data: &'a [u8],
        step: usize,
    }

    impl Read for Pieces<'_> {
        fn read(&mut self, buf: &mut [u8]) -> io::Result<usize> {
            let n = self.step.min(buf.len()).min(self.data.len());
            buf[..n].copy_from_slice(&self.data[..n]);
            self.data = &self.data[n..];
            Ok(n)
        }
    }

    /// Every request in `data` and what ended the reading; the same for every size of the pieces.
    fn all(data: &[u8]) -> (Vec<Request>, Stop) {
        let read = |step| {
            let mut input = BufReader::with_capacity(4096, Pieces { data, step });
            let mut requests = Vec::new();
            loop {
                match read_request(&mut input, || Ok(())) {
                    Ok(r) => requests.push(r),
                    Err(stop) => return (requests, stop),
                }
            }
        };
        let whole = read(usize::MAX);
        for step in [1, 2, 3, 7, 1000] {
            assert_eq!(read(step), whole, "in pieces of {step}");
        }
        whole
    }

    /// The status of the refusal of the first request in `data`.
    fn refused(data: &[u8]) -> u16 {
        match all(data) {
            (requests, Stop::Refuse(status, _)) if requests.is_empty() => status,
            other => panic!("{:?} gave {other:?}", String::from_utf8_lossy(&data[..data.len().min(200)])),
        }
    }

    fn one(data: &[u8]) -> Request {
        let (mut requests, stop) = all(data);
        assert_eq!((requests.len(), &stop), (1, &Stop::Gone));
        requests.remove(0)
    }

    #[test]
    fn a_request() {
        let r = one(b"POST /messages?x=1 HTTP/1.1\r\nHost: a\r\nAUTHORIZATION:  Bearer x y \t\r\nEmpty:\r\nContent-Length: 6\r\n\r\n{\"\xc3\xa9\"}");
        assert_eq!((r.method.as_str(), r.target.as_str(), r.body.as_str(), r.close), ("POST", "/messages?x=1", "{\"\u{e9}\"}", false));
        let headers: Vec<(&str, &str)> = r.headers.iter().map(|(n, v)| (n.as_str(), v.as_str())).collect();
        assert_eq!(headers, [("host", "a"), ("authorization", "Bearer x y"), ("empty", ""), ("content-length", "6")]);
    }

    #[test]
    fn pipelined_requests_keep_their_bytes() {
        let (requests, stop) = all(b"POST /1 HTTP/1.1\r\nContent-Length: 3\r\n\r\nGETGET /2 HTTP/1.1\r\n\r\nGET /3 HTTP/1.1\r\nContent-Length: 1\r\n\r\nxHEAD /4 HTTP/1.1\r\n\r\n");
        let seen: Vec<(&str, &str, &str)> = requests.iter().map(|r| (r.method.as_str(), r.target.as_str(), r.body.as_str())).collect();
        assert_eq!(seen, [("POST", "/1", "GET"), ("GET", "/2", ""), ("GET", "/3", "x"), ("HEAD", "/4", "")]);
        assert_eq!(stop, Stop::Gone);
    }

    #[test]
    fn a_client_that_leaves_in_the_middle_gets_no_answer() {
        for part in [&b""[..], b"GET", b"GET / HTTP/1.1\r\n", b"GET / HTTP/1.1\r\nA: b\r", b"GET / HTTP/1.1\r\nContent-Length: 5\r\n\r\nabc"] {
            assert_eq!(all(part), (vec![], Stop::Gone));
        }
    }

    #[test]
    fn keep_alive_and_close() {
        assert!(!one(b"GET / HTTP/1.1\r\n\r\n").close);
        assert!(!one(b"GET / HTTP/1.1\r\nConnection: keep-alive\r\n\r\n").close);
        assert!(one(b"GET / HTTP/1.1\r\nConnection: Close\r\n\r\n").close);
        assert!(one(b"GET / HTTP/1.1\r\nConnection: x\r\nConnection: y , close\r\n\r\n").close);
        assert!(one(b"GET / HTTP/1.0\r\nConnection: keep-alive\r\n\r\n").close);
    }

    #[test]
    fn malformed_request_lines() {
        for line in [
            &b""[..],
            b"GET",
            b"GET /",
            b"GET  / HTTP/1.1",
            b" GET / HTTP/1.1",
            b"GET / HTTP/1.1 ",
            b"GET /a b HTTP/1.1",
            b"GET\t/ HTTP/1.1",
            b"G(T / HTTP/1.1",
            b"GET / HTTP/1.10",
            b"GET / http/1.1",
            b"GET /\x01 HTTP/1.1",
            b"GET /\x00 HTTP/1.1",
            b"GET /\x7f HTTP/1.1",
            b"GET /\t HTTP/1.1",
            b"GET /\r HTTP/1.1",
            b"GET /\xc3\xa9 HTTP/1.1",
        ] {
            assert_eq!(refused(&[line, b"\r\nA: b\r\n\r\n"].concat()), 400, "{:?}", String::from_utf8_lossy(line));
        }
        for line in [b"GET / HTTP/2.0", b"GET / HTTP/9.9", b"GET / HTTP/1.2"] {
            assert_eq!(refused(&[&line[..], b"\r\nA: b\r\n\r\n"].concat()), 505, "{:?}", String::from_utf8_lossy(line));
        }
    }

    #[test]
    fn malformed_headers() {
        for header in [&b"no colon"[..], b": x", b"A : x", b" A: x", b"\tA: x", b"A: b\r\n continued", b"A\x00: x", b"A: \x00", b"A: b\rC: d", b"\xc3\xa9: x", b"A: \x1b", b"\r"] {
            assert_eq!(refused(&[b"GET / HTTP/1.1\r\n", header, b"\r\n\r\n"].concat()), 400, "{:?}", String::from_utf8_lossy(header));
        }
    }

    #[test]
    fn a_line_must_end_with_cr_lf() {
        assert_eq!(refused(b"GET / HTTP/1.1\nA: b\r\n\r\n"), 400);
        assert_eq!(refused(b"GET / HTTP/1.1\r\nA: b\n\r\n"), 400);
        assert_eq!(refused(b"GET / HTTP/1.1\r\nA: b\r\n\n"), 400);
    }

    #[test]
    fn the_body_has_one_plain_length() {
        for headers in [
            "Transfer-Encoding: chunked",
            "transfer-encoding: identity",
            "Transfer-Encoding:",
            "Content-Length: 3\r\nTransfer-Encoding: chunked",
            "Transfer-Encoding: chunked\r\nContent-Length: 3",
            "Content-Length: 3\r\nContent-Length: 3",
            "Content-Length: 3\r\ncontent-length: 4",
            "Content-Length: 3, 3",
            "Content-Length: +3",
            "Content-Length: -3",
            "Content-Length: 0x3",
            "Content-Length: 3.0",
            "Content-Length: 3 3",
            "Content-Length:",
            "Content-Length: \u{663}",
        ] {
            assert_eq!(refused(format!("POST / HTTP/1.1\r\n{headers}\r\n\r\nabc").as_bytes()), 400, "{headers:?}");
        }
        assert_eq!(one(b"POST / HTTP/1.1\r\nContent-Length: 0003\r\n\r\nabc").body, "abc");
    }

    #[test]
    fn nothing_is_read_after_a_refusal() {
        let (requests, stop) = all(b"GET /1 HTTP/1.1\r\n\r\nPOST /2 HTTP/1.1\r\nTransfer-Encoding: chunked\r\n\r\n0\r\n\r\nGET /3 HTTP/1.1\r\n\r\n");
        assert_eq!(requests.len(), 1);
        assert!(matches!(stop, Stop::Refuse(400, _)));
    }

    #[test]
    fn the_largest_body() {
        let post = |n: usize| [format!("POST / HTTP/1.1\r\nContent-Length: {n}\r\n\r\n").into_bytes(), vec![b'a'; n]].concat();
        assert_eq!(one(&post(MAX_BODY)).body.len(), MAX_BODY);
        for data in [post(MAX_BODY + 1), b"POST / HTTP/1.1\r\nContent-Length: 99999999999999999999999999\r\n\r\n".to_vec()] {
            let r = read_request(&mut BufReader::new(&data[..]), || Ok(())).unwrap();
            assert_eq!((r.body.as_str(), r.problem, r.close), ("", Some("the body is larger than 65536 bytes"), true));
        }
    }

    #[test]
    fn a_body_is_utf8() {
        for data in [&b"POST / HTTP/1.1\r\nContent-Length: 2\r\n\r\n\xc3("[..], b"POST / HTTP/1.1\r\nContent-Length: 1\r\n\r\n\xc3"] {
            let r = one(data);
            assert_eq!((r.body.as_str(), r.problem, r.close), ("", Some("the body is not valid JSON"), false));
        }
    }

    #[test]
    fn the_largest_head() {
        // A head of exactly n bytes, with one long header.
        let head = |n: usize| {
            let (start, end) = ("GET / HTTP/1.1\r\nA: ", "\r\n\r\n");
            format!("{start}{}{end}", "a".repeat(n - start.len() - end.len())).into_bytes()
        };
        assert_eq!(one(&head(MAX_HEAD)).headers.len(), 1);
        assert_eq!(refused(&head(MAX_HEAD + 1)), 431);
        assert_eq!(refused(&head(MAX_HEAD * 3)), 431);
        assert_eq!(refused(&vec![b'a'; MAX_HEAD]), 431, "a request line with no end");
    }

    #[test]
    fn the_most_headers() {
        let get = |n: usize| format!("GET / HTTP/1.1\r\n{}\r\n", "A: b\r\n".repeat(n)).into_bytes();
        assert_eq!(one(&get(MAX_HEADERS)).headers.len(), MAX_HEADERS);
        assert_eq!(refused(&get(MAX_HEADERS + 1)), 431);
    }

    #[test]
    fn expect_100_continue() {
        let asked = |data: &[u8]| {
            let mut asked = false;
            let got = read_request(&mut BufReader::new(data), || {
                asked = true;
                Ok(())
            });
            (asked, got.is_ok())
        };
        assert_eq!(asked(b"POST / HTTP/1.1\r\nExpect: 100-Continue\r\nContent-Length: 1\r\n\r\na"), (true, true));
        assert_eq!(asked(b"POST / HTTP/1.1\r\nContent-Length: 1\r\n\r\na"), (false, true));
        assert_eq!(asked(b"POST / HTTP/1.0\r\nExpect: 100-continue\r\nContent-Length: 1\r\n\r\na"), (false, true));
        assert_eq!(asked(b"POST / HTTP/1.1\r\nExpect: 100-continue\r\nContent-Length: 65537\r\n\r\n"), (false, true));
    }

    #[test]
    fn the_json_for_javascript() {
        let r = one(b"GET /\"\\ HTTP/1.1\r\nA: 1\r\na: 2\r\nB: \"\xe9\t\r\n\r\n");
        assert_eq!(r.to_json(7), r#"{"id": 7, "method": "GET", "target": "/\"\\", "headers": {"a": "1", "b": "\"é"}, "body": ""}"#);
        assert_eq!(one(b"GET / HTTP/1.1\r\n\r\n").to_json(1), r#"{"id": 1, "method": "GET", "target": "/", "headers": {}, "body": ""}"#);
    }

    #[test]
    fn replies() {
        let headers = [("X-A", "1"), ("X-B", "a\r\nX-C: 2"), ("X-D", "\0"), ("X-E\r\nX-F", "3"), ("content-length", "9"), ("Connection", "x"), ("Transfer-Encoding", "chunked")];
        let mut reply = Reply { status: 200, headers: headers.map(|(n, v)| (n.to_owned(), v.to_owned())).to_vec(), body: "h\u{e9}".to_owned() };
        let text = |r: &Reply, to_head, close| String::from_utf8(r.to_bytes(to_head, close)).unwrap();
        assert_eq!(text(&reply, false, false), "HTTP/1.1 200 OK\r\nX-A: 1\r\nContent-Length: 3\r\nConnection: keep-alive\r\n\r\nh\u{e9}");
        assert_eq!(text(&reply, true, true), "HTTP/1.1 200 OK\r\nX-A: 1\r\nContent-Length: 3\r\nConnection: close\r\n\r\n");
        reply.status = 204;
        assert_eq!(text(&reply, false, false), "HTTP/1.1 204 No Content\r\nX-A: 1\r\nConnection: keep-alive\r\n\r\n");
        assert!(text(&Reply::refusal(400, "a \"b\""), false, true).ends_with("\r\nConnection: close\r\n\r\n{\"error\": \"a \\\"b\\\"\"}"));
    }
}

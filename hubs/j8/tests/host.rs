//! The host program from the outside: runs the built binary with the small modules in tests/js/.

use std::io::{BufRead as _, BufReader, ErrorKind, Read as _, Write as _};
use std::net::TcpStream;
use std::path::{Path, PathBuf};
use std::process::{Child, ChildStdin, ChildStdout, Command, ExitStatus, Stdio};
use std::time::{Duration, Instant};

const SOON: Duration = Duration::from_secs(10);

struct Hub {
    child: Child,
    stdin: Option<ChildStdin>,
    stdout: BufReader<ChildStdout>,
}

impl Drop for Hub {
    fn drop(&mut self) {
        let _ = self.child.kill();
        let _ = self.child.wait();
    }
}

impl Hub {
    fn start(js: &Path, stdin: &str) -> Self {
        Self::start_with(js, stdin, &[])
    }

    fn start_with(js: &Path, stdin: &str, more: &[&str]) -> Self {
        let mut child = Command::new(env!("CARGO_BIN_EXE_relay-hub-j8")).arg("--js").arg(js).args(more).stdin(Stdio::piped()).stdout(Stdio::piped()).stderr(Stdio::piped()).spawn().unwrap();
        let mut input = child.stdin.take().unwrap();
        input.write_all(stdin.as_bytes()).unwrap();
        let stdout = BufReader::new(child.stdout.take().unwrap());
        Self { child, stdin: Some(input), stdout }
    }

    /// The server in tests/js/server and its port.
    fn server() -> (Self, u16) {
        let mut hub = Self::start(&js("server"), "{}\n");
        let port = hub.line().parse().expect("a port");
        (hub, port)
    }

    fn line(&mut self) -> String {
        let mut line = String::new();
        self.stdout.read_line(&mut line).unwrap();
        line.trim_end().to_owned()
    }

    fn ends(&mut self) -> ExitStatus {
        let start = Instant::now();
        loop {
            if let Some(status) = self.child.try_wait().unwrap() {
                return status;
            }
            assert!(start.elapsed() < SOON, "the process does not end");
            std::thread::sleep(Duration::from_millis(5));
        }
    }

    fn stderr(&mut self) -> String {
        let mut text = String::new();
        self.child.stderr.take().unwrap().read_to_string(&mut text).unwrap();
        text
    }
}

fn js(name: &str) -> PathBuf {
    Path::new(env!("CARGO_MANIFEST_DIR")).join("tests/js").join(name)
}

/// A directory for a test, with `text` as its main.js.
fn module(name: &str, text: &str) -> PathBuf {
    let dir = Path::new(env!("CARGO_TARGET_TMPDIR")).join(name);
    let _ = std::fs::remove_dir_all(&dir);
    std::fs::create_dir_all(&dir).unwrap();
    std::fs::write(dir.join("main.js"), text).unwrap();
    dir
}

/// One connection, kept open between requests.
struct Client(BufReader<TcpStream>);

struct Answer {
    status: u16,
    head: String,
    body: String,
}

impl Client {
    fn new(port: u16) -> Self {
        let stream = TcpStream::connect(("127.0.0.1", port)).unwrap();
        stream.set_read_timeout(Some(SOON)).unwrap();
        Self(BufReader::new(stream))
    }

    fn send(&mut self, bytes: &[u8]) {
        self.0.get_mut().write_all(bytes).unwrap();
    }

    fn head(&mut self) -> String {
        let mut head = String::new();
        while !head.ends_with("\r\n\r\n") {
            assert!(self.0.read_line(&mut head).unwrap() > 0, "the connection closed after {head:?}");
        }
        head
    }

    fn answer(&mut self, to_head: bool) -> Answer {
        let head = self.head();
        let status = head.split(' ').nth(1).unwrap().parse().unwrap();
        let length = head.lines().find_map(|l| l.strip_prefix("Content-Length: ")).unwrap().parse().unwrap();
        let mut body = vec![0; if to_head { 0 } else { length }];
        self.0.read_exact(&mut body).unwrap();
        Answer { status, head, body: String::from_utf8(body).unwrap() }
    }

    fn get(&mut self, target: &str) -> Answer {
        self.send(format!("GET {target} HTTP/1.1\r\nHost: x\r\n\r\n").as_bytes());
        self.answer(false)
    }

    /// True when the server has closed the connection and nothing more comes.
    fn closed(&mut self) -> bool {
        match self.0.read(&mut [0; 1]) {
            Ok(n) => n == 0,
            Err(e) => e.kind() == ErrorKind::ConnectionReset,
        }
    }
}

fn until_held(client: &mut Client, n: usize) {
    let start = Instant::now();
    while client.get("/held").body != n.to_string() {
        assert!(start.elapsed() < SOON, "not all requests arrive");
        std::thread::sleep(Duration::from_millis(5));
    }
}

#[test]
fn every_function() {
    let dir = Path::new(env!("CARGO_TARGET_TMPDIR")).join("checks");
    let _ = std::fs::remove_dir_all(&dir);
    std::fs::create_dir_all(&dir).unwrap();
    let mut hub = Hub::start(&js("checks"), &format!("{{\"hello\": \"wörld 😀\", \"db\": {:?}}}\nmore, which is ignored\n", dir.join("test.db")));
    let status = hub.ends();
    let mut out = String::new();
    hub.stdout.read_to_string(&mut out).unwrap();
    assert_eq!((status.code(), hub.stderr().as_str()), (Some(0), ""), "after: {out}");
    assert!(out.ends_with("ok sql\ndone é😀\n"), "{out}");
}

#[test]
fn requests_and_replies() {
    let (_hub, port) = Hub::server();
    let mut c = Client::new(port);
    let a = c.get("/state?x=1&y=%20");
    assert_eq!((a.status, a.body.as_str()), (200, r#"{"id": 1, "method": "GET", "target": "/state?x=1&y=%20", "headers": {"host": "x"}, "body": ""}"#));
    assert_eq!(a.head, format!("HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: keep-alive\r\n\r\n", a.body.len()));

    // The largest body, any Unicode, on the same connection.
    let text = "é😀\u{1}\u{10ffff}\"\\".repeat(4681);
    assert!(text.len() > 60_000 && text.len() <= 65536);
    c.send(format!("POST /echo HTTP/1.1\r\nContent-Length: {}\r\n\r\n{text}", text.len()).as_bytes());
    let a = c.answer(false);
    assert!(a.body.contains(&text.replace('\\', "\\\\").replace('"', "\\\"").replace('\u{1}', "\\u0001")), "the body came back wrong");

    // HEAD has the length and no body: the next answer starts right after it.
    c.send(b"HEAD /x HTTP/1.1\r\n\r\n");
    assert!(c.answer(true).head.contains("Content-Length: 7"));
    let a = c.get("/twice");
    assert_eq!((a.status, a.body.as_str()), (201, "first"));
    assert!(a.head.contains("X-One: 1\r\n") && !a.head.contains("X-Bad") && !a.head.contains("X-Two"));
    assert_eq!(c.get("/held").body, "0", "the second reply went nowhere");

    // Pipelined: the answers come in the order of the requests.
    c.send(b"POST /1 HTTP/1.1\r\nContent-Length: 3\r\n\r\nGETGET /2 HTTP/1.1\r\n\r\nGET /3 HTTP/1.1\r\nConnection: close\r\n\r\n");
    for (target, body) in [("/1", "GET"), ("/2", ""), ("/3", "")] {
        let a = c.answer(false);
        assert!(a.body.contains(&format!("\"target\": \"{target}\"")) && a.body.ends_with(&format!("\"body\": \"{body}\"}}")), "{}", a.body);
    }
    assert!(c.closed());

    let mut c = Client::new(port);
    c.send(b"GET / HTTP/1.0\r\n\r\n");
    assert!(c.answer(false).head.contains("Connection: close"));
    assert!(c.closed());

    let mut c = Client::new(port);
    c.send(b"POST / HTTP/1.1\r\nExpect: 100-continue\r\nContent-Length: 2\r\n\r\n");
    assert_eq!(c.head(), "HTTP/1.1 100 Continue\r\n\r\n");
    c.send(b"ok");
    assert!(c.answer(false).body.ends_with("\"body\": \"ok\"}"));
}

#[test]
fn refusals_reach_the_client() {
    let (_hub, port) = Hub::server();
    let long = format!("GET / HTTP/1.1\r\nA: {}\r\n\r\n", "a".repeat(100_000)).into_bytes();
    for (bytes, status) in [
        (&b"GET / HTTP/1.1\r\nTransfer-Encoding: chunked\r\nContent-Length: 1\r\n\r\n0\r\n\r\nGET /held HTTP/1.1\r\n\r\n"[..], 400),
        (b"GET /\x01 HTTP/1.1\r\n\r\n", 400),
        (&long, 431), // sent whole before the answer is read: the answer must survive the close
    ] {
        let mut c = Client::new(port);
        c.send(bytes);
        let a = c.answer(false);
        assert_eq!(a.status, status);
        assert!(a.head.contains("Connection: close\r\n") && a.head.contains("Content-Type: application/json") && a.body.starts_with("{\"error\": \""), "{}{}", a.head, a.body);
        assert!(c.closed(), "nothing after the refused request is answered");
    }
    assert!(Client::new(port).get("/").body.starts_with("{\"id\": 1,"), "JavaScript saw none of them");
}

#[test]
fn a_body_that_cannot_be_used_is_for_javascript_to_refuse() {
    let (_hub, port) = Hub::server();
    let mut c = Client::new(port);
    c.send(b"POST / HTTP/1.1\r\nContent-Length: 1\r\n\r\n\xff");
    assert!(c.answer(false).body.ends_with("\"body\": \"\", \"problem\": \"the body is not valid JSON\"}"));
    c.send(&[b"POST / HTTP/1.1\r\nContent-Length: 200000\r\n\r\n".to_vec(), vec![b'a'; 200_000]].concat());
    let a = c.answer(false);
    assert!(a.head.contains("Connection: close\r\n") && a.body.ends_with("\"problem\": \"the body is larger than 65536 bytes\"}"), "{}{}", a.head, a.body);
    assert!(c.closed(), "the rest of the body is not read as a request");
}

#[test]
fn sixty_long_polls_and_the_connection_limit() {
    let (_hub, port) = Hub::server();
    let mut control = Client::new(port);
    for round in 0..3 {
        let mut held: Vec<Client> = (0..60).map(|_| Client::new(port)).collect();
        for (i, c) in held.iter_mut().enumerate() {
            c.send(b"GET /hold HTTP/1.1\r\n\r\n");
            until_held(&mut control, i + 1); // so the i-th client is the i-th in the list
        }
        // 61 connections are open; three more fit, the next is closed at once.
        let mut more: Vec<Client> = (0..3).map(|_| Client::new(port)).collect();
        assert_eq!(more[2].get("/held").body, "60");
        assert!(Client::new(port).closed());
        assert_eq!(control.get("/release").body, "60");
        for (i, c) in held.iter_mut().enumerate() {
            assert_eq!(c.answer(false).body, format!("released {i}"), "round {round}");
            assert_eq!(c.get("/held").body, "0", "the connection goes on");
        }
        drop((held, more));
        wait_for_places(port);
    }
}

/// Waits until the server has seen that the clients of a test are gone.
fn wait_for_places(port: u16) {
    let start = Instant::now();
    loop {
        let mut clients: Vec<Client> = (0..63).map(|_| Client::new(port)).collect();
        let served = clients.iter_mut().all(|c| c.0.get_mut().write_all(b"GET /held HTTP/1.1\r\n\r\n").is_ok() && !c.closed());
        drop(clients);
        if served {
            std::thread::sleep(Duration::from_millis(100));
            return;
        }
        assert!(start.elapsed() < SOON, "places are not given back");
        std::thread::sleep(Duration::from_millis(50));
    }
}

#[test]
fn clients_that_leave_while_they_wait() {
    let (_hub, port) = Hub::server();
    let mut control = Client::new(port);
    for _ in 0..2 {
        let mut held: Vec<Client> = (0..60).map(|_| Client::new(port)).collect();
        for c in &mut held {
            c.send(b"GET /hold HTTP/1.1\r\n\r\n");
        }
        until_held(&mut control, 60);
        drop(held);
        assert_eq!(control.get("/release").body, "60", "replies to clients that left do nothing");
        wait_for_places(port);
    }
    assert_eq!(control.get("/held").body, "0");
}

#[test]
fn the_end_of_stdin_ends_the_process() {
    let (mut hub, port) = Hub::server();
    let mut c = Client::new(port);
    c.send(b"GET /hold HTTP/1.1\r\n\r\n");
    until_held(&mut Client::new(port), 1);
    assert!(hub.child.try_wait().unwrap().is_none());
    drop(hub.stdin.take());
    assert_eq!(hub.ends().code(), Some(0));

    // Also while JavaScript is busy, and before the first line came.
    let (mut hub, port) = Hub::server();
    Client::new(port).send(b"GET /spin HTTP/1.1\r\n\r\n");
    assert_eq!(hub.line(), "spinning");
    drop(hub.stdin.take());
    assert_eq!(hub.ends().code(), Some(0));

    let mut hub = Hub::start(&js("server"), "{\"no line end\": 1}");
    drop(hub.stdin.take());
    assert_eq!(hub.ends().code(), Some(0));
}

#[test]
fn an_error_ends_the_process_with_its_stack() {
    // In the event loop, long after the start.
    let (mut hub, port) = Hub::server();
    Client::new(port).send(b"GET /throw HTTP/1.1\r\n\r\n");
    assert_eq!(hub.ends().code(), Some(1));
    let text = hub.stderr();
    assert!(text.contains("RangeError: thrown on purpose\n    at fail (") && text.contains("server/main.js:"), "{text}");

    for (name, main, want) in [
        ("throws", "function f() { null.x; }\nf();", "main.js:1:"),
        ("throws_later", "import { next } from 'relay:host';\nawait next(1);\nthrow new Error('later');", "Error: later\n    at "),
        ("rejects", "import { next } from 'relay:host';\nPromise.reject(new Error('nobody listens'));\nawait next(-1);", "Error: nobody listens\n    at "),
        ("no_error", "throw 'only text';", "only text"),
        ("syntax", "let a = ;", "main.js"),
        ("no_import", "import './missing.js';", "missing.js"),
        ("stuck", "await new Promise(() => {});", "a promise that nothing will settle"),
        ("sql", "import { sql_open, sql } from 'relay:host';\nsql_open(':memory:');\nsql('SELECT * FROM missing', '[]');", "Error: no such table: missing\n    at "),
    ] {
        let mut hub = Hub::start(&module(name, main), "{}\n");
        assert_eq!(hub.ends().code(), Some(1), "{name}");
        let text = hub.stderr();
        eprintln!("--- {name}\n{text}");
        assert!(text.contains(want), "{name}: {text}");
    }
}

#[test]
fn exit_and_the_plain_end() {
    let (mut hub, port) = Hub::server();
    Client::new(port).send(b"GET /exit HTTP/1.1\r\n\r\n");
    assert_eq!(hub.ends().code(), Some(7));
    let mut hub = Hub::start(&module("ends", "console.log('bye');"), "{}\n");
    assert_eq!(hub.ends().code(), Some(0));
    assert_eq!(hub.line(), "bye");
}

#[test]
fn a_first_line_that_is_too_long() {
    let main = "import { startup, print } from 'relay:host';\ntry { print(String(startup().length)); } catch (e) { print(e.message); }";
    let dir = module("long_line", main);
    let four_mb = 4 * 1024 * 1024;
    let mut hub = Hub::start(&dir, &("a".repeat(four_mb) + "\n"));
    assert_eq!(hub.line(), four_mb.to_string());
    let mut hub = Hub::start(&dir, &"a".repeat(four_mb + 1));
    assert_eq!(hub.line(), "the first line of stdin is longer than 4 MB");
}

#[test]
fn the_helper_answers_in_any_order_and_its_end_leaves_nobody_waiting() {
    let main = "import { startup, helper, print } from 'relay:host';\n\
        startup();\n\
        print((await Promise.all(['\"a\"', '\"b\"'].map(helper))).join(' '));\n\
        print(String(await helper('\"end\"')) + ' ' + String(await helper('\"late\"')) + ' ' + String(await helper('two\\nlines')));\n";
    // Answers the second question first, does not answer the third, and ends.
    let script = "read a; read b; echo noise; echo \"${b}2\"; echo \"${a}1\"; read c";
    let mut hub = Hub::start_with(&module("helper", main), "{}\n", &["--helper", "/bin/sh", "-c", script]);
    assert_eq!(hub.line(), "\"a\"1 \"b\"2");
    assert_eq!(hub.line(), "null null null");
    assert!(hub.ends().success());
}

#[test]
fn without_a_helper_there_is_no_answer_and_a_wrong_one_is_an_error() {
    let main = "import { helper, print } from 'relay:host'; print(String(await helper('1')));";
    let mut hub = Hub::start(&module("no-helper", main), "{}\n");
    assert_eq!(hub.line(), "null");
    let mut hub = Hub::start_with(&module("bad-helper", main), "{}\n", &["--helper", "/no/such/program"]);
    assert!(!hub.ends().success());
    assert!(hub.stderr().contains("the helper does not start"));
}

#[test]
fn the_largest_body_is_what_listen_was_told() {
    let main = "import { listen, next, reply, print } from 'relay:host'; print(String(listen('127.0.0.1', 0, 200000)));\n\
        for (;;) { const r = JSON.parse(await next(-1)); reply(r.id, 200, '{}', r.problem ?? String(r.body.length)); }";
    let mut hub = Hub::start(&module("large-body", main), "{}\n");
    let port = hub.line().parse().unwrap();
    for (size, answer) in [(200_000, "200000"), (200_001, "the body is larger than the limit")] {
        let mut client = Client::new(port);
        client.send(format!("POST / HTTP/1.1\r\nContent-Length: {size}\r\n\r\n").as_bytes());
        client.send(&vec![b'x'; size]);
        assert_eq!(client.answer(false).body, answer);
    }
}

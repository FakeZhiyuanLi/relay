# The host program (Rust): what JavaScript gets from it

`relay-hub-j8 --js DIR` runs DIR/main.js as an ES module on j8 (crate j8 =0.7.1, default features + lockfree; no JIT;
rusqlite 0.37 bundled; no other crates). It is a trial for practice days. The module `relay:host`:

- `startup()` → string: the first line of the program's stdin (one JSON object, up to 4 MB: config and tokens). When
  stdin later reaches its end, the process exits with code 0 at once: the parent is gone. (So a killed parent never
  leaves a hub behind.)
- `listen(host, port, max_body)` → number: starts the HTTP server; the bound port. Throws an Error with a clear text on failure. `max_body`: the largest
  body in bytes, up to 4 MB.
- `helper(text)` → Promise<string|null>: asks the program that `--helper COMMAND...` names; `text` is one line of JSON. The helper reads lines
  `NUMBER JSON` and answers with the same number, in any order. null when there is no helper or it has ended. It ends when its stdin does.
- `next(wait_ms)` → Promise<string|null>: the next HTTP request as JSON `{"id": n, "method": "GET", "target": "/state?x=1",
  "headers": {"authorization": "...", ...lower-case names...}, "body": "..."}`, and `"problem": "..."` in place of a body over 64 KB or not in UTF-8 (JavaScript answers those too, after
  its token check; after a body that is too long the connection closes); null once wait_ms passed with none
  (wait_ms may be 0, or -1 for no limit). Requests wait in arrival order. One call at a time is enough.
- `reply(id, status, headers_json, body)`: answers request `id`. headers_json is a JSON object of strings. The host adds
  Content-Length and `Connection`, and the reason phrase. A second reply, or one to a client that left, does nothing.
- `stream(id, status, headers_json)`: answers request `id` with a body that follows piece by piece and ends with the connection. `push(id, text)` →
  boolean: the next piece; false when the reader is gone (noticed at a write) or 256 pieces behind.
- `now()` → number: Unix seconds, with fractions. `mono()` → number: monotonic milliseconds.
- `same(a, b)` → boolean: compares two strings' UTF-8 bytes in time that depends only on the length of b.
- `sql_open(path)`: opens (creates) the SQLite database, one per process (a second call replaces it); ":memory:" works.
- `sql_script(text)`: runs several statements (also BEGIN IMMEDIATE, COMMIT, ROLLBACK).
- `sql(query, params)` → string: runs one statement; params is a JSON array of null, number, string, boolean. A number that is
  a safe integer binds as INTEGER, another as REAL. Returns JSON `{"rows": [[...], ...], "last_id": n}`; numbers in the
  shortest form that reads back to the same f64 / i64; TEXT as JSON strings (valid JSON, any Unicode).
- `print(text)`: one line on stdout, flushed. `warn(text)`: one line on stderr. `exit(code)`: ends the process at once.
Errors from sql* and listen are thrown as JS Errors with SQLite's message.

HTTP server: std only (std::net, threads; no reactor needed: at most 64 connections, a connection over that is closed at
once). HTTP/1.1 with keep-alive and Content-Length bodies; HTTP/1.0 closes. Read timeout 20 s per socket read; a
request that waits for its reply is not timed out (long polls take up to 30 s). Limits: request line + headers 32 KB,
100 headers, body 64 KB. The host itself answers, with JSON `{"error": "..."}` and `Connection: close`: 505 for an HTTP version other than 1.0 and 1.1, 400 for a malformed
request, both Content-Length and Transfer-Encoding, any Transfer-Encoding, duplicate or non-digit Content-Length; 431 for headers over the limit. Bytes after a request on the
same connection are the next request (no smuggling, no lost pipelined bytes). A target with control characters is 400.
`Expect: 100-continue` gets `HTTP/1.1 100 Continue`. HEAD is passed on like the rest; its reply carries no body.
Header values: reject CR/LF/NUL in reply headers (drop the header). When JS throws or its main module ends with an
error, print the error with its stack on stderr and exit with code 1.

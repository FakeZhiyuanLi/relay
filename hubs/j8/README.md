# The hub on j8 (a trial)

relay's hub with its rules in JavaScript, run by 0x00 Community's JavaScript engine [j8](https://github.com/0x00-Community/j8).
**For practice days only.** A real day runs on the Python hub (`relay serve`), which is unchanged, and so are the agents.

```sh
cd hubs/j8 && cargo build --release --locked        # once; Rust 1.100 was used
cd ../.. && python3 -m relay practice --scenario lost-machine --j8-hub
```

The day runs as always; the line it prints first says `(the hub on j8)`. Approve and answer with the `relay` commands or
with the [approval app](../../apps/README.md#on-j8).

## Parts

| Part | What it is |
| --- | --- |
| `js/` | The hub: the referee's rules (`rules.js`, `services.js`), the message checks (`protocol.js`), the log (`store.js`, `channel.js`) and the HTTP API (`server.js`). A port of the Python files with the same names, function by function. `PORT.md` has the conventions |
| `src/` | `relay-hub-j8`, a small Rust program: it embeds j8 and gives the JavaScript what an engine does not have, namely an HTTP server, SQLite, the clock and a safe comparison of tokens. `HOST.md` specifies it |
| `../../relay/practice_j8.py` | The simulation's side: it starts the program and drives it over HTTP |
| `test/` | The comparison with the Python hub |

The simulated agents and machines stay in the Python process. The hub takes their messages through one extra route,
`POST /practice`, open only to a token made for that day and passed to the program on its standard input. The program ends when
that input does, so it cannot outlive the practice day.

## How it is compared with the Python hub

- `tests/test_j8_hub.py`: every scenario of the simulation on both hubs: result, log, actions and refusals must be the same. And
  about 80 odd HTTP requests, which must get the same answers.
- `tests/test_practice.py`: the practice-day tests, run on both hubs.
- `test/record.py`, `test/fuzz.py`, `test/fuzz_services.py`: record every call to the channel, with the Python hub's answer and the
  referee's whole state after it: from relay's own test suite, and from invented days in which everybody acts at random.
- `test/replay.py`: gives the same calls to the hub on j8 and compares every answer. `test/replay.mjs` does it in Node.js,
  without the Rust program. `test/protocol_diff.py` compares the message checks alone.

Result (24 December 2026, j8 0.7.1, Apple M-series Mac): about 1,207,000 recorded calls gave the same answer and the same state on
j8, and all 18 scenarios gave the same log on both hubs. To see whether the comparison notices mistakes, small faults were planted in
the JavaScript, one at a time: 55 of the last 60 were noticed. An independent review then found what recorded days could not show, such as a
number (`1e999`) that ended the hub; those cases are fixed and part of the tests. A call took 1 to 2.5 ms over HTTP; the hub used 30 to 55 MB.

## What it does not have

The model queue, LabMon's facts, the console page, the report page and the event stream. A practice day needs none of them.

## Known differences

What a message may contain:

- JavaScript cannot tell `1.0` from `1`, so a slot sent as `1.0` is accepted; Python refuses it. Whole numbers above 2^53 lose digits.
- In an object, names that are whole numbers come first. It shows only in the order of a text.
- A field name with half a surrogate pair is refused with another text.
- Characters newer than Python 3.9's Unicode tables: a text may show them where Python shows an escape, and a new script's digits
  count as digits in a start time.
- A `check_result` whose `service` is a list or an object is refused; the Python hub has an internal error there.

HTTP, all outside what relay's own programs send:

- The host program refuses malformed requests itself, more strictly than Python (`HOST.md`), and without a CORS header.
- Unusual forms of a path (`//state`, `/state;x`, a whole URL) are not found. Methods other than GET, POST and OPTIONS get their 501 as
  JSON, not HTML.
- JSON nested thousands of levels deep, `after` beyond 64 bits, a token that is not ASCII: Python has an internal error, this hub answers.

## Notes on j8 0.7.1

It builds with stable Rust. The program around it is about 1,200 lines of Rust with its unit tests; HTTP takes more than half.
What we ran into:

- `JSON.parse('"\\ud800"')` gives U+FFFD instead of the lone surrogate, so a check for invalid text does not see it. `loads` in
  `js/py.js` works around it. Object names lose lone surrogates too.
- `console` has only `log`; there is no `setTimeout`, `queueMicrotask`, `TextEncoder`, `structuredClone` or `URL`.
- A syntax error names the file but not the line. `node --check` finds it.
- A Rust `None` arrives as `undefined`, not `null`.
- `DefaultPlatform::print` uses `println!`, which panics once standard output is closed (seen in its source).

j8 has no JIT compiler in this build: that needs nightly Rust.

## Licences

j8 is BSD-3-Clause, SQLite is public domain, and the other Rust crates are fetched at build time. Nothing of theirs is copied into this
repository.

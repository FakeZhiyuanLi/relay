# The hub on j8 (a trial)

relay's message board and its debate in JavaScript, run by 0x00 Community's JavaScript engine [j8](https://github.com/0x00-Community/j8).

- **Debates:** `relay debate serve QUESTION --j8` holds a live debate with real agents. The log, the debate's rules, the model queue and its
  budget run on j8. Nothing else changes: the agents, `relay debate page` and `relay debate carry` are the same.
- **Patch days:** `relay serve --j8` serves a real day: the log, the referee, the clock with its timeouts, the resuming after a restart, the model
  queue and its budget, the event stream. It has carried one real update with a real service (below). The Python hub (`relay serve`) is unchanged and the default, and
  either can go on with a run the other began.
- **Practice days:** `relay practice --j8-hub`.

The agents on the machines stay in Python.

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
| `js/debate.js`, `js/debate_server.js`, `js/models.js` | The debate (a port of `relay/debate.py`), its HTTP side (`relay/debate_live.py`) and the model queue with the budget (`ModelQueue` in `relay/hub.py`) |
| `js/live_server.js` | What only a real day needs: the clock's ticks, priorities in the model queue, the facts, the console, the report, the event stream |
| `../../relay/hub_j8.py`, `../../relay/hub_helper.py` | Starts the program for a real day; the helper that calls Claude, reads LabMon and draws the report for it |
| `../../relay/debate_j8.py`, `../../relay/model_helper.py` | Starts the program for a debate; the helper that calls Claude for it, with Anthropic's own library. The sign-in stays in the helper: the JavaScript sees questions, answers and prices |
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
- `test/fuzz_debate.py`: holds invented debates on both hubs at once. Both must take or refuse every answer with the same words, ask every
  machine the same thing after each, and end with the same log. `tests/test_debate_j8.py` has the live debate's own tests, on j8.
- `tests/test_live_j8.py`: the Python hub's own tests over HTTP, on j8; whole days in which agent programs move a running service; a killed
  hub, a long absence, and a run that both hubs serve in turn.
- `test/replay.py`: gives the same calls to the hub on j8 and compares every answer. `test/replay.mjs` does it in Node.js,
  without the Rust program. `test/protocol_diff.py` compares the message checks alone.

Result of 25 December 2026, with the rules as they are now: about 1,897,000 recorded calls gave the same answer and the same state, and so did
553 invented debates with about 15,900 answers. Of 20 faults planted in the debate, all were noticed but one that changes no result (which of two
plans with the same votes comes first: neither can win).

A real patch day (25 December 2026): four agents debated on j8 how one server should update and restart while a file-sharing service in daily use runs on it,
and carried out the plan with `relay serve --j8`. The service moved to another server, the first one updated, restarted and was checked from outside, and the
service came home: 989 read-only requests to the router's address, none failed; 585 of 585 files the same afterwards. New requests waited 1.8 and 2.5 seconds at the two
switches. The update was one small package, prepared for the test. The router, the movers and the agents are Python.

A dry patch day (25 December 2026) with `relay serve --j8`: four agents on their own servers, with Claude and LabMon, and nothing installed. They agreed, one server
waited for the owner's confirmation and its agreed start, and each was checked from outside. The hub was killed in mid-run and started again 75 seconds later:
nothing was lost, and the deadlines moved by that time. The Python hub reads the same state from the log.

A real debate (25 December 2026): four agents, each on its own server, debated over the network about their next updates, with Claude Opus 5.6. They agreed
in one round, in under two minutes and for $1.61, with 16 points raised and no answer refused. The same words given to the Python rules made the same log.

First result (24 December 2026, j8 0.7.1, Apple M-series Mac): about 1,207,000 recorded calls gave the same answer and the same state on
j8, and all 18 scenarios gave the same log on both hubs. To see whether the comparison notices mistakes, small faults were planted in
the JavaScript, one at a time: 55 of the last 60 were noticed. An independent review then found what recorded days could not show, such as a
number (`1e999`) that ended the hub; those cases are fixed and part of the tests. A call took 1 to 2.5 ms over HTTP; the hub used 30 to 55 MB.

## What it does not have

Another model than Claude (`provider = "anthropic"`), and settings that change while it runs. LabMon's facts, the report's page and the calls to
Claude come from its helper, in Python.

macOS's firewall holds connections from other machines until its owner allows the program (`relay-hub-j8`), and may ask again after a new build.

## Known differences

In a debate: the words after "the answer is not one JSON object:" are the JSON parser's own. An answer nested more than 20 levels deep is refused.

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

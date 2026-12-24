# Porting contract: relay's hub rules, Python to JavaScript on j8

A line-by-line port, not a redesign. `relay/*.py` is the specification: where this port and the Python differ in any
logged message, refusal, state or answer, the port is wrong. The result is checked by replaying every channel call that
relay's Python tests make and comparing the full referee state after each one.

## Files (ES modules, `hubs/j8/js/`)

| JavaScript | Python | exports (Python names) |
|---|---|---|
| py.js | (helpers) | read it first; use its helpers instead of writing new ones |
| config.js | config.py | `Config` |
| protocol.js | protocol.py | every public name, `InvalidMessage`, `utc_iso`, `normalize`, `public_view`, `visible_to`, `maybe_int`, `has_evidence`, the constants |
| services.js | services.py | the constants, `init_service_state(state, cfg)`, `class ServiceRules` |
| rules.js | rules.py | the constants, `Referee extends ServiceRules`, `Refusal`, `State`, `Expectation`, `Thread`, `snapshot(ref)`, `draft(...)`, `apply_opened_change`, `guests_block_reboot`, the text functions. Not `may_act*`, `_summary_held` (the agents' side) |
| store.js, channel.js, server.js, main.js | store.py, channel.py, hub.py | (the hub itself) |

No imports besides these files (no `node:`, no host module) in protocol, services, rules, config, py. No top-level state
that changes. Plain modern JavaScript that both Node 24 and j8 run; no decorators, no `eval`, no `structuredClone`
(use `deepcopy`), no `Intl`, no `toLocale*`, no `localeCompare`.

## Conventions

- Names stay the Python names, snake_case, methods and fields too (`ref.open_slot()`, `state.down_ts`). A Python
  `@property` becomes a getter. A `_private` method keeps its underscore.
- Keyword and default arguments become positional ones in the Python order with the same defaults, except:
  `draft(mtype, to, {body, re, data, expects, sender})` and `new Refusal(rule, reason, re = null, data = {})`, and any
  function with more than two optional parameters: an options object as its last parameter. Say in a comment.
- None is `null`. Never let `undefined` into state, a message or a result.
- A dict used as a table (keyed by machine, service, message id, version ...) is a `Map` with the natural key (numbers
  stay numbers). Every dict field of `State`, including those `init_service_state` adds, is a Map. A dict with fixed
  keys (a claim, a help's info, a move, a service's `svc` entry, a check request, a message, its `data`) is a plain
  object with the same keys. A Python set is a `Set`; a tuple or list is an array.
- Tuple keys: `state.expectations` is a Map keyed by the string `${id}:${kind}` (the Expectation's `key` stays
  `[id, kind]`); `open_helps` and `last_refusal` are Maps keyed by `${a}|${b}` with `str()` semantics for None ("None").
- Results that leave the referee (`summary()`, `schedule()`, `snapshot()`, message `data`) are plain JSON data: Maps
  become objects (`obj()`), Sets become sorted arrays where Python sorts them.
- `summary(now)`: same keys, with the same conditions for the optional ones. The key order does not matter.
- `snapshot(ref)`: every field of State, as in Python: threads as {rounds, parties, help_id, negotiators}, expectations
  as {waiting, types, deadline, loose, machine, closed}, others as they are, deep-copied.
- Errors: `InvalidMessage` for malformed messages, with byte-identical text.

## Traps (most port bugs are one of these)

- Truth: `if x:` with x a dict, list, set or Map needs `truthy(x)`; `x or y` too. `x and y` returns x when falsy.
- `x is None` vs falsy: 0 and "" are not None. `d.get(k)` on a plain object: `get(d, k)`; `k in d`: `has(d, k)`.
  A key present with value None: `d.get(k, default)` gives None, not the default: `get` does the same.
- Sort with `sorted()` from py.js, never with a bare `.sort()` (numbers would sort as text). `sorted(map.items())`
  sorts by key; `min(..., key=)` returns the first of equals.
- Iterating a dict while changing it, and `pop`: Python code copies first (`list(...)`); keep the copy.
- Dict order: a Map keeps the position of an existing key when it is set again, as a dict does; delete then set moves
  it to the end in both.
- `dict(x)`, `list(x)`, `{**x}` make copies: keep them. Aliasing matters as much: where Python stores the same object,
  store the same object.
- Integer division `//` is `floordiv`, `%` with negatives is `mod`, `int(x)` is `int`. `f"{x:02d}"`, `f"{x:.2f}"` need care.
- `==` on lists and dicts is `equal`. `x in (…)` with lists needs `equal`; with numbers or strings use `includes`.
- `isinstance(x, int)`: `is_int`; True is not an int here wherever Python excludes bool. In Python `True == 1`.
- `len(text)` and slices are in code points: `len`, `head`. `", ".join(...)` of non-strings raises in Python.
- f-strings show None as "None", True as "True", a float 5.0 as "5.0": use `str()` where the value may not be a string
  or an integer; look at what the value really is.
- `for … else`, chained comparisons (`a <= x < b`), walrus, conditional spreads `**({...} if c else {})`.
- Times are floats in seconds; message ids start at 1.
- Lambdas passed as predicates capture loop variables by reference in Python: check whether it matters.

Keep a short comment for each function saying what it does (one or two lines; the long reasons stay in the Python) and
keep the functions in the Python's order, so the two files can be read side by side.

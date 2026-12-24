# The approval app

A small desktop app for the person's side of a patch day, built with 0x00 Community's
[acdev](https://github.com/0x00-Community/acdev). It shows the plan the agents agreed on, the progress of the day and
the open questions. **Review in Tabby** opens [Tabby](https://github.com/FakeZhiyuanLi/tabby-acde) with the matching
`relay` command typed in. Nothing happens until you read it and press Enter.

relay itself stays in Python; the app only reads the hub.

## What it can and cannot do

These limits hold on acdev 1.x. On j8 a script in the page can get around them; see [below](#on-j8).

- It holds the hub's read-only **console** token, in its backend (on j8, see below, in its page). The hub refuses an
  approval sent with it. The person's token stays on the hub machine.
- It may open Tabby and nothing else (`"open": ["tabby"]`). acdev refuses it a terminal, so it cannot run a command.
- It builds commands from checked values: the version the hub waits on now, a listed machine, an open help. Text you
  write is quoted, and control characters (a newline would press Enter) are refused.
- Each command names its run (`--run`), so one left in Tabby from an earlier day does nothing on a later one.

## Try it with a practice day

A practice day is the simulator with you as the person. No real machine is touched.

1. On the hub machine, start the day and write the app's settings. `HOST` is the hub machine's address and `NAME` its
   SSH name:

   ```sh
   python3 -m relay practice --listen HOST:8191
   python3 -m relay --config ~/.local/state/relay/practice/relay.toml app-config \
     --out ~/.local/state/relay/practice/approve-app.json --ssh NAME
   ```

   `--scenario lost-machine` gives a day with a question to answer.
2. Copy that `approve-app.json` to `~/.config/relay/approve-app.json` on the Mac (mode 0600).
3. On the Mac, with [acdev 1.2.3](https://github.com/0x00-Community/acdev) and Node.js 22.3 or newer:

   ```sh
   node apps/start.js --tabby PATH/tabby-acde-v1.0.238-acde.2.tar.gz
   ```

For a real day, run `app-config` with the real hub's config instead.

## On j8

acdev 2.x runs pages on 0x00 Community's own JavaScript engine, [j8](https://github.com/0x00-Community/j8), in place of V8.
The same app runs there, **with practice days only** and on macOS only:

```sh
node apps/start.js --tabby PATH/tabby-acde-v1.0.238-acde.2.tar.gz --j8 PATH/acdev --scenario lost-machine
```

`PATH/acdev` is the program from the archive of acdev 2.2.2 or 2.2.1 (the versions tested). Unpack it into a folder of its
own: its installer can remove other versions. The command starts a practice day on this machine, builds the app, opens it, and ends
the day when the window closes. Several can run at once. It never reads `~/.config/relay`.

Why practice only: on acdev 2.x any script in a page can read files and start programs as you
([libacde#107](https://github.com/0x00-Community/libacde/issues/107)). So acdev runs in a macOS sandbox (`sandbox.js`)
that gives it:

- files: one new folder per run to write in. Of your home folder and the temporary folders it reads only that run, relay's
  own code and acdev;
- network: this practice day's hub, nothing else, and it cannot listen;
- a terminal session of its own, so it cannot type into the one you started it from;
- the few system services a window needs. No clipboard (so no copy and paste in Tabby), keychain, preferences,
  screenshots, or opening of other apps.

This is a second line of defence, not a guarantee. A script in a page can still:

- read files outside your home folder, such as installed apps;
- read this practice day's tokens, so it could approve the practice plan by itself;
- read the arguments of your other programs, and the environment variables of some;
- probably stop or start background services of your account: macOS takes those requests from a sandbox too.

The app refuses a run that is not a practice day. `RELAY_J8_DEVTOOLS=1` turns on acdev's debugger for work on the app itself;
pages can then also listen on the network.

What differs from acdev 1.x:

| On acdev 2.2.1 and 2.2.2 (both with j8 0.6.3) | What relay does |
| --- | --- |
| A backend has no network and no Node.js modules | `approve/j8/api.js` reads the hub from the page. Only a practice hub allows that (`--page-origin`) |
| `(object.method)()` loses `this` (fixed in j8 0.7.1, [j8#163](https://github.com/0x00-Community/j8/pull/163)) | `desktop/tabby-j8.js` rewrites those calls in Tabby |
| No WebAssembly in a page | A stand-in in Tabby, which fails if an inline image is drawn |
| Redraws without end in Tabby | Its translations no longer rewrite text that did not change |
| 256 MB for a page | Tabby gets up to 2 GB; it takes about 1 to 1.7 GB |
| Tabby's backend does not start | Left out. It serves only Tabby's own SSH client |

## How it is put together

- `approve/`: the app. `server.js` is its backend, `lib/` the logic with tests, `src/` the page.
- `start.js`, `j8.js`, `processes.js`, `sandbox.js`: start it on acdev 1.2.3, or on 2.x.
- `desktop/`: the small desktop both apps run in. acdev gives a terminal only to apps that ship inside a desktop, so
  `tabby.js` adds Tabby's release to the built desktop. It checks the release's SHA-256 and corrects two faults that
  lose or hide a command (one that arrives while Tabby starts, and one typed before a slow shell's prompt). They belong in
  tabby-acde; remove them here once a release has them.

Tests: `npm test` in `approve/` and in `desktop/` (after `npm ci`), and `node --test 'test/*.test.js'` here.

Neither acdev, its SDK nor Tabby is part of this repository. acdev is AGPL-3.0; relay is MIT.

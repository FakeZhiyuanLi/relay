# The approval app

A small desktop app for the person's side of a patch day, built with 0x00 Community's
[acdev](https://github.com/0x00-Community/acdev). It shows the plan the agents agreed on, the progress of the day and
the open questions. You approve the plan and answer the questions in it. Each choice asks for a second click before it
is sent. `relay approve` and `relay answer` do the same in a terminal on the hub machine.

relay itself stays in Python; the app only talks to the hub.

## What it can and cannot do

- It has a token of its own. With it the hub lets the app read the state and the messages, approve a plan and answer a
  question. It cannot stop a run, post as an agent, call the model or read the report.
- On acdev 1.x the token stays in the app's backend, and the page never gets it. On j8 the page holds it; see
  [below](#on-j8).
- It asks acdev for no capabilities: no terminal, no files, no other apps.
- An approval names the run and the version you saw. The hub refuses it when either has changed. An answer names the run
  and an open question.
- The confirming button works after a short moment, so a double click never approves anything.
- What the agents wrote is shown as text only, never as HTML.

Whoever can read `approve-app.json` can approve a plan, so keep it private (mode 0600; the app refuses it otherwise).

## Try it with a practice day

A practice day is the simulator with you as the person. No real machine is touched.

1. On the hub machine, start the day and write the app's settings. `HOST` is the hub machine's address:

   ```sh
   python3 -m relay practice --listen HOST:8191
   python3 -m relay --config ~/.local/state/relay/practice/relay.toml app-config \
     --out ~/.local/state/relay/practice/approve-app.json
   ```

   `--scenario lost-machine` gives a day with a question to answer.
2. Copy that `approve-app.json` to `~/.config/relay/approve-app.json` on the Mac (mode 0600).
3. On the Mac, with [acdev 1.2.3](https://github.com/0x00-Community/acdev) and Node.js 22.3 or newer:

   ```sh
   node apps/start.js
   ```

For a real day, run `app-config` with the real hub's config instead. A tokens file from before the app had its own token
needs `relay tokens` once, which adds it and keeps the others, and then a restart of the hub.

## On j8

acdev 2.x runs pages on 0x00 Community's own JavaScript engine, [j8](https://github.com/0x00-Community/j8), in place of V8.
The same app runs there, **with practice days only** and on macOS only:

```sh
node apps/start.js --j8 PATH/acdev --scenario lost-machine
```

`PATH/acdev` is the program from the archive of acdev 2.2.2 (tested, as is 2.2.1). Unpack it into a folder of its own: its
installer can remove other versions. The command starts a practice day on this machine, builds the app, opens it, and ends
the day when the window closes. Several can run at once. It never reads `~/.config/relay`.

Once on each Mac, turn macOS AutoFill off for acdev; without that the command stops and says so:

```sh
defaults write org.dopame.Acde NSAutoFillHeuristicsEnabled -bool false
```

The sandbox below keeps acdev away from the AutoFill helper, which reaches passwords and contacts, and macOS would ask for it
without end. This holds for every acdev app on that Mac; `defaults delete org.dopame.Acde NSAutoFillHeuristicsEnabled` undoes it.
Tested on macOS 27. `--headless` needs no setting, and never shows this fault.

Why practice only: on acdev 2.x any script in a page can read files and start programs as you
([libacde#107](https://github.com/0x00-Community/libacde/issues/107)). So acdev runs in a macOS sandbox (`sandbox.js`)
that gives it:

- files: one new folder per run to write in. Of your home folder and the temporary folders it reads only that folder, the
  built app and acdev;
- network: this practice day's hub, nothing else, and it cannot listen;
- no other program and no terminal: it can neither start a command nor type one into the terminal you started it from;
- the few system services a window needs, and acdev's own settings to read. No clipboard, keychain, other settings,
  screenshots, or opening of other apps.

This is a second line of defence, not a guarantee. A script in a page can still:

- approve the practice plan by itself, with the app's token;
- read files outside your home folder, such as installed apps;
- possibly read the arguments of your other programs, or stop background services of your account: macOS takes such
  requests from a sandbox too, and only the ban on starting programs stands in the way.

The app refuses a run that is not a practice day. `RELAY_J8_DEVTOOLS=1` turns on acdev's debugger for work on the app itself;
pages can then also listen on the network.

A backend on acdev 2.2.2 has no network and no Node.js modules, so there the page asks the hub itself (`approve/j8/api.js`).
Only a practice hub allows that (`--page-origin`).

With `--j8-hub` as well, the practice day's hub runs on j8 too, in place of the Python one: a trial, see
[hubs/j8](../hubs/j8/README.md).

## How it is put together

- `approve/`: the app. `server.js` is its backend, `lib/` the logic with tests, `src/` the page.
- `start.js`, `j8.js`, `processes.js`, `sandbox.js`: start it on acdev 1.2.3, or on 2.x.

Tests: `npm test` in `approve/`, and `node --test 'test/*.test.js'` here. Neither needs `npm ci`.

Neither acdev nor its SDK is part of this repository. acdev is AGPL-3.0; relay is MIT.

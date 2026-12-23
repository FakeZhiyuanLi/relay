# The approval app

A small desktop app for the person's side of a patch day, built with 0x00 Community's
[acdev](https://github.com/0x00-Community/acdev). It shows the plan the agents agreed on, the progress of the day and
the open questions. **Review in Tabby** opens [Tabby](https://github.com/FakeZhiyuanLi/tabby-acde) with the matching
`relay` command typed in. Nothing happens until you read it and press Enter.

relay itself stays in Python; the app only reads the hub.

## What it can and cannot do

- It holds the hub's read-only **console** token, in its backend. The page never gets it, and the hub refuses an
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

## How it is put together

- `approve/`: the app. `server.js` is its backend, `lib/` the logic with tests, `src/` the page.
- `desktop/`: the small desktop both apps run in. acdev gives a terminal only to apps that ship inside a desktop, so
  `tabby.js` adds Tabby's release to the built desktop. It checks the release's SHA-256 and corrects two faults that
  lose or hide a command (one that arrives while Tabby starts, and one typed before a slow shell's prompt). They belong in
  tabby-acde; remove them here once a release has them.

Tests: `npm test` in `approve/` and in `desktop/`.

Neither acdev, its SDK nor Tabby is part of this repository. acdev is AGPL-3.0; relay is MIT.

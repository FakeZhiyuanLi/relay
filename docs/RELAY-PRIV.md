# relay-priv: the root helper

relay-priv is the only way a relay agent changes its own machine as root. It applies updates, reboots and
rolls back on the Linux machines (Ubuntu with apt, Fedora with dnf5). It is one Python file with no
dependencies, `tools/relay-priv`, installed root-owned at `/usr/local/sbin/relay-priv`. The agent's account
may run it through sudo, without a password, with exactly one argument: the subcommand. Every package, path
and URL it acts on, it works out itself.

macOS (ms1) has no relay-priv. A macOS update needs a volume owner's password, and with FileVault on, a
restart stops at the unlock screen until the person types their password. So on ms1 the person installs
the updates and restarts; ms1's agent posts `going_down`, tells the person, and posts `back` when ms1 is
up. ms1 also runs the hub and the model, so after its restart the person starts them again in order (DESIGN.md,
ms1 restart during its person step): unlock, Tailscale, oMLX, the hub without `--new-run`, then ms1's agent in
the same mode as before. Listing ms1's updates (`softwareupdate --list`) needs no root.

## Install (the person, once per Linux machine)

From a checkout of this repository on the machine, at a terminal:

```sh
sudo sh tools/install-relay-priv USER
```

`USER` is the account the relay agent runs as (not root). The installer:

1. copies `tools/relay-priv` into a new directory that only root can write, and shows that copy: its commit
   (read as you, not as root), its sha256, and a diff against an installed copy if there is one;
2. shows the sudoers rule and checks it with `visudo`;
3. asks `Install these? [y/N]`, at the terminal only;
4. installs the copy it showed beside the target (`/usr/local/sbin/relay-priv.new`) and runs its `status`
   as root. relay-priv refuses to run if its interpreter, its library paths, itself or anything it loaded
   can be written by anyone but root; then, or if it reports another sha256 than the one shown, the
   installer deletes the new copy and changes nothing else. Otherwise it moves the copy over the target
   (root, 0755);
5. installs the rule as `/etc/sudoers.d/relay-priv` (root, 0440) and checks all of sudoers again;
6. runs `sudo -n /usr/local/sbin/relay-priv status` as the agent's account and checks the sha256 (exit 3 if
   the account cannot run it without a password).

The rule, for an agent account `relay`:

```
Cmnd_Alias RELAY_PRIV = /usr/local/sbin/relay-priv list, /usr/local/sbin/relay-priv stage, /usr/local/sbin/relay-priv apply, /usr/local/sbin/relay-priv rollback, /usr/local/sbin/relay-priv reboot, /usr/local/sbin/relay-priv status, /usr/local/sbin/relay-priv done
relay ALL=(root) NOPASSWD: RELAY_PRIV
```

Each subcommand is listed exactly, so sudo passes no other argument. Check it as the agent's account:

```sh
sudo -n /usr/local/sbin/relay-priv status
```

To update relay-priv, run the installer again from the new checkout: it shows the diff first. To remove it:

```sh
sudo sh tools/install-relay-priv --remove
```

This removes the program and the rule. If the last rollback left packages held, it names them and asks
before it lifts the holds. Its state in `/var/lib/relay-priv` (staged packages, the log) is kept.

The relay agent finds relay-priv by its path. A `--for-real` agent checks it before it starts (the preflight):
it runs `sudo -n /usr/local/sbin/relay-priv status`, a read-only call, up to three times 10 s apart, and
compares the sha256 it reports with `RELAY_PRIV_SHA256` in `relay/drivers.py`. That constant is the sha256 of
the same revision's `tools/relay-priv` (a test fails when they differ), so a deployed copy of the `relay/`
package alone, without `tools/`, still checks the installed file. If `status` gives no sha256, the agent hashes
`/usr/local/sbin/relay-priv` itself (it is installed 0755). If relay-priv is missing, sudo refuses, the
installed file cannot be hashed, or the sha256 differs, the agent exits with status 4 and changes nothing; an
agent unit must not restart on it (`RestartPreventExitStatus=2 3 4`: `relay agent` also exits 2 for a bad
config or arguments and for the mode lock, and 3 for a refused token; see the README). An interrupted change or a broken dpkg state only warns, so the agent still
starts and can roll back. To check a machine without starting an agent:

```sh
python3 -m relay --config relay.toml agent --machine NAME --for-real --preflight-only   # the sudo call above
python3 -m relay --config relay.toml agent --machine NAME --preflight-only              # dry run: reads files only
```

The dry form never calls sudo: it says whether relay-priv is installed and whether its file has the expected
sha256 (`RELAY_PRIV_SHA256`, a constant in the code, not a file of the checkout). Neither needs a token file or the hub.
If relay-priv stops answering later, a `--for-real` agent's survey says so (`priv_error`, a warning in the
approval request), and its `going_down` and `apply_updates` wait until it answers.

## Subcommands

Each prints one JSON object and exits 0 when `"ok"` is true, 1 otherwise, 2 for a bad call. Only one runs at
a time; a second call gets `busy`.

| Subcommand | What it does |
| --- | --- |
| `list` | Refreshes the package index and lists the pending updates, the packages relay-priv holds, whether a reboot is needed, and running guests (Incus instances, Podman and Docker containers; not libvirt) |
| `stage` | Plans the upgrade and stages a verified copy of every installed version the plan would replace |
| `apply` | Stages (or reuses a fresh staged plan), checks the machine is idle, then applies exactly that plan |
| `rollback` | Puts back the staged versions of the open change and removes what it newly installed |
| `reboot` | Schedules a reboot 5 seconds ahead and answers first. Only after a change in this boot, or when the system asks for one |
| `status` | Cheap: pending count, reboot need, the change's state, boot id, held packages, its own sha256 |
| `done` | The change was checked and the machine rebooted as needed: close it and start the update timers again |

## How a change works

**Staging.** Before anything changes, relay-priv works out the plan from the package manager's own
simulation (apt) or stored transaction (dnf5) and stages a copy of each installed version the plan replaces,
in `/var/lib/relay-priv` (root only, 0700). A copy comes from the local package cache or repository when its
hash matches the signed index, else from the distribution's archive: Launchpad for Ubuntu, Koji for Fedora
(the signed build first). Each copy is checked against what is installed before it is kept:

- a deb's control fields, maintainer scripts and conffile list must equal what dpkg recorded, every file must
  match the installed md5sums and conffile hashes, and modes, owners, symlinks, hard links and directories
  must match the installed ones;
- an rpm must carry the installed package's header digest (`SHA256HEADER`), checked with `rpmkeys`.

New packages from a repository that asks for signatures must be signed. On Fedora, a package whose new version
fails its signature or digest check is never installed: it is `held` for this change and the rest is planned
again (first real run, 2026-12-25: one app signed with a key the machine did not have had refused all 544
updates). More than three such packages, or every package of the plan, still refuse the whole change
(`unsigned_or_corrupt`): that is a bad mirror or a missing key, not one odd package. A package with no verified copy is
held for this change and the rest is planned again (up to three times); it is reported as `held`. If
nothing can be staged, nothing is applied (`rollback_not_ready`).

**Apply.** relay-priv refuses while dpkg is interrupted, while the daily upgrade or another package manager
runs, or while an offline update waits. It stops the automatic update timers until the change is closed,
applies exactly the staged plan, and compares the package set before and after. A change outside the plan
is reported (`not_as_planned`) and can be rolled back. If the package manager changed nothing, no change is
left open. A kernel is never removed, and dnf5 keeps every installed kernel during the change.

**Rollback.** Only an open change (applying, applied, or a rollback that failed) can be rolled back. A
change that was closed with `done` cannot. relay-priv finishes an interrupted dpkg run first, installs only
the staged files (offline: no repository is read), removes what the change newly installed except kernels,
and holds the restored packages so the next automatic update does not take them again. On dnf5 it replays a
reverse transaction built from what is installed now, after clearing duplicates an interrupted change left.
The result is judged from the final package set. A new kernel stays installed; the old one is made the
default boot entry and a reboot is required.

**Holds.** The holds from a rollback keep those updates out for the rest of that patch day (there is no
second attempt on the same day). After 16 hours, the next `list` or `apply` lifts them before it plans, so the
next patch day offers the updates again (`list` names them in `holds_lifted`). The person can lift them
sooner with `sudo apt-mark unhold NAME`. A temporary hold used while planning is recorded and lifted by the next call if relay-priv was
stopped in between.

**Reboot.** `reboot` refuses when nothing needs it, and a second call within 10 minutes in the same boot.
If guests are running, it refuses with their names (`guests_running`), because the reboot would stop them.
"Guests" are what `running_guests` finds: running Incus instances (`incus list --all-projects`), Podman
containers (a count of `conmon` processes) and Docker containers (`docker ps`). **libvirt guests are not
checked**: a VM started through libvirt (`virsh`) does not block the reboot and stops with it. The person
allows one such reboot, on the real day only (never in a dry run, see below), by creating
`/var/lib/relay-priv/allow-reboot` as root:

```sh
sudo touch /var/lib/relay-priv/allow-reboot
```

Only a reboot that finds guests running uses the file up (relay-priv deletes it then), so a rollback's second
reboot needs it again. A file that no such reboot used (no reboot was needed, the slot was skipped or never ran,
or the guests were stopped after all) stays, and it would let the next reboot run with guests, for example on the
next patch day. So after the day, as root on each machine where it was created and not used:

```sh
sudo rm -f /var/lib/relay-priv/allow-reboot
```

The real texts say so too, and the report names each allowed machine that finished without a reboot that found
guests running. `apply` does not look at
guests: it applies the updates and leaves the reboot to be refused. The relay agent therefore checks before it
starts its slot. Guests block a Linux machine (apt, dnf) when it has updates to apply, its update count is
unknown, or it already needs a reboot, and the person has not allowed its reboot; a machine with guests, a known
0 updates and no reboot required is not blocked anywhere (the agent's gate and the approval brief's
`reboot_blocked` call the same function, `rules.guests_block_reboot`). The agent's gate asks it about the
status facts and about the survey facts the brief used, and blocks when either blocks, so guests the survey saw
still block after they are stopped. A blocked machine's `going_down` and `apply_updates` wait until the person
allows its reboot; only that allowance lifts the block: `relay approve N --allow-reboot m1,m2` before the
approval, or `relay answer HELP_ID --allow-reboot` to that agent's help after it (no answer text is needed;
the answer then says "reboot allowed"). For real, that is
the person's statement; the agent cannot read `/var/lib/relay-priv` (root, 0700). The person then either stops
the guests before the slot (relay-priv then needs no file) or keeps them running and creates the file as root
before the slot. relay-priv's own `guests_running` detail still says "stop them"; the agent's driver keeps it as
`priv_detail` and gives the agent the after-approval text instead (Guests in [DESIGN.md](DESIGN.md)).

The guests the agent's gate sees on a real run are its own unprivileged probe joined with the `running_guests`
of this boot's latest `relay-priv list` (root's view), because the probe can see less without saying so. That
root list stays when the person answers one of the machine's helps (the answer only makes the next status list
the pending updates again); only a newer `relay-priv list` (the agent's `list_updates`) or a new boot replaces
it. In the probe, `incus list` and `docker ps` share a 30 s budget; the process counts that stand in when they
fail or time out (`pgrep` for the lxc monitor, qemu-system, conmon and containerd-shim) always run outside that
budget, each with its own 5 s timeout, so a wedged daemon cannot hide its containers. What the probe could not
count is listed in `guests_unknown` and says "not counted".

**In a dry run nobody creates the file or stops a guest.** relay-priv never reboots in a dry run, so nothing
would use the file up: it would stay and disarm relay-priv's guest guard for the real day's first reboot. The
dry-run guests texts (the agent's gate, the console, the approval brief and `relay status`) say instead:
"Reboot blocked by running guests on M (G); dry run: allow it with relay approve N --allow-reboot M (before
approval) or relay answer HELP_ID --allow-reboot (after approval). Do not stop any guest and do not create the
allow-reboot file in a dry run." `relay approve --allow-reboot` prints, for a dry machine, only "dry run: do not
stop any guest and do not create the allow-reboot file in a dry run." A dry `reboot` that finds guests running
says, when the person allowed it, "dry run: the reboot with guests running (G) was allowed; for real, relay-priv
also needs the guests stopped or its allow-reboot file."; when the person did not (guests that started after
the gate), it gives the dry guests text and "For real, relay-priv would refuse the reboot."
Only real-mode texts give the `touch` command. An allowance given while the machine's survey was dry does not
count for a real agent of that machine. See Guests in [DESIGN.md](DESIGN.md).

**Closing.** `done` closes an applied change (when its outcome was ok) or a rolled-back one, and only after
the reboot it needed. The relay agent calls it when its machine is done for the day. Staged copies of a
closed change are deleted after 7 days. A change whose rollback failed (`rollback_incomplete`, state
`rollback_failed`) is still open, and `done` answers `nothing_to_close` for it: the agent does not take that as
closed but asks the person (help), and the report says "rollback failed" with a CHANGE STILL OPEN banner. As
root, `relay-priv rollback` can be run again, or the person repairs the packages by hand; the next patch day's
`apply` answers `transaction_open` until the change is closed.

## Safety rules it keeps

- Runs only as `/usr/bin/python3 -I` (isolated mode). It refuses to run if its interpreter, library paths,
  any loaded module or `.pth` file, or itself can be written by anyone but root.
- Starts in `/`, with a clean environment, a fixed umask and reset resource limits. Children get default
  signal handling; a timed-out child is killed with its whole process group. Long package transactions are
  never killed.
- Downloads only by HTTPS from the archive hosts above, or by HTTP when the hash from the signed index is
  checked while reading. Staged files are opened without following links and checked again before use.
- Writes its state atomically, logs to `/var/lib/relay-priv/log` (URLs without credentials or queries), and
  never prints a traceback.

## Error codes the agent may see

| Error | Meaning |
| --- | --- |
| `busy` | Another relay-priv call, the daily upgrade or another package manager is running |
| `transaction_open` | A change is open: in your slot, reboot if required and post back |
| `rollback_not_ready` | No installed version the plan replaces could be staged and verified |
| `unsigned_or_corrupt` | More than three packages (or all of them) fail their signature or digest check: nothing was applied |
| `index_refresh_failed` | The package index could not be refreshed (a mirror is unreachable) |
| `apply_failed` | The package manager failed; `changed` says whether anything changed, `not_as_planned` lists changes outside the plan |
| `nothing_to_roll_back` | No open change (it was closed, or already rolled back) |
| `staged_file_changed` | A staged copy changed since it was verified; rollback refused |
| `no_reboot_needed`, `already_rebooting`, `guests_running` | The reboot gate, above |
| `reboot_pending` | `done` before the reboot the change needs |
| `untrusted_path` | relay-priv's own files or interpreter can be written by others than root |
| `person_step` | macOS: the person updates and restarts ms1 |

## Optional change: guests and allow-reboot in `status` (not done)

relay-priv is not changed by the dry-run fixes; its sha256 stays the one the installer showed. One change
would make the guest rule checkable by the agent instead of resting on the person's statement:

1. `status` also reports `running_guests` (root's view) and `allow_reboot`: whether the allow-reboot file
   exists, by the same test `reboot` uses, without using it up.
2. Optionally, `apply` refuses with `guests_running` before it stages anything when guests run and the file is
   absent, so nothing is applied that cannot be rebooted.

The agent's gate would then pass on `status.allow_reboot` instead of `--allow-reboot`, and the guests it sees
would be root's. The cost: the person reinstalls relay-priv with `sudo sh tools/install-relay-priv USER` on every
Linux machine (rack1, vps1, rack2, rack-laptop) and reviews the new copy, the expected sha256 changes (update
`RELAY_PRIV_SHA256` in `relay/drivers.py` in the same commit: a test fails until it matches), and
`status` stops being cheap (`incus list` adds about a second). It is optional future work.

## Rehearsal (2026-12-16)

Two throwaway containers on rack2 (Ubuntu 24.04 and Fedora 45, 2 CPUs and 2 GiB each) ran relay-priv for
real, installed with the installer above. Each had its distribution's pending updates (Ubuntu: dpkg,
perl-base, sudo, libbpf1; Fedora: 11, including dnf5 itself, and 2 new packages) and a stand-in service,
`relay-fault`, whose version 1.1 breaks its health page. The hub ran on rack2, the agents in the containers
with `--for-real` and the scripted model, and ms1's agent in dry run, checked over the tailnet.

- **Direct:** `list`, `apply`, `reboot`, `rollback`, `reboot`, `done` on both, as the agent's account. Every
  package came back to its old version, and the health page passed again.
- **Three relay runs:** in each slot the machine applied, rebooted, failed its outside check (the fault),
  rolled back for real, rebooted, passed the re-check and closed its change; ms1's dry run passed its check.
  About two minutes per run.

What the rehearsal found, and what was fixed:

| Found | Fix |
| --- | --- |
| A Multi-Arch package (`libbpf1:amd64`) was reported as a change outside the plan | Packages are compared under the plain name apt plans with |
| On merged /usr, a deb's `./lib/` directory failed verification (`/lib` is a symlink) | A directory member may be installed through a root symlink to a root directory |
| After a rollback from local files, `Priority` differed from the archive's, so those versions could not be staged again | Archive overrides (`Priority`, `Section`, `Task`) are not compared |
| After `reboot`, the agent called `reboot` again about 30 times in 5 seconds until the machine went down | The agent records the reboot, then waits for the machine to go down |
| A rollback's holds would have hidden its updates on every later patch day | Holds end after 16 hours (above) |

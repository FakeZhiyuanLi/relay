# relay-priv: the root helper

relay-priv is the only way a relay agent changes its own machine as root. It applies updates, reboots and
rolls back on the Linux machines (Ubuntu with apt, Fedora with dnf5). It is one Python file with no
dependencies, `tools/relay-priv`, installed root-owned at `/usr/local/sbin/relay-priv`. The agent's account
may run it through sudo, without a password, with exactly one argument: the subcommand. Every package, path
and URL it acts on, it works out itself.

macOS (ms1) has no relay-priv. A macOS update needs a volume owner's password, and with FileVault on, a
restart stops at the unlock screen until the person types their password. So on ms1 the person installs
the updates and restarts; ms1's agent posts `going_down`, tells the person, and posts `back` when ms1 is
up. Listing ms1's updates (`softwareupdate --list`) needs no root.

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

The relay agent finds relay-priv by its path. Without it, a `--for-real` agent can list updates but every
change fails with a message that says relay-priv is missing.

## Subcommands

Each prints one JSON object and exits 0 when `"ok"` is true, 1 otherwise, 2 for a bad call. Only one runs at
a time; a second call gets `busy`.

| Subcommand | What it does |
| --- | --- |
| `list` | Refreshes the package index and lists the pending updates, the packages relay-priv holds, whether a reboot is needed, and running guests (Incus, libvirt, Docker) |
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

New packages from a repository that asks for signatures must be signed. A package with no verified copy is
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
If guests are running (Incus, libvirt or Docker), it refuses with their names, because the reboot would stop
them. The person allows one such reboot by creating `/var/lib/relay-priv/allow-reboot` as root:

```sh
sudo touch /var/lib/relay-priv/allow-reboot
```

The file is used up by that reboot.

**Closing.** `done` closes an applied change (when its outcome was ok) or a rolled-back one, and only after
the reboot it needed. The relay agent calls it when its machine is done for the day. Staged copies of a
closed change are deleted after 7 days.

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
| `index_refresh_failed` | The package index could not be refreshed (a mirror is unreachable) |
| `apply_failed` | The package manager failed; `changed` says whether anything changed, `not_as_planned` lists changes outside the plan |
| `nothing_to_roll_back` | No open change (it was closed, or already rolled back) |
| `staged_file_changed` | A staged copy changed since it was verified; rollback refused |
| `no_reboot_needed`, `already_rebooting`, `guests_running` | The reboot gate, above |
| `reboot_pending` | `done` before the reboot the change needs |
| `untrusted_path` | relay-priv's own files or interpreter can be written by others than root |
| `person_step` | macOS: the person updates and restarts ms1 |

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

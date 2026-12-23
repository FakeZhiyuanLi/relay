// Adds Tabby to the built desktop. The release is pinned: another build needs its checksum (and the fixes) looked at.
import { execFileSync } from 'node:child_process'
import { createHash } from 'node:crypto'
import { cpSync, existsSync, mkdtempSync, readdirSync, readFileSync, rmSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'

export const RELEASE = 'tabby-acde-v1.0.238-acde.2.tar.gz' // github.com/FakeZhiyuanLi/tabby-acde/releases
export const SHA256 = '63fb1080cf2cc7244a10fe4607e952295eba4ab3c8b0120a925b175ffc339c5b'

// Faults of this release that lose or hide a command another app hands it. To be fixed in tabby-acde; then remove these.
const FIXES = [
  { // A command that arrives while Tabby starts is dropped (its settings are not loaded yet) or ends up behind the
    // tabs of the last session, which open after it. Those are back once tabRecovery is enabled; wait 10 s at most.
    from: 'const tab = yield this.terminal.openTab(null,',
    to: `yield this.terminal.config.ready$.toPromise();
            for (let i = 0; i < 100 && !this.terminal.profilesService.app.tabRecovery.enabled; i++) {
                yield new Promise(resolve => setTimeout(resolve, 100));
            }
            const tab = yield this.terminal.openTab(null,`
  },
  { // The command is typed before a slow shell's prompt, because an empty first output counts as the prompt.
    from: 'tab.output$.pipe((0,external_rxjs_.debounceTime)(PROMPT_SETTLE_MS)',
    to: String.raw`tab.output$.pipe((0,external_rxjs_.filter)(data => String(data).replace(/\x1b\][^\x07\x1b]*(\x07|\x1b\\)|\x1b\[[0-9;?]*[ -\/]*[@-~]/g, '').trim() !== ''), (0,external_rxjs_.debounceTime)(PROMPT_SETTLE_MS)`
  }
]

export function applyFixes (source) {
  for (const { from, to } of FIXES) {
    if (source.split(from).length !== 2) throw new Error(`This Tabby build is not the one the fixes were written for: ${from}`)
    source = source.replace(from, () => to)
  }
  return source
}

/** The desktop's manifest with Tabby as one of its apps. `changes` adapts Tabby to another runtime (tabby-j8.js). */
export function withTabby (desktop, tabby, changes = null) {
  const given = { ...tabby.acde.apps[0], icon: 'utilities-terminal' }
  const app = changes ? changes.app(given) : given
  return { ...desktop, acde: { ...desktop.acde, apps: [...(desktop.acde.apps ?? []), app],
    assets: { ...desktop.acde.assets, '/app/tabby/backend/': ['tabby/backend'], '/app/tabby/': ['tabby/web'] } } }
}

export function addTabby (archive, out, changes = null) {
  const digest = createHash('sha256').update(readFileSync(archive)).digest('hex')
  if (digest !== SHA256) throw new Error(`${archive} is not ${RELEASE} (its SHA-256 is ${digest})`)
  const work = mkdtempSync(join(tmpdir(), 'relay-tabby-'))
  try {
    execFileSync('tar', ['-xzf', archive, '-C', work])
    const root = existsSync(join(work, 'package.json')) ? work : join(work, readdirSync(work)[0])
    for (const part of ['web', 'backend']) cpSync(join(root, part), join(out, 'tabby', part), { recursive: true })
    const plugin = join(out, 'tabby/web/tabby/plugins/tabby-acde/dist/index.js')
    writeFileSync(plugin, applyFixes(readFileSync(plugin, 'utf8')))
    if (changes) {
      for (const name of readdirSync(join(out, 'tabby/web'), { recursive: true }).filter(name => name.endsWith('.js'))) {
        const file = join(out, 'tabby/web', name)
        writeFileSync(file, changes.script(readFileSync(file, 'utf8'), name))
      }
    }
    const read = file => JSON.parse(readFileSync(file, 'utf8'))
    const manifest = join(out, 'package.json')
    writeFileSync(manifest, JSON.stringify(withTabby(read(manifest), read(join(root, 'package.json')), changes), null, 2))
  } finally {
    rmSync(work, { recursive: true, force: true })
  }
}

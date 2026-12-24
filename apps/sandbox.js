// The macOS sandbox the j8 build runs in (see j8.js). macOS only.

// The system services a window with text needs. A page reaches none of the others: clipboard, keychain, preferences,
// Spotlight, screenshots. Without the com.apple.system ones the window takes seconds longer to open; without the last two
// it cannot come to the front, so nobody can type in it.
const SERVICES = [
  'com.apple.CARenderServer', 'com.apple.FontObjectsServer', 'com.apple.fonts', 'com.apple.logd',
  'com.apple.system.notification_center', 'com.apple.system.opendirectoryd.libinfo',
  'com.apple.system.opendirectoryd.membership', 'com.apple.windowmanager.server', 'com.apple.windowserver.active',
  'com.apple.CoreServices.coreservicesd', 'com.apple.coreservices.launchservicesd'
]

/** acdev's name in the macOS settings, and the setting that keeps AutoFill away from its windows. Without that, macOS asks
 * for its AutoFill helper while the window is in front, and when the sandbox refuses, asks again without end: thousands of
 * error lines a second, and a full core. The helper reaches passwords and contacts, so it stays refused. The name of the
 * setting is macOS 27's. */
export const ACDEV_SETTINGS = 'org.dopame.Acde'
export const AUTOFILL_SETTING = 'NSAutoFillHeuristicsEnabled'

/** The profile. `write` are the only folders it may write, `read` what it may read of the personal files (a folder with
 * all in it). `port` is the one it may connect to, and `only` the one program it may start (any, without it). `devtools`
 * also lets it listen, for acdev's debugger.
 * Later rules win, but only for the same operation: file-read-data beats file-read*, so use the same names throughout.
 * It is a second line of defence, not a guarantee. */
export function sandboxProfile ({ home, write, read, port, only, devtools = false }) {
  const paths = (kind, all) => all.map(path => `(${kind} ${JSON.stringify(path)})`).join(' ')
  return `(version 1)
(allow default)
(deny file-write* (subpath "/"))
(allow file-write* (literal "/dev/null") ${paths('subpath', write)})
(deny file-read-data ${paths('subpath', [home, '/Users', '/Volumes', '/private/tmp', '/private/var/tmp', '/private/var/folders'])})
(allow file-read-data ${paths('subpath', [...read, ...write])})
; No terminal: in yours it could type a command, to run outside the sandbox.
(deny file-read-data file-write* file-ioctl (regex #"^/dev/tty"))
${only ? `(deny process-exec*)\n(allow process-exec* (literal ${JSON.stringify(only)}))\n; Nor load native code it wrote itself, into another copy of that program.\n(deny file-map-executable ${paths('subpath', write)})` : ''}
(deny network*)
(allow network-outbound (remote tcp "localhost:${port}"))
${devtools ? `(allow network-bind network-inbound (local tcp "localhost:*") ${paths('subpath', write)})\n(allow network-outbound ${paths('subpath', write)})` : ''}
(deny appleevent-send hid-control job-creation lsopen user-preference-read user-preference-write)
(deny signal)
(allow signal (target same-sandbox))
(deny mach-lookup)
(allow mach-lookup (xpc-service-name "com.apple.MTLCompilerService") ${paths('global-name', SERVICES)})
; Its own settings, read only. The two services serve everybody's, but keep to these rules.
(allow user-preference-read (preference-domain "${ACDEV_SETTINGS}"))
(allow mach-lookup (global-name "com.apple.cfprefsd.agent") (global-name "com.apple.cfprefsd.daemon"))
`
}

/** The command line that runs `command` in the sandbox. */
export function boxed (profile, command) {
  return ['/usr/bin/sandbox-exec', ['-p', profile, ...command]]
}

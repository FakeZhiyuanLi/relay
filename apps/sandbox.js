// The macOS sandbox the j8 build runs in (see j8.js). macOS only.

// The system services a window with text needs. A page reaches none of the others: clipboard, keychain, preferences,
// Spotlight, screenshots. Without the last two the window opens but cannot come to the front, so nobody can type in it.
const SERVICES = [
  'com.apple.CARenderServer', 'com.apple.FontObjectsServer', 'com.apple.fonts', 'com.apple.logd',
  'com.apple.system.notification_center', 'com.apple.system.opendirectoryd.libinfo',
  'com.apple.system.opendirectoryd.membership', 'com.apple.windowmanager.server', 'com.apple.windowserver.active',
  'com.apple.CoreServices.coreservicesd', 'com.apple.coreservices.launchservicesd'
]

/** The profile. `write` are the only folders it may write, `read` what it may read of the personal files (a folder with
 * all in it), and `list` the folders it may only list. `port` is the one it may connect to. `devtools` also lets it
 * listen, for acdev's debugger.
 * Later rules win, but only for the same operation: file-read-data beats file-read*, so use the same names throughout.
 * It is a second line of defence, not a guarantee. */
export function sandboxProfile ({ home, write, read, list = [], port, devtools = false }) {
  const paths = (kind, list) => list.map(path => `(${kind} ${JSON.stringify(path)})`).join(' ')
  return `(version 1)
(allow default)
(deny file-write* (subpath "/"))
(allow file-write* (literal "/dev/null") (literal "/dev/ptmx") ${paths('subpath', write)})
(deny file-read-data ${paths('subpath', [home, '/Users', '/Volumes', '/private/tmp', '/private/var/tmp', '/private/var/folders'])})
(allow file-read-data ${paths('subpath', [...read, ...write])} ${paths('literal', list)})
; Only the terminals it opened itself. In yours it could type a command, to run outside the sandbox.
(deny file-read-data file-write* file-ioctl (regex #"^/dev/tty"))
(allow file-read-data file-write* file-ioctl (literal "/dev/tty") (require-all (regex #"^/dev/ttys[0-9]+$") (extension "com.apple.sandbox.pty")))
(deny network*)
(allow network-outbound (remote tcp "localhost:${port}"))
${devtools ? `(allow network-bind network-inbound (local tcp "localhost:*") ${paths('subpath', write)})\n(allow network-outbound ${paths('subpath', write)})` : ''}
(deny appleevent-send hid-control job-creation lsopen user-preference-read user-preference-write)
(deny signal)
(allow signal (target same-sandbox))
(deny mach-lookup)
(allow mach-lookup (xpc-service-name "com.apple.MTLCompilerService") ${paths('global-name', SERVICES)})
`
}

/** The command line that runs `command` in the sandbox. */
export function boxed (profile, command) {
  return ['/usr/bin/sandbox-exec', ['-p', profile, ...command]]
}

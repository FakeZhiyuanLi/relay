//! `relay-hub-j8 --js DIR [--helper COMMAND...]`: runs DIR/main.js as an ES module on j8, with the machine access of `relay:host` (host.rs).
//!
//! The JavaScript runs on one thread (j8's loop thread). The HTTP connections, the clock for `next(wait_ms)` and the
//! reader of stdin have threads of their own and never touch JavaScript.

mod helper;
mod host;
mod http;
mod json;
mod server;
mod sql;

use std::io::Write as _;
use std::num::NonZeroUsize;
use std::path::PathBuf;
use std::time::Duration;

use j8::executor::Executor;
use j8::frame::{Error, JsObject, Platform, Pool, Scope, Settled, Task, Value};
use j8::platform::DefaultPlatform;

j8::runtime! {
    Hub {
        modules: [host::RelayHost],
    }
}

/// Ends the process with exit code 1 and `text` on stderr.
pub fn fail(text: &str) -> ! {
    let _ = writeln!(std::io::stderr(), "{text}"); // not eprintln!, which panics when stderr is closed
    std::process::exit(1)
}

/// j8's standard platform (clock, modules from files), except for two things: printing does not panic when the reader of
/// stdout is gone, and a promise rejected with no handler ends the process, as an uncaught exception does. That is also
/// how an error after a top-level `await` in main.js arrives.
struct HubPlatform(DefaultPlatform);

impl Pool for HubPlatform {
    fn threads(&self) -> usize {
        self.0.threads()
    }

    fn run(&self, jobs: Vec<Task<'_>>) {
        self.0.run(jobs);
    }
}

impl Platform for HubPlatform {
    fn now(&self) -> Duration {
        self.0.now()
    }

    fn wall_clock(&self) -> Duration {
        self.0.wall_clock()
    }

    fn load_module(&self, scope: &mut Scope<'_, '_>, referrer: &str, specifier: &str) -> Result<(String, String), Error> {
        self.0.load_module(scope, referrer, specifier)
    }

    fn locale(&self) -> Option<String> {
        self.0.locale()
    }

    fn time_zone(&self) -> Option<String> {
        self.0.time_zone()
    }

    fn print(&self, line: &str) {
        host::print_line(line);
    }

    fn unhandled_rejection<'scope>(&self, a: &mut Scope<'scope, '_>, _: JsObject<'scope>, reason: Value<'scope>) {
        let text = a.stack_text(reason).map_or_else(|_| "an error that cannot be shown".to_owned(), |s| String::from(&**s));
        fail(&format!("Uncaught (in promise) {text}"));
    }
}

/// The path of main.js, from the arguments. Starts the helper when they name one.
fn main_file() -> PathBuf {
    let args: Vec<_> = std::env::args_os().skip(1).collect();
    match args.as_slice() {
        [flag, dir] if flag == "--js" => PathBuf::from(dir).join("main.js"),
        [flag, dir, helper, command @ ..] if flag == "--js" && helper == "--helper" && !command.is_empty() => {
            helper::start(command).unwrap_or_else(|e| fail(&format!("the helper does not start: {e}")));
            PathBuf::from(dir).join("main.js")
        }
        _ => fail("usage: relay-hub-j8 --js DIR [--helper COMMAND...]"),
    }
}

fn main() {
    let file = main_file();
    // The absolute path: imports are resolved from it, and a stack shows it.
    let read = std::fs::canonicalize(&file).and_then(|path| Ok((std::fs::read_to_string(&path)?, path.display().to_string())));
    let (text, name) = read.unwrap_or_else(|e| fail(&format!("cannot read {}: {e}", file.display())));
    host::watch_stdin();
    server::start_clock();

    let platform = Hub::platform(HubPlatform(DefaultPlatform::default()));
    j8::EventLoopSet::scope(&platform, NonZeroUsize::MIN, |set| {
        let rt = Hub::runtime(set, Executor::default()).unwrap_or_else(|e| fail(&format!("j8 does not start: {e}")));
        // eval_module runs main.js up to its first await, run_until_idle the rest.
        let done = rt.eval_module(&text, &name).and_then(|main| rt.run_until_idle().map(|()| main));
        match done {
            Ok(main) => {
                // Nothing is left that could wake main.js (Node ends such a program with an error too).
                if rt.enter(|a| matches!(Scope::promise_state(a.local(&main)), Some(Settled::Pending))) {
                    fail("main.js waits for a promise that nothing will settle");
                }
            }
            Err(Error::Exception) => fail(&format!("Uncaught {}", rt.exception_text())),
            Err(e) => fail(&e.to_string()), // a syntax error: it names the file
        }
    });
    // Not a plain return: the threads of open connections must not outlive the hub's JavaScript.
    std::process::exit(0)
}

//! The SQLite database: one connection for the process.

use std::sync::{Mutex, MutexGuard, PoisonError};

use rusqlite::types::{Value, ValueRef};
use rusqlite::{Connection, OpenFlags};

use crate::json::{self, Scalar};

/// The integers a JavaScript number holds exactly end here (`Number.MAX_SAFE_INTEGER`).
const MAX_SAFE: f64 = 9_007_199_254_740_991.0;

static DB: Mutex<Option<Connection>> = Mutex::new(None);

fn db() -> MutexGuard<'static, Option<Connection>> {
    DB.lock().unwrap_or_else(PoisonError::into_inner)
}

/// SQLite's own message; rusqlite adds the whole statement to that of a syntax error.
fn message(e: rusqlite::Error) -> String {
    match e {
        rusqlite::Error::SqlInputError { msg, .. } => msg,
        e => e.to_string(),
    }
}

/// Opens (creates) the database at `path`, in place of the one open before.
pub fn open(path: &str) -> Result<(), String> {
    // The flags of Python's sqlite3.connect: "file:..." is a file name, not a URI. Both wait 5 s for a locked database.
    let flags = OpenFlags::SQLITE_OPEN_READ_WRITE | OpenFlags::SQLITE_OPEN_CREATE | OpenFlags::SQLITE_OPEN_NO_MUTEX;
    let new = Connection::open_with_flags(path, flags).map_err(message)?;
    new.set_prepared_statement_cache_capacity(128);
    *db() = Some(new);
    Ok(())
}

/// Runs several statements; their rows are not read.
pub fn script(text: &str) -> Result<(), String> {
    db().as_ref().ok_or("no database is open")?.execute_batch(text).map_err(message)
}

fn value(p: Scalar) -> Value {
    match p {
        Scalar::Null => Value::Null,
        Scalar::Bool(b) => Value::Integer(b.into()),
        #[expect(clippy::cast_possible_truncation, reason = "a whole number below 2^53")]
        Scalar::Number(x) if x.fract() == 0.0 && x.abs() <= MAX_SAFE => Value::Integer(x as i64),
        Scalar::Number(x) => Value::Real(x),
        Scalar::Text(s) => Value::Text(s),
    }
}

/// Runs one statement; the answer is `{"rows": [[...], ...], "last_id": n}`.
pub fn run(query: &str, params: Vec<Scalar>) -> Result<String, String> {
    let db = db();
    let db = db.as_ref().ok_or("no database is open")?;
    let mut out = "{\"rows\": [".to_owned();
    let mut statement = db.prepare_cached(query).map_err(message)?;
    let mut rows = statement.query(rusqlite::params_from_iter(params.into_iter().map(value))).map_err(message)?;
    let mut first = true;
    while let Some(row) = rows.next().map_err(message)? {
        out.push_str(if first { "[" } else { ", [" });
        first = false;
        for i in 0..row.as_ref().column_count() {
            if i > 0 {
                out.push_str(", ");
            }
            match row.get_ref(i).map_err(message)? {
                ValueRef::Null => out.push_str("null"),
                ValueRef::Integer(n) => out.push_str(&n.to_string()),
                ValueRef::Real(x) => json::push_f64(&mut out, x),
                ValueRef::Text(t) => json::push_string(&mut out, std::str::from_utf8(t).map_err(|_| "a text in the database is not valid UTF-8")?),
                ValueRef::Blob(_) => return Err("a BLOB cannot be given to JavaScript".to_owned()),
            }
        }
        out.push(']');
    }
    out.push_str("], \"last_id\": ");
    out.push_str(&db.last_insert_rowid().to_string());
    out.push('}');
    Ok(out)
}

//! The little JSON that crosses between Rust and JavaScript: an array of plain values and an object of strings are read,
//! strings and numbers are written. (No serde: the hub has no crates besides j8 and rusqlite.)

use std::fmt::Write as _;
use std::str::Chars;

#[derive(Clone, Debug, PartialEq)]
pub enum Scalar {
    Null,
    Bool(bool),
    Number(f64),
    Text(String),
}

/// Reads `[null, 1, "a", true]`.
pub fn scalars(text: &str) -> Result<Vec<Scalar>, String> {
    let mut r = Reader { rest: text.chars() };
    r.expect('[')?;
    let mut out = Vec::new();
    if !r.take(']') {
        loop {
            out.push(r.scalar()?);
            if !r.more(']')? {
                break;
            }
        }
    }
    r.end().map(|()| out)
}

/// Reads `{"a": "b"}`, in order.
pub fn strings(text: &str) -> Result<Vec<(String, String)>, String> {
    let mut r = Reader { rest: text.chars() };
    r.expect('{')?;
    let mut out = Vec::new();
    if !r.take('}') {
        loop {
            let name = r.string()?;
            r.expect(':')?;
            out.push((name, r.string()?));
            if !r.more('}')? {
                break;
            }
        }
    }
    r.end().map(|()| out)
}

/// Appends `text` as a JSON string.
pub fn push_string(out: &mut String, text: &str) {
    out.push('"');
    for c in text.chars() {
        match c {
            '"' => out.push_str("\\\""),
            '\\' => out.push_str("\\\\"),
            '\0'..='\x1f' => _ = write!(out, "\\u{:04x}", u32::from(c)),
            c => out.push(c),
        }
    }
    out.push('"');
}

/// Appends a number in the shortest form that reads back to the same f64. JSON has no infinity; 1e999 reads as one.
pub fn push_f64(out: &mut String, x: f64) {
    if x.is_infinite() {
        out.push_str(if x > 0.0 { "1e999" } else { "-1e999" });
    } else {
        _ = write!(out, "{x:?}");
    }
}

struct Reader<'a> {
    rest: Chars<'a>,
}

impl Reader<'_> {
    fn error<T>(&self, wanted: &str) -> Result<T, String> {
        let at: String = self.rest.clone().take(20).collect();
        Err(format!("expected {wanted} at {at:?}"))
    }

    fn space(&mut self) {
        while matches!(self.rest.clone().next(), Some(' ' | '\t' | '\n' | '\r')) {
            self.rest.next();
        }
    }

    /// Skips white space, then `c` if it is next.
    fn take(&mut self, c: char) -> bool {
        self.space();
        let found = self.rest.clone().next() == Some(c);
        if found {
            self.rest.next();
        }
        found
    }

    fn expect(&mut self, c: char) -> Result<(), String> {
        if self.take(c) { Ok(()) } else { self.error(&format!("{c:?}")) }
    }

    /// After an item: true for a comma, false for the closing bracket.
    fn more(&mut self, close: char) -> Result<bool, String> {
        if self.take(',') {
            return Ok(true);
        }
        self.expect(close).map(|()| false)
    }

    fn end(&mut self) -> Result<(), String> {
        self.space();
        if self.rest.as_str().is_empty() { Ok(()) } else { self.error("the end") }
    }

    fn scalar(&mut self) -> Result<Scalar, String> {
        self.space();
        let text = self.rest.as_str();
        if text.starts_with('"') {
            return self.string().map(Scalar::Text);
        }
        // A word or a number goes up to the next comma, bracket or space.
        let word = &text[..text.find([',', ']', ' ', '\t', '\n', '\r']).unwrap_or(text.len())];
        let value = match word {
            "null" => Scalar::Null,
            "true" => Scalar::Bool(true),
            "false" => Scalar::Bool(false),
            // Rust also reads "inf" and "nan", so letters other than e are refused.
            _ if word.bytes().all(|b| matches!(b, b'0'..=b'9' | b'+' | b'-' | b'.' | b'e' | b'E')) => match word.parse() {
                Ok(x) => Scalar::Number(x),
                Err(_) => return self.error("a value"),
            },
            _ => return self.error("null, a boolean, a number or a string"),
        };
        self.rest = text[word.len()..].chars();
        Ok(value)
    }

    fn string(&mut self) -> Result<String, String> {
        self.expect('"')?;
        let mut out = String::new();
        loop {
            match self.rest.next() {
                Some('"') => return Ok(out),
                Some('\\') => out.push(self.escape()?),
                Some(c) if c >= ' ' => out.push(c),
                _ => return self.error("the rest of a string"),
            }
        }
    }

    /// What follows a backslash. A surrogate without its partner is an error: UTF-8 has no form for it.
    fn escape(&mut self) -> Result<char, String> {
        Ok(match self.rest.next() {
            Some(c @ ('"' | '\\' | '/')) => c,
            Some('b') => '\x08',
            Some('f') => '\x0c',
            Some('n') => '\n',
            Some('r') => '\r',
            Some('t') => '\t',
            Some('u') => {
                let first = self.hex4()?;
                let pair = if (0xd800..0xdc00).contains(&first) && self.rest.as_str().starts_with("\\u") {
                    self.rest.nth(1);
                    vec![first, self.hex4()?]
                } else {
                    vec![first]
                };
                String::from_utf16(&pair).ok().and_then(|s| s.chars().next()).ok_or("a string has half a surrogate pair")?
            }
            _ => return self.error("an escape"),
        })
    }

    fn hex4(&mut self) -> Result<u16, String> {
        let text = self.rest.as_str();
        match text.get(..4).filter(|h| h.bytes().all(|b| b.is_ascii_hexdigit())).and_then(|h| u16::from_str_radix(h, 16).ok()) {
            Some(unit) => {
                self.rest = text[4..].chars();
                Ok(unit)
            }
            None => self.error("four hex digits"),
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn reads_plain_values() {
        assert_eq!(scalars("[]"), Ok(vec![]));
        assert_eq!(scalars(" [ ] "), Ok(vec![]));
        let got = scalars(r#"[null,true , false,-1.5e3,9007199254740991,"a\"\\\/\b\f\n\r\t\u0001\u00e9\ud83d\ude00é"]"#).unwrap();
        let text = "a\"\\/\x08\x0c\n\r\t\x01\u{e9}\u{1f600}\u{e9}".to_owned();
        assert_eq!(got, [Scalar::Null, Scalar::Bool(true), Scalar::Bool(false), Scalar::Number(-1500.0), Scalar::Number(9_007_199_254_740_991.0), Scalar::Text(text)]);
    }

    #[test]
    fn reads_an_object_of_strings() {
        assert_eq!(strings("{}"), Ok(vec![]));
        assert_eq!(strings(r#"{"a": "b", "c":"d"}"#), Ok(vec![("a".into(), "b".into()), ("c".into(), "d".into())]));
    }

    #[test]
    fn refuses_everything_else() {
        for bad in ["", "[", "[1", "[1,]", "[1]x", "[,]", "[inf]", "[NaN]", "[[1]]", "[{}]", "[\"a]", "[\"\n\"]", "[\"\\x\"]", "[\"\\u12\"]", "[\"\\u+123\"]", "[\"\\ud800\"]", "[\"\\ud800\\u0041\"]", "[\"\\udc00\"]", "{}"] {
            assert!(scalars(bad).is_err(), "{bad:?}");
        }
        for bad in ["", "[]", "{\"a\"}", "{\"a\":1}", "{\"a\":\"b\",}", "{\"a\":\"b\"}}"] {
            assert!(strings(bad).is_err(), "{bad:?}");
        }
    }

    #[test]
    fn writes_what_it_reads() {
        let text: String = (0..=0x10_ffff).step_by(7).chain(0..0x300).filter_map(char::from_u32).collect();
        let mut out = "[".to_owned();
        push_string(&mut out, &text);
        out.push(']');
        assert_eq!(scalars(&out), Ok(vec![Scalar::Text(text)]));
        for x in [0.0, 1_800_000_000.25, 0.1, 1e300, 5e-324, -1.5e-7, 9_007_199_254_740_991.0] {
            let mut out = "[".to_owned();
            push_f64(&mut out, x);
            out.push(']');
            assert_eq!(scalars(&out), Ok(vec![Scalar::Number(x)]));
        }
    }
}

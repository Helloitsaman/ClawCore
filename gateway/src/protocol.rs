//! Versioned NDJSON envelope shared by all three processes. See docs/PROTOCOL.md.

use serde::{Deserialize, Serialize};
use serde_json::{Map, Value};
use tokio::io::{AsyncBufRead, AsyncBufReadExt};

pub const VERSION: u32 = 1;
pub const MAX_LINE: usize = 256 * 1024;

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct Envelope {
    pub version: u32,
    pub id: String,
    #[serde(rename = "type")]
    pub kind: String,
    pub timestamp: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub chat_id: Option<String>,
    #[serde(default)]
    pub payload: Map<String, Value>,
}

impl Envelope {
    pub fn new(kind: &str, chat_id: Option<&str>, payload: Value) -> Self {
        Envelope {
            version: VERSION,
            id: new_id(),
            kind: kind.to_string(),
            timestamp: humantime::format_rfc3339_millis(std::time::SystemTime::now()).to_string(),
            chat_id: chat_id.map(str::to_string),
            payload: match payload {
                Value::Object(m) => m,
                _ => Map::new(),
            },
        }
    }

    pub fn to_line(&self) -> String {
        serde_json::to_string(self).expect("envelope serializes")
    }

    pub fn str(&self, key: &str) -> Option<&str> {
        self.payload.get(key).and_then(Value::as_str)
    }
}

pub fn new_id() -> String {
    uuid::Uuid::new_v4().simple().to_string()
}

#[derive(Debug, PartialEq)]
pub enum ParseError {
    TooLong,
    Json(String),
    Version(u32),
    Invalid(&'static str),
}

impl std::fmt::Display for ParseError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            ParseError::TooLong => write!(f, "line exceeds {MAX_LINE} bytes"),
            ParseError::Json(e) => write!(f, "invalid json: {e}"),
            ParseError::Version(v) => write!(f, "unsupported protocol version {v}"),
            ParseError::Invalid(field) => write!(f, "invalid field: {field}"),
        }
    }
}

/// Validate one line. Unknown fields are ignored (forward compatible); unknown
/// versions are rejected. Unknown event *types* are the caller's decision.
pub fn parse_line(line: &str) -> Result<Envelope, ParseError> {
    if line.len() > MAX_LINE {
        return Err(ParseError::TooLong);
    }
    let env: Envelope = serde_json::from_str(line).map_err(|e| ParseError::Json(e.to_string()))?;
    if env.version != VERSION {
        return Err(ParseError::Version(env.version));
    }
    if env.id.is_empty() || env.id.len() > 128 {
        return Err(ParseError::Invalid("id"));
    }
    if env.kind.is_empty() || env.kind.len() > 64 {
        return Err(ParseError::Invalid("type"));
    }
    if env.timestamp.is_empty() || env.timestamp.len() > 64 {
        return Err(ParseError::Invalid("timestamp"));
    }
    if env
        .chat_id
        .as_ref()
        .is_some_and(|c| c.is_empty() || c.len() > 256)
    {
        return Err(ParseError::Invalid("chat_id"));
    }
    Ok(env)
}

pub enum Line {
    Ok(String),
    TooLong,
    Eof,
}

/// Read one newline-terminated line without ever buffering more than MAX_LINE
/// bytes; an over-long line is consumed and discarded.
pub async fn read_capped_line<R: AsyncBufRead + Unpin>(r: &mut R) -> std::io::Result<Line> {
    let mut buf = Vec::new();
    let mut too_long = false;
    loop {
        let chunk = r.fill_buf().await?;
        if chunk.is_empty() {
            return Ok(if buf.is_empty() && !too_long {
                Line::Eof
            } else if too_long {
                Line::TooLong
            } else {
                Line::Ok(String::from_utf8_lossy(&buf).into_owned())
            });
        }
        let (take, done) = match chunk.iter().position(|b| *b == b'\n') {
            Some(i) => (i + 1, true),
            None => (chunk.len(), false),
        };
        if !too_long {
            buf.extend_from_slice(&chunk[..take]);
            if buf.len() > MAX_LINE + 2 {
                too_long = true;
                buf = Vec::new();
            }
        }
        r.consume(take);
        if done {
            if too_long {
                return Ok(Line::TooLong);
            }
            while matches!(buf.last(), Some(b'\n' | b'\r')) {
                buf.pop();
            }
            return Ok(Line::Ok(String::from_utf8_lossy(&buf).into_owned()));
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn roundtrip() {
        let e = Envelope::new(
            "message.send",
            Some("sim:me"),
            serde_json::json!({"text": "hi"}),
        );
        let back = parse_line(&e.to_line()).unwrap();
        assert_eq!(back, e);
    }

    #[test]
    fn rejects_bad_input() {
        assert!(matches!(parse_line("not json"), Err(ParseError::Json(_))));
        assert!(matches!(
            parse_line(r#"{"version":2,"id":"a","type":"x","timestamp":"t","payload":{}}"#),
            Err(ParseError::Version(2))
        ));
        assert!(matches!(
            parse_line(r#"{"version":1,"id":"","type":"x","timestamp":"t","payload":{}}"#),
            Err(ParseError::Invalid("id"))
        ));
        assert!(matches!(
            parse_line(r#"{"version":1,"id":"a","type":"x","timestamp":"t","payload":[1]}"#),
            Err(ParseError::Json(_))
        ));
        assert_eq!(
            parse_line(&"x".repeat(MAX_LINE + 1)),
            Err(ParseError::TooLong)
        );
        // unknown fields are tolerated
        assert!(
            parse_line(
                r#"{"version":1,"id":"a","type":"x","timestamp":"t","payload":{},"extra":1}"#
            )
            .is_ok()
        );
    }

    #[tokio::test]
    async fn capped_reader_discards_long_lines() {
        let data = format!("{}\nshort\n", "y".repeat(MAX_LINE * 2));
        let mut r = tokio::io::BufReader::new(data.as_bytes());
        assert!(matches!(
            read_capped_line(&mut r).await.unwrap(),
            Line::TooLong
        ));
        assert!(matches!(read_capped_line(&mut r).await.unwrap(), Line::Ok(s) if s == "short"));
        assert!(matches!(read_capped_line(&mut r).await.unwrap(), Line::Eof));
    }
}

//! `journalctl` shim for Void Linux (runit/rsyslog, no systemd).
//! Replaces `/usr/bin/journalctl`.

use std::collections::VecDeque;
use std::fs::File;
use std::io::{self, BufRead, BufReader, Write};
use std::process::{Command, Stdio};
use std::time::{SystemTime, UNIX_EPOCH};

use serde_json::{json, Map, Value};

const LOG_FILE: &str = "/var/log/messages";

#[derive(Debug, PartialEq, Eq)]
struct ParsedLine<'a> {
    timestamp: &'a str,
    priority: &'a str,
    tag: &'a str,
    pid: Option<&'a str>,
    message: &'a str,
}

/// Match Python regex: `(\S+) (\d) (\S*?)(?:\[(\d{1,7})\])?:? (.*)`
fn parse_line(raw: &str) -> Option<ParsedLine<'_>> {
    let s = raw.trim();
    let sp1 = s.find(' ')?;
    if sp1 == 0 {
        return None;
    }
    let timestamp = &s[..sp1];
    let rest1 = &s[sp1 + 1..];
    let b = rest1.as_bytes();
    if b.len() < 3 || !b[0].is_ascii_digit() || b[1] != b' ' {
        return None;
    }
    let priority = &rest1[..1];
    let rest2 = &rest1[2..];

    let sp3 = rest2.find(' ')?;
    let raw_tag_part = &rest2[..sp3];
    let message = &rest2[sp3 + 1..];

    let tag_part = raw_tag_part.strip_suffix(':').unwrap_or(raw_tag_part);
    let (tag, pid) = if let Some(lbr) = tag_part.rfind('[') {
        if let Some(inner) = tag_part[lbr + 1..].strip_suffix(']') {
            if !inner.is_empty() && inner.len() <= 7 && inner.bytes().all(|c| c.is_ascii_digit()) {
                (&tag_part[..lbr], Some(inner))
            } else {
                (tag_part, None)
            }
        } else {
            (tag_part, None)
        }
    } else {
        (tag_part, None)
    };

    Some(ParsedLine {
        timestamp,
        priority,
        tag: tag.trim(),
        pid,
        message,
    })
}

fn format_json(p: &ParsedLine<'_>) -> String {
    let us = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_micros())
        .unwrap_or(0);
    let mut map = Map::new();
    map.insert("__REALTIME_TIMESTAMP".into(), json!(us.to_string()));
    map.insert("MESSAGE".into(), json!(p.message));
    map.insert("SYSLOG_IDENTIFIER".into(), json!(p.tag));
    map.insert("PRIORITY".into(), json!(p.priority));
    if let Some(pid) = p.pid {
        map.insert("_PID".into(), json!(pid));
    }
    Value::Object(map).to_string()
}

fn format_short_monotonic(p: &ParsedLine<'_>) -> String {
    match p.pid {
        Some(pid) => format!("{} {} {}[{}]: {}", p.timestamp, p.priority, p.tag, pid, p.message),
        None => format!("{} {} {}: {}", p.timestamp, p.priority, p.tag, p.message),
    }
}

fn format_cat(p: &ParsedLine<'_>) -> String {
    p.message.to_string()
}

#[derive(Clone, Copy)]
enum Format {
    Json,
    Short,
    Cat,
}

impl Format {
    fn render(self, p: &ParsedLine<'_>) -> String {
        match self {
            Format::Json => format_json(p),
            Format::Short => format_short_monotonic(p),
            Format::Cat => format_cat(p),
        }
    }
}

pub fn run(args: &[String]) -> i32 {
    let mut follow = false;
    let mut output_format = "short";
    let mut unit_filter: Option<&str> = None;
    let mut line_count: Option<i64> = None;

    let mut i = 0;
    while i < args.len() {
        let a = args[i].as_str();
        if a == "-f" {
            follow = true;
            i += 1;
        } else if a == "-o" && i + 1 < args.len() {
            output_format = &args[i + 1];
            i += 2;
        } else if a == "-u" && i + 1 < args.len() {
            unit_filter = Some(&args[i + 1]);
            i += 2;
        } else if (a == "-n" || a == "--lines") && i + 1 < args.len() {
            match args[i + 1].parse::<i64>() {
                Ok(n) => line_count = Some(n),
                Err(_) => {
                    eprintln!("journalctl shim: invalid line count '{}'", args[i + 1]);
                    return 1;
                }
            }
            i += 2;
        } else if let Some(rest) = a.strip_prefix("--lines=") {
            match rest.parse::<i64>() {
                Ok(n) => line_count = Some(n),
                Err(_) => {
                    eprintln!("journalctl shim: invalid line count '{a}'");
                    return 1;
                }
            }
            i += 1;
        } else {
            i += 1;
        }
    }

    let fmt = match output_format {
        "json" => Format::Json,
        "short-monotonic" | "short" => Format::Short,
        "cat" => Format::Cat,
        other => {
            eprintln!("journalctl shim: unsupported format '{other}'");
            return 1;
        }
    };

    if let Some(n) = line_count {
        if n < 0 {
            eprintln!("journalctl shim: line count must be non-negative");
            return 1;
        }
    }

    let stdout = io::stdout();
    let mut out = io::BufWriter::new(stdout.lock());

    if follow {
        let tail_lines = line_count.unwrap_or(10).to_string();
        let Ok(mut child) = Command::new("tail")
            .args(["-n", &tail_lines, "-F", LOG_FILE])
            .stdout(Stdio::piped())
            .spawn()
        else {
            eprintln!("journalctl shim: failed to run tail");
            return 1;
        };
        if let Some(child_out) = child.stdout.take() {
            let mut reader = BufReader::new(child_out);
            let mut buf = Vec::new();
            loop {
                buf.clear();
                match reader.read_until(b'\n', &mut buf) {
                    Ok(0) | Err(_) => break,
                    Ok(_) => {
                        let line = String::from_utf8_lossy(&buf);
                        if let Some(parsed) = parse_line(&line) {
                            if unit_filter.is_none_or(|u| u == parsed.tag) {
                                let rendered = fmt.render(&parsed);
                                if writeln!(out, "{rendered}").is_err() || out.flush().is_err() {
                                    break;
                                }
                            }
                        }
                    }
                }
            }
        }
        let _ = child.kill();
        let _ = child.wait();
        return 0;
    }

    let Ok(file) = File::open(LOG_FILE) else {
        eprintln!("journalctl shim: cannot open {LOG_FILE}");
        return 1;
    };
    let mut reader = BufReader::new(file);
    let mut buf = Vec::new();

    if let Some(cap) = line_count {
        let cap = cap as usize;
        let mut ring: VecDeque<String> = VecDeque::with_capacity(cap.min(4096));
        loop {
            buf.clear();
            match reader.read_until(b'\n', &mut buf) {
                Ok(0) | Err(_) => break,
                Ok(_) => {
                    let line = String::from_utf8_lossy(&buf);
                    if let Some(parsed) = parse_line(&line) {
                        if unit_filter.is_none_or(|u| u == parsed.tag) {
                            if cap > 0 {
                                if ring.len() == cap {
                                    ring.pop_front();
                                }
                                ring.push_back(fmt.render(&parsed));
                            }
                        }
                    }
                }
            }
        }
        for rendered in ring {
            if writeln!(out, "{rendered}").is_err() {
                break;
            }
        }
    } else {
        loop {
            buf.clear();
            match reader.read_until(b'\n', &mut buf) {
                Ok(0) | Err(_) => break,
                Ok(_) => {
                    let line = String::from_utf8_lossy(&buf);
                    if let Some(parsed) = parse_line(&line) {
                        if unit_filter.is_none_or(|u| u == parsed.tag) {
                            if writeln!(out, "{}", fmt.render(&parsed)).is_err() {
                                break;
                            }
                        }
                    }
                }
            }
        }
    }
    let _ = out.flush();
    0
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn parses_rsyslog_lines_and_formats() {
        let line = "2027-01-01T10:35:10.841115+00:00 6 sshd-session[916]: Accepted publickey for vamos\n";
        let p = parse_line(line).unwrap();
        assert_eq!(p.timestamp, "2027-01-01T10:35:10.841115+00:00");
        assert_eq!(p.priority, "6");
        assert_eq!(p.tag, "sshd-session");
        assert_eq!(p.pid, Some("916"));
        assert_eq!(p.message, "Accepted publickey for vamos");
        assert_eq!(
            format_short_monotonic(&p),
            "2027-01-01T10:35:10.841115+00:00 6 sshd-session[916]: Accepted publickey for vamos"
        );
        let j: Value = serde_json::from_str(&format_json(&p)).unwrap();
        assert_eq!(j["SYSLOG_IDENTIFIER"], "sshd-session");
        assert_eq!(j["_PID"], "916");
        assert_eq!(j["PRIORITY"], "6");

        let no_pid = "2027-01-01T10:35:10.841115+00:00 5 vamosd: relay connected";
        let p2 = parse_line(no_pid).unwrap();
        assert_eq!(p2.tag, "vamosd");
        assert_eq!(p2.pid, None);
        assert_eq!(format_cat(&p2), "relay connected");
    }
}

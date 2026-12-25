// Minimal in-memory dispatch server (same wire protocol), Rust: std networking,
// one thread per keep-alive connection, serde_json + hmac/sha2.
use hmac::{Hmac, Mac};
use serde_json::{json, Value};
use sha2::Sha256;
use std::collections::VecDeque;
use std::io::{BufRead, BufReader, Read, Write};
use std::net::{TcpListener, TcpStream};
use std::sync::{Arc, Mutex};

struct State { q: VecDeque<Value>, n: u64, done: u64 }

fn handle(stream: TcpStream, st: Arc<Mutex<State>>, token: Arc<Vec<u8>>) {
    stream.set_nodelay(true).ok();
    let mut out = stream.try_clone().unwrap();
    let mut r = BufReader::new(stream);
    loop {
        let mut line = String::new();
        if r.read_line(&mut line).unwrap_or(0) == 0 { return; }
        let path = line.split_whitespace().nth(1).unwrap_or("/").to_string();
        let (mut len, mut ts, mut sig) = (0usize, String::new(), String::new());
        loop {
            let mut h = String::new();
            if r.read_line(&mut h).unwrap_or(0) == 0 { return; }
            let h = h.trim_end();
            if h.is_empty() { break; }
            if let Some((k, v)) = h.split_once(':') {
                match k.to_ascii_lowercase().as_str() {
                    "content-length" => len = v.trim().parse().unwrap_or(0),
                    "x-dh-ts" => ts = v.trim().to_string(),
                    "x-dh-sig" => sig = v.trim().to_string(),
                    _ => {}
                }
            }
        }
        let mut body = vec![0u8; len];
        if r.read_exact(&mut body).is_err() { return; }
        let mut mac = Hmac::<Sha256>::new_from_slice(&token).unwrap();
        mac.update(format!("{}.{}.", ts, path).as_bytes());
        mac.update(&body);
        let ok = hex::decode(&sig).map(|s| mac.verify_slice(&s).is_ok()).unwrap_or(false);
        let (code, resp) = if !ok { (401, json!({"error": "unauthorized"})) } else {
            let b: Value = serde_json::from_slice(&body).unwrap_or(Value::Null);
            let mut s = st.lock().unwrap();
            match path.as_str() {
                "/submit" => {
                    if let Some(ts) = b["tasks"].as_array() {
                        for t in ts {
                            s.n += 1;
                            let id = format!("j.{}", s.n);
                            s.q.push_back(json!({"id": id, "kind": t["kind"], "payload": t["payload"]}));
                        }
                    }
                    (200, json!({}))
                }
                "/lease" => (200, match s.q.pop_front() { Some(t) => json!({"tasks": [t]}), None => json!({"tasks": []}) }),
                "/complete" => { s.done += 1; (200, json!({"accepted": true})) }
                _ => (200, json!({})),
            }
        };
        let data = resp.to_string();
        let msg = format!("HTTP/1.1 {} OK\r\nContent-Type: application/json\r\nContent-Length: {}\r\n\r\n{}", code, data.len(), data);
        if out.write_all(msg.as_bytes()).is_err() { return; }
    }
}

fn main() {
    let a: Vec<String> = std::env::args().collect();
    let token = Arc::new(a[2].as_bytes().to_vec());
    let st = Arc::new(Mutex::new(State { q: VecDeque::new(), n: 0, done: 0 }));
    for s in TcpListener::bind(format!("127.0.0.1:{}", a[1])).unwrap().incoming().flatten() {
        let (st, token) = (st.clone(), token.clone());
        std::thread::spawn(move || handle(s, st, token));
    }
}

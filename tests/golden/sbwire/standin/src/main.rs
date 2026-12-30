// Copyright (c) 2026 Shane Smith / Sassy Consulting LLC
// SPDX-License-Identifier: Apache-2.0
//! A stand-in for Sassy Browser's native MCP listener.
//!
//! The upgrade (an `Origin` header is answered 403, messages over 1 MiB are
//! refused, ten seconds for the handshake) and the Hello check follow
//! `handle_client` in the browser's src/mcp_server_native.rs, with the same
//! tokio-tungstenite 0.24 and the browser's own src/mcp_protocol.rs and
//! src/mcp_codec.rs. Behind it is a toy: one tab and canned answers. It
//! exists to run sassymcp/_sbwire.py against the real WebSocket library and
//! the real serializer, which the Python mock in tests/test_sbrowser.py is not.
//!
//! Prints `port <n>` once listening. The token is argv[1].
#![allow(dead_code)]

#[path = "/home/claude/ace2.0/src/mcp_codec.rs"]
mod mcp_codec;
#[path = "/home/claude/ace2.0/src/mcp_protocol.rs"]
mod mcp_protocol;

use futures::{SinkExt, StreamExt};
use mcp_codec::{build_frame_body, parse_frame_body, MAX_COMMAND_BYTES};
use mcp_protocol::*;
use std::collections::HashMap;
use std::time::Duration;
use tokio_tungstenite::tungstenite::Message as WsMessage;

fn text_node(r: &str, text: &str) -> ElementInfo {
    ElementInfo { ref_id: r.into(), tag: "#text".into(), id: None, classes: vec![], text: Some(text.into()),
        attributes: HashMap::new(), interactive: false, bounds: None, children: vec![] }
}

fn element(r: &str, tag: &str, interactive: bool, attrs: &[(&str, &str)], children: Vec<ElementInfo>) -> ElementInfo {
    ElementInfo { ref_id: r.into(), tag: tag.into(), id: None, classes: vec![], text: None,
        attributes: attrs.iter().map(|(k, v)| (k.to_string(), v.to_string())).collect(), interactive,
        bounds: Some(ElementBounds { x: 8.0, y: 20.5, width: 120.0, height: 18.0 }), children }
}

async fn client(stream: tokio::net::TcpStream, token: String) -> Result<(), String> {
    use tokio_tungstenite::tungstenite::handshake::server::{ErrorResponse, Request, Response};
    #[allow(clippy::result_large_err)]
    let no_pages = |request: &Request, response: Response| -> Result<Response, ErrorResponse> {
        if request.headers().contains_key("origin") {
            let mut refusal = ErrorResponse::new(None);
            *refusal.status_mut() = tokio_tungstenite::tungstenite::http::StatusCode::FORBIDDEN;
            return Err(refusal);
        }
        Ok(response)
    };
    let mut limits = tokio_tungstenite::tungstenite::protocol::WebSocketConfig::default();
    limits.max_message_size = Some(MAX_COMMAND_BYTES);
    limits.max_frame_size = Some(MAX_COMMAND_BYTES);
    let upgrade = tokio_tungstenite::accept_hdr_async_with_config(stream, no_pages, Some(limits));
    let ws = tokio::time::timeout(Duration::from_secs(10), upgrade).await
        .map_err(|_| "upgrade timed out".to_string())?
        .map_err(|e| format!("upgrade failed: {e}"))?;
    let (mut sink, mut stream) = ws.split();

    macro_rules! send {
        ($value:expr) => {{
            let body = build_frame_body(&$value).map_err(|e| e.to_string())?;
            sink.send(WsMessage::Binary(body)).await.map_err(|e| e.to_string())?;
        }};
    }

    let hello = tokio::time::timeout(Duration::from_secs(10), stream.next()).await
        .map_err(|_| "handshake timeout".to_string())?
        .ok_or("closed before handshake")?
        .map_err(|e| format!("handshake error: {e}"))?;
    let WsMessage::Binary(bytes) = hello else { return Err("expected binary Hello".into()) };
    match parse_frame_body::<McpCommand>(&bytes).map_err(|e| e.to_string())? {
        McpCommand::Hello { protocol_version, auth_token, .. } => {
            if protocol_version != PROTOCOL_VERSION {
                send!(McpResponse::Error { code: ErrorCode::VersionMismatch,
                    message: format!("version mismatch: server={}, client={}", PROTOCOL_VERSION, protocol_version) });
                return Err("version".into());
            }
            if auth_token.as_deref() != Some(token.as_str()) {
                send!(McpResponse::Error { code: ErrorCode::PermissionDenied, message: "authentication failed".into() });
                return Err("auth".into());
            }
            send!(McpResponse::Welcome { server_name: "Sassy Browser stand-in".into(), protocol_version: PROTOCOL_VERSION,
                capabilities: vec!["navigation".into(), "reading".into(), "tabs".into()] });
        }
        _ => return Err("expected Hello".into()),
    }

    let mut url = "sassy://newtab".to_string();
    let mut loading = 0u32;
    let mut answered = 0u32;
    while let Some(msg) = stream.next().await {
        let data = match msg.map_err(|e| e.to_string())? {
            WsMessage::Binary(d) => d,
            WsMessage::Close(_) => return Ok(()),
            _ => continue,
        };
        let cmd = match parse_frame_body::<McpCommand>(&data) {
            Ok(c) => c,
            Err(e) => {
                send!(McpResponse::Error { code: ErrorCode::InvalidCommand, message: format!("parse error: {e}") });
                continue;
            }
        };
        answered += 1;
        if answered % 3 == 0 {
            // What the browser does with a detection alert: a frame nobody asked for.
            send!(McpResponse::Notification { event_type: NotificationType::DetectionAlert, payload: vec![1, 2, 3] });
        }
        let answer = match cmd {
            McpCommand::Ping { seq } => McpResponse::Pong { seq },
            McpCommand::Goodbye => {
                send!(McpResponse::Ok { message: "goodbye".into() });
                return Ok(());
            }
            McpCommand::Navigate { url: to, .. } => {
                url = to.clone();
                loading = 2;
                McpResponse::Ok { message: format!("Navigating to {to}") }
            }
            McpCommand::ListTabs => {
                let still = loading > 0;
                loading = loading.saturating_sub(1);
                McpResponse::TabList {
                    tabs: vec![TabInfo { id: 7, index: 0, title: if still { String::new() } else { "Caf\u{e9} \u{65e5}\u{672c}".into() },
                        url: url.clone(), loading: still, trust_level: 2 }],
                    active_tab_id: Some(7),
                }
            }
            McpCommand::ReadTree { depth, filter, .. } => McpResponse::PageTree {
                tree: Box::new(element("ref_1", "html", false, &[], vec![
                    element("ref_2", "a", true, &[("href", "https://example.com/\u{e4}")], vec![text_node("ref_3", "Weiter \u{2192}")]),
                    element("ref_4", "input", true, &[("type", "text"), ("name", "q")], vec![]),
                ])),
                depth, filter,
            },
            McpCommand::GetText { selector, .. } => McpResponse::TextContent { text: "Gr\u{fc}\u{df}e \u{4e16}\u{754c} ".repeat(20_000), selector },
            McpCommand::Click { target, .. } => McpResponse::ClickResult { success: true, element_info: Some(format!("{target:?}")) },
            McpCommand::TypeText { text, .. } => McpResponse::Ok { message: text },
            McpCommand::Screenshot { format, .. } => McpResponse::ScreenshotData {
                image_bytes: (0..300_000u32).map(|i| (i % 251) as u8).collect(), format, width: 640, height: 480 },
            McpCommand::GetBrowserInfo => McpResponse::BrowserInfo { name: "Sassy Browser".into(), version: "stand-in".into(),
                engine: "SassyEngine (Rust)".into(), features: vec!["mcp-native-binary".into()] },
            McpCommand::GetForemanStatus => McpResponse::ForemanStatus { name: "Sassy Browser".into(), version: "stand-in".into(),
                features_on: 8, features_off: 1, viewer_count: 10, format_count: 300, health: 95, status: "Excellent".into(),
                changes_this_session: 0, denied: 0, theme_name: "nova".into(), dark_mode: true },
            other => McpResponse::Error { code: ErrorCode::NotAvailable, message: format!("the stand-in does not do {other:?}") },
        };
        send!(answer);
    }
    Ok(())
}

#[tokio::main]
async fn main() {
    let token = std::env::args().nth(1).expect("usage: sbwire-standin <token>");
    let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.expect("bind");
    println!("port {}", listener.local_addr().expect("addr").port());
    loop {
        let (stream, _) = listener.accept().await.expect("accept");
        let token = token.clone();
        tokio::spawn(async move {
            if let Err(e) = client(stream, token).await {
                eprintln!("client ended: {e}");
            }
        });
    }
}

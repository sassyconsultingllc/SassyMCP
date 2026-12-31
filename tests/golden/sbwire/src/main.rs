// Copyright (c) 2026 Shane Smith / Sassy Consulting LLC
// SPDX-License-Identifier: Apache-2.0
//! Prints `label<TAB>hex` for one frame of every McpCommand and McpResponse
//! variant, built with the browser's own protocol and codec sources.
//! tests/test_sbrowser.py holds the same values in Python and must produce
//! and read exactly these bytes. Regenerate with ./regenerate.sh.
#![allow(dead_code)]

#[path = "/home/claude/ace2.0/src/mcp_codec.rs"]
mod mcp_codec;
#[path = "/home/claude/ace2.0/src/mcp_protocol.rs"]
mod mcp_protocol;

use mcp_codec::build_frame_body;
use mcp_protocol::*;
use std::collections::HashMap;

fn show<T: serde::Serialize>(label: &str, value: &T) {
    let frame = build_frame_body(value).expect("encode");
    let hex: String = frame.iter().map(|b| format!("{b:02x}")).collect();
    println!("{label}\t{hex}");
}

fn one(k: &str, v: &str) -> HashMap<String, String> {
    HashMap::from([(k.to_string(), v.to_string())])
}

fn leaf() -> ElementInfo {
    ElementInfo {
        ref_id: "e2".into(),
        tag: "a".into(),
        id: Some("lnk".into()),
        classes: vec!["btn".into(), "primary".into()],
        text: Some("Weiter \u{2192} \u{65e5}\u{672c}".into()),
        attributes: one("href", "https://example.com/\u{e4}"),
        interactive: true,
        bounds: Some(ElementBounds { x: 1.5, y: -2.0, width: 100.25, height: 20.0 }),
        children: vec![],
    }
}

fn root() -> ElementInfo {
    ElementInfo {
        ref_id: "e1".into(),
        tag: "html".into(),
        id: None,
        classes: vec![],
        text: None,
        attributes: HashMap::new(),
        interactive: false,
        bounds: None,
        children: vec![leaf()],
    }
}

fn main() {
    println!("version\t{PROTOCOL_VERSION}");
    use McpCommand as C;
    show("cmd.Hello", &C::Hello { client_name: "SassyMCP \u{2713}".into(), protocol_version: 4, auth_token: Some("ab".repeat(32)) });
    show("cmd.Hello.none", &C::Hello { client_name: "x".into(), protocol_version: 3, auth_token: None });
    show("cmd.Ping", &C::Ping { seq: 0x0102030405060708 });
    show("cmd.Goodbye", &C::Goodbye);
    show("cmd.Navigate", &C::Navigate { url: "https://example.com/caf\u{e9}?q=\u{65e5}\u{672c}".into(), tab: None, wait_for_load: true });
    show("cmd.Navigate.tab", &C::Navigate { url: "https://a.test/".into(), tab: Some(7), wait_for_load: false });
    show("cmd.GoBack", &C::GoBack { tab: None });
    show("cmd.GoForward", &C::GoForward { tab: Some(u64::MAX) });
    show("cmd.Reload", &C::Reload { tab: None });
    show("cmd.ListTabs", &C::ListTabs);
    show("cmd.NewTab", &C::NewTab { url: Some("https://example.org/".into()) });
    show("cmd.NewTab.none", &C::NewTab { url: None });
    show("cmd.CloseTab", &C::CloseTab { tab_id: 12 });
    show("cmd.ActivateTab", &C::ActivateTab { tab_id: 13 });
    show("cmd.ReadPage", &C::ReadPage { tab: None });
    show("cmd.ReadTree", &C::ReadTree { tab: None, depth: 40, filter: "interactive".into() });
    show("cmd.GetText", &C::GetText { tab: None, selector: Some("#main > p".into()) });
    show("cmd.GetText.none", &C::GetText { tab: Some(2), selector: None });
    show("cmd.FindElement", &C::FindElement { query: "a.btn".into(), tab: None, max_results: 25 });
    show("cmd.FindText", &C::FindText { query: "\u{dc}bersicht".into(), case_sensitive: true, tab: None });
    show("cmd.Click.element", &C::Click { tab: None, target: ClickTarget::Element("e2".into()), button: MouseButton::Left, click_count: 1 });
    show("cmd.Click.point", &C::Click { tab: Some(1), target: ClickTarget::Point { x: 10.5, y: 200.25 }, button: MouseButton::Right, click_count: 2 });
    show("cmd.TypeText", &C::TypeText { tab: None, text: "h\u{e9}llo \u{1f600}".into(), element_ref: Some("e5".into()), clear_first: true });
    show("cmd.TypeText.focused", &C::TypeText { tab: None, text: "".into(), element_ref: None, clear_first: false });
    show("cmd.PressKey", &C::PressKey { tab: None, key: "Enter".into() });
    show("cmd.Scroll", &C::Scroll { tab: None, delta_x: 0.0, delta_y: 600.0, element_ref: None });
    show("cmd.Scroll.element", &C::Scroll { tab: None, delta_x: -1.5, delta_y: 0.25, element_ref: Some("e9".into()) });
    show("cmd.FormInput.text", &C::FormInput { tab: None, element_ref: "e3".into(), value: FormValue::Text("v".into()) });
    show("cmd.FormInput.bool", &C::FormInput { tab: None, element_ref: "e3".into(), value: FormValue::Bool(true) });
    show("cmd.FormInput.number", &C::FormInput { tab: None, element_ref: "e3".into(), value: FormValue::Number(2.5) });
    show("cmd.Screenshot", &C::Screenshot { tab: None, full_page: false, element_ref: None, format: ImageFormat::Jpeg });
    show("cmd.Screenshot.element", &C::Screenshot { tab: Some(4), full_page: true, element_ref: Some("e7".into()), format: ImageFormat::Png });
    show("cmd.ExecuteScript", &C::ExecuteScript { tab: None, code: "1+1".into() });
    show("cmd.GetSecurityStatus", &C::GetSecurityStatus { tab: None });
    show("cmd.GetTrustLevel", &C::GetTrustLevel { tab: Some(3) });
    show("cmd.GetDetectionAlerts", &C::GetDetectionAlerts);
    show("cmd.ClearDetectionAlerts", &C::ClearDetectionAlerts);
    show("cmd.OpenFile", &C::OpenFile { path: "/tmp/a.pdf".into() });
    show("cmd.GetFileInfo", &C::GetFileInfo { tab: None });
    show("cmd.Cookie", &C::Cookie { action: CookieAction::Set, domain: "example.com".into(), name: "sid".into(), value: Some("1".into()) });
    show("cmd.Cookie.list", &C::Cookie { action: CookieAction::List, domain: "".into(), name: "".into(), value: None });
    show("cmd.VaultQuery", &C::VaultQuery { domain: "example.com".into() });
    show("cmd.SearchBookmarks", &C::SearchBookmarks { query: "rust".into() });
    show("cmd.AddBookmark", &C::AddBookmark { url: "https://a.test/".into(), title: "A".into(), folder_id: Some("f1".into()) });
    show("cmd.SearchHistory", &C::SearchHistory { query: "q".into(), limit: 10 });
    show("cmd.StartDownload", &C::StartDownload { url: "https://a.test/f.zip".into(), filename: None });
    show("cmd.ListDownloads", &C::ListDownloads);
    show("cmd.WebSearch", &C::WebSearch { query: "sassy".into() });
    show("cmd.GetBrowserInfo", &C::GetBrowserInfo);
    show("cmd.Extension", &C::Extension { name: "list".into(), payload: vec![0, 1, 254, 255] });
    show("cmd.GetForemanStatus", &C::GetForemanStatus);
    show("cmd.ForemanQuery", &C::ForemanQuery { aspect: "health".into() });
    show("cmd.ForemanModify", &C::ForemanModify { target: "theme.dark_mode".into(), action: ForemanActionWire::Configure, params: one("value", "true"), source: "sassymcp".into() });
    show("cmd.HelloChallenge", &C::HelloChallenge { client_name: "SassyMCP".into(), protocol_version: 4, client_nonce: (100u8..132).collect(), capabilities: vec!["navigation-result".into()] });
    show("cmd.HelloProof", &C::HelloProof { proof: vec![7; 32], client_key: Some(vec![9; 32]) });
    show("cmd.HelloProof.nokey", &C::HelloProof { proof: vec![7; 32], client_key: None });
    show("cmd.Enveloped", &C::Enveloped { id: 5, command: Box::new(C::Ping { seq: 9 }) });

    use McpResponse as R;
    show("resp.Welcome", &R::Welcome { server_name: "Sassy Browser v0.17.0".into(), protocol_version: 4, capabilities: vec!["navigation".into(), "tabs".into()] });
    show("resp.NavigationComplete", &R::NavigationComplete { url: "https://a.test/".into(), title: "T\u{ef}tle".into(), status_code: 404, load_time_ms: 1234 });
    show("resp.PageContent", &R::PageContent { url: "https://a.test/".into(), title: "A".into(), text_content: "Gr\u{fc}\u{df}e \u{4e16}\u{754c}".into(), html_snippet: Some("<p>".into()), trust_level: 2 });
    show("resp.PageContent.empty", &R::PageContent { url: "".into(), title: "".into(), text_content: "".into(), html_snippet: None, trust_level: 0 });
    show("resp.PageTree", &R::PageTree { tree: Box::new(root()), depth: 40, filter: "interactive".into() });
    show("resp.TextContent", &R::TextContent { text: "hello".into(), selector: Some("p".into()) });
    show("resp.TextContent.none", &R::TextContent { text: "".into(), selector: None });
    show("resp.ElementMatches", &R::ElementMatches { query: "a".into(), matches: vec![leaf(), root()] });
    show("resp.ElementMatches.empty", &R::ElementMatches { query: "zz".into(), matches: vec![] });
    show("resp.ScreenshotData", &R::ScreenshotData { image_bytes: vec![0x89, 0x50, 0x4e, 0x47, 0, 255], format: ImageFormat::Png, width: 1920, height: 1080 });
    show("resp.ScreenshotData.jpeg", &R::ScreenshotData { image_bytes: vec![], format: ImageFormat::Jpeg, width: 0, height: 0 });
    show("resp.ClickResult", &R::ClickResult { success: true, element_info: Some("<a> Weiter".into()) });
    show("resp.ClickResult.none", &R::ClickResult { success: false, element_info: None });
    show("resp.TypeResult", &R::TypeResult { success: true });
    show("resp.KeyResult", &R::KeyResult { success: true, key: "Enter".into() });
    show("resp.ScrollResult", &R::ScrollResult { scroll_y: 600.0, max_scroll: 2400.5, note: Some("scrolled the box".into()) });
    show("resp.ScrollResult.none", &R::ScrollResult { scroll_y: 0.0, max_scroll: 0.0, note: None });
    show("resp.FormInputResult", &R::FormInputResult { success: true, element_ref: "e3".into() });
    show("resp.ScriptResult", &R::ScriptResult { output: "2".into(), error: None, console: vec!["log".into()] });
    show("resp.SecurityStatus", &R::SecurityStatus { url: "https://phish.test/".into(), trust_level: 0, trust_description: "Untrusted".into(), detection_alerts: 2, cumulative_score: 4.5 });
    show("resp.TrustLevel", &R::TrustLevel { trust_level: 3, trust_description: "Established".into() });
    show("resp.DetectionAlerts", &R::DetectionAlerts { alerts: vec![DetectionAlertWire { rule_name: "canvas-probe".into(), level: 2, description: "reads canvas \u{2014} twice".into(), url: "https://t.test/x".into(), domain: "t.test".into(), score: 1.25, action: 1 }], total_emitted: 9, cumulative_score: 3.75 });
    show("resp.DetectionAlerts.empty", &R::DetectionAlerts { alerts: vec![], total_emitted: 0, cumulative_score: 0.0 });
    show("resp.TabList", &R::TabList { tabs: vec![TabInfo { id: 7, index: 0, title: "Caf\u{e9}".into(), url: "https://a.test/".into(), loading: true, trust_level: 1 }, TabInfo { id: u64::MAX, index: 1, title: "".into(), url: "sassy://files".into(), loading: false, trust_level: 4 }], active_tab_id: Some(7) });
    show("resp.TabList.empty", &R::TabList { tabs: vec![], active_tab_id: None });
    show("resp.BrowserInfo", &R::BrowserInfo { name: "Sassy Browser".into(), version: "0.17.0".into(), engine: "SassyEngine (Rust)".into(), features: vec!["password-vault".into()] });
    show("resp.FindResults", &R::FindResults { query: "\u{dc}bersicht".into(), match_count: 3 });
    show("resp.CookieResult", &R::CookieResult { cookies: vec![CookieWire { domain: "a.test".into(), name: "sid".into(), value: "1".into(), secure: true, http_only: false }] });
    show("resp.VaultResult", &R::VaultResult { domain: "a.test".into(), has_credentials: true, username: Some("sas".into()) });
    show("resp.OpenFileResult", &R::OpenFileResult { path: "/tmp/a.pdf".into(), format: "pdf".into(), viewer: "PDF".into() });
    show("resp.FileInfo", &R::FileInfo { path: "/tmp/a.pdf".into(), size: 1 << 33, format: "pdf".into() });
    show("resp.LinkResults", &R::LinkResults { links: vec![LinkWire { url: "https://a.test/".into(), title: "A".into() }] });
    show("resp.DownloadList", &R::DownloadList { downloads: vec![DownloadWire { url: "https://a.test/f.zip".into(), filename: "f.zip".into(), received: 10, total: Some(20), done: false }, DownloadWire { url: "u".into(), filename: "g".into(), received: 5, total: None, done: true }] });
    show("resp.Ok", &R::Ok { message: "Navigating to https://a.test/".into() });
    show("resp.Error.Unknown", &R::Error { code: ErrorCode::Unknown, message: "?".into() });
    show("resp.Error.InvalidCommand", &R::Error { code: ErrorCode::InvalidCommand, message: "parse error".into() });
    show("resp.Error.PermissionDenied", &R::Error { code: ErrorCode::PermissionDenied, message: "authentication failed".into() });
    show("resp.Error.NotFound", &R::Error { code: ErrorCode::NotFound, message: "No tab with id 9".into() });
    show("resp.Error.Timeout", &R::Error { code: ErrorCode::Timeout, message: "t".into() });
    show("resp.Error.VersionMismatch", &R::Error { code: ErrorCode::VersionMismatch, message: "version mismatch: server=4, client=3".into() });
    show("resp.Error.InternalError", &R::Error { code: ErrorCode::InternalError, message: "i".into() });
    show("resp.Error.RateLimited", &R::Error { code: ErrorCode::RateLimited, message: "r".into() });
    show("resp.Error.NotAvailable", &R::Error { code: ErrorCode::NotAvailable, message: "No web page in the active tab".into() });
    show("resp.Pong", &R::Pong { seq: 42 });
    show("resp.Notification", &R::Notification { event_type: NotificationType::DetectionAlert, payload: vec![1, 2, 3] });
    show("resp.ForemanStatus", &R::ForemanStatus { name: "Sassy Browser".into(), version: "0.17.0".into(), features_on: 8, features_off: 1, viewer_count: 10, format_count: 300, health: 95, status: "Excellent".into(), changes_this_session: 3, denied: 0, theme_name: "nova".into(), dark_mode: true });
    show("resp.ForemanQueryResult", &R::ForemanQueryResult { aspect: "health".into(), data: "{\"health\":95}".into() });
    show("resp.ForemanModifyResult", &R::ForemanModifyResult { approved: false, reason: "policy".into(), applied: false });
    show("resp.Error.TooManyClients", &R::Error { code: ErrorCode::TooManyClients, message: "full".into() });
    show("resp.Challenge", &R::Challenge { server_name: "Sassy Browser".into(), protocol_version: 4, server_nonce: (0u8..32).collect(), instance: (200u8..216).collect(), server_proof: vec![3; 32] });
    show("resp.Enveloped", &R::Enveloped { id: 5, response: Box::new(R::Pong { seq: 9 }) });
    show("resp.NavigationResult", &R::NavigationResult { url: "u".into(), title: "t".into(), status_code: None, load_time_ms: Some(12), timed_out: false });
    show("resp.NavigationResult.full", &R::NavigationResult { url: "u".into(), title: "t".into(), status_code: Some(404), load_time_ms: None, timed_out: true });
}

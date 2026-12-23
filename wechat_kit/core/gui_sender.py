"""macOS WeChat-Chatter 桌面端文件 / 图片 / 视频粘贴发送引擎（带锁屏检测、Vision OCR 会话标题防错发校验与剪贴板恢复）。"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import tempfile
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

from .inbox_daemon import DEFAULT_INBOX_DB, record_ai_sent

_SWIFT_HELPER_SOURCE = r"""
import AppKit
import ApplicationServices
import CoreGraphics
import Foundation
import Vision

struct ResultPayload: Codable {
    var ok: Bool
    var code: String
    var message: String
    var pid: Int32
    var screen_locked: Bool
    var ax_trusted: Bool
    var screen_capture: Bool
    var header_ocr: String
    var header_verified: Bool
}

func emit(_ r: ResultPayload, exitCode: Int32 = 0) -> Never {
    let enc = JSONEncoder()
    if let data = try? enc.encode(r), let s = String(data: data, encoding: .utf8) {
        print(s)
    } else {
        print("{\"ok\":false,\"code\":\"encode_error\"}")
    }
    exit(exitCode)
}

func isScreenLocked() -> Bool {
    guard let dict = CGSessionCopyCurrentDictionary() as? [String: Any] else { return false }
    if let locked = dict["CGSSessionScreenIsLocked"] as? Bool { return locked }
    if let lockedInt = dict["CGSSessionScreenIsLocked"] as? Int { return lockedInt != 0 }
    return false
}

func findMainWeChatWindow(pid: Int32) -> CGRect? {
    guard let list = CGWindowListCopyWindowInfo([.optionOnScreenOnly], kCGNullWindowID) as? [[String: Any]] else {
        return nil
    }
    var best: CGRect? = nil
    var bestArea: Double = 0
    for w in list {
        guard let ownerPid = w[kCGWindowOwnerPID as String] as? Int32, ownerPid == pid else { continue }
        guard let layer = w[kCGWindowLayer as String] as? Int, layer == 0 else { continue }
        guard let bd = w[kCGWindowBounds as String] as? [String: Any] else { continue }
        let width = bd["Width"] as? Double ?? 0
        let height = bd["Height"] as? Double ?? 0
        guard width >= 400 && height >= 400 else { continue }
        let area = width * height
        if area > bestArea {
            bestArea = area
            best = CGRect(x: bd["X"] as? Double ?? 0, y: bd["Y"] as? Double ?? 0, width: width, height: height)
        }
    }
    return best
}

func postKey(_ keyCode: CGKeyCode, flags: CGEventFlags = []) {
    let src = CGEventSource(stateID: .hidSystemState)
    let down = CGEvent(keyboardEventSource: src, virtualKey: keyCode, keyDown: true)!
    down.flags = flags
    let up = CGEvent(keyboardEventSource: src, virtualKey: keyCode, keyDown: false)!
    up.flags = flags
    down.post(tap: .cghidEventTap)
    usleep(35_000)
    up.post(tap: .cghidEventTap)
    usleep(55_000)
}

func clickPoint(_ pt: CGPoint) {
    let src = CGEventSource(stateID: .hidSystemState)
    let move = CGEvent(mouseEventSource: src, mouseType: .mouseMoved, mouseCursorPosition: pt, mouseButton: .left)!
    let down = CGEvent(mouseEventSource: src, mouseType: .leftMouseDown, mouseCursorPosition: pt, mouseButton: .left)!
    let up = CGEvent(mouseEventSource: src, mouseType: .leftMouseUp, mouseCursorPosition: pt, mouseButton: .left)!
    move.post(tap: .cghidEventTap)
    usleep(30_000)
    down.post(tap: .cghidEventTap)
    usleep(30_000)
    up.post(tap: .cghidEventTap)
    usleep(90_000)
}

func ocrHeaderStrip(winBounds: CGRect) -> String {
    // Capture top-right chat header strip only (fast + avoids sidebar noise)
    let rx = Int(winBounds.origin.x + winBounds.width * 0.32)
    let ry = Int(winBounds.origin.y)
    let rw = max(120, Int(winBounds.width * 0.68))
    let rh = 72
    let tmp = "/tmp/wx-hdr-\(ProcessInfo.processInfo.processIdentifier).png"
    defer { try? FileManager.default.removeItem(atPath: tmp) }
    let proc = Process()
    proc.executableURL = URL(fileURLWithPath: "/usr/sbin/screencapture")
    proc.arguments = ["-x", "-R", "\(rx),\(ry),\(rw),\(rh)", tmp]
    do {
        try proc.run()
        proc.waitUntilExit()
    } catch {
        return ""
    }
    guard proc.terminationStatus == 0,
          let img = NSImage(contentsOfFile: tmp),
          let cgImg = img.cgImage(forProposedRect: nil, context: nil, hints: nil) else {
        return ""
    }
    let req = VNRecognizeTextRequest()
    req.recognitionLanguages = ["zh-Hans", "en-US"]
    req.recognitionLevel = .accurate
    let handler = VNImageRequestHandler(cgImage: cgImg, options: [:])
    do {
        try handler.perform([req])
    } catch {
        return ""
    }
    let lines = (req.results ?? []).compactMap { $0.topCandidates(1).first?.string }
    return lines.joined(separator: " ")
}

func normalizeForMatch(_ s: String) -> String {
    let lowered = s.lowercased()
    let allowed = lowered.unicodeScalars.filter { !CharacterSet.whitespacesAndNewlines.contains($0) }
    return String(String.UnicodeScalarView(allowed))
}

let args = CommandLine.arguments
let mode = args.count > 1 ? args[1] : "probe"
let pid: Int32 = args.count > 2 ? (Int32(args[2]) ?? 0) : 0

let locked = isScreenLocked()
let axOk = AXIsProcessTrusted()
let scOk = CGPreflightScreenCaptureAccess()

if mode == "probe" {
    let hasWin = pid > 0 && findMainWeChatWindow(pid: pid) != nil
    emit(ResultPayload(
        ok: !locked && axOk && pid > 0,
        code: locked ? "screen_locked" : (!axOk ? "accessibility_denied" : (pid <= 0 ? "wechat_not_running" : (hasWin ? "ready" : "window_minimized"))),
        message: locked ? "Mac 当前处于锁屏状态，无法执行桌面端文件粘贴发送" : (hasWin ? "ready" : "window_minimized_or_inactive"),
        pid: pid,
        screen_locked: locked,
        ax_trusted: axOk,
        screen_capture: scOk,
        header_ocr: "",
        header_verified: false
    ))
}

guard mode == "send", args.count >= 6 else {
    emit(ResultPayload(ok: false, code: "bad_args", message: "Usage: send <pid> <search_name> <file_path> <verify_header:0|1> [wechat_app_path]", pid: pid, screen_locked: locked, ax_trusted: axOk, screen_capture: scOk, header_ocr: "", header_verified: false), exitCode: 2)
}

let searchName = args[3]
let filePath = args[4]
let verifyHeader = (args[5] == "1")
let wechatAppPath = args.count >= 7 ? args[6] : "/Applications/WeChat-Chatter.app"

if locked {
    emit(ResultPayload(ok: false, code: "screen_locked", message: "Mac 当前处于锁屏状态，桌面端微信文件粘贴发送需要屏幕解锁后执行", pid: pid, screen_locked: true, ax_trusted: axOk, screen_capture: scOk, header_ocr: "", header_verified: false), exitCode: 3)
}
if !axOk {
    emit(ResultPayload(ok: false, code: "accessibility_denied", message: "缺少 macOS 辅助功能（Accessibility）权限，无法驱动桌面端粘贴发送", pid: pid, screen_locked: false, ax_trusted: false, screen_capture: scOk, header_ocr: "", header_verified: false), exitCode: 4)
}
guard FileManager.default.fileExists(atPath: filePath) else {
    emit(ResultPayload(ok: false, code: "file_not_found", message: "待发送文件不存在: \(filePath)", pid: pid, screen_locked: false, ax_trusted: axOk, screen_capture: scOk, header_ocr: "", header_verified: false), exitCode: 5)
}
guard let runningApp = NSRunningApplication(processIdentifier: pid) else {
    emit(ResultPayload(ok: false, code: "wechat_not_running", message: "WeChat-Chatter 进程未运行", pid: pid, screen_locked: false, ax_trusted: axOk, screen_capture: scOk, header_ocr: "", header_verified: false), exitCode: 6)
}

// Activate WeChat-Chatter; if minimized/no visible window, call `open` on the app bundle
runningApp.activate(options: [.activateAllWindows])
Thread.sleep(forTimeInterval: 0.4)
var winBounds = findMainWeChatWindow(pid: pid)
if winBounds == nil {
    let opener = Process()
    opener.executableURL = URL(fileURLWithPath: "/usr/bin/open")
    opener.arguments = [wechatAppPath]
    try? opener.run()
    opener.waitUntilExit()
    Thread.sleep(forTimeInterval: 0.8)
    runningApp.activate(options: [.activateAllWindows])
    Thread.sleep(forTimeInterval: 0.3)
    winBounds = findMainWeChatWindow(pid: pid)
}
guard let bounds = winBounds else {
    emit(ResultPayload(ok: false, code: "window_not_found", message: "未能唤起 WeChat-Chatter 主窗口", pid: pid, screen_locked: false, ax_trusted: axOk, screen_capture: scOk, header_ocr: "", header_verified: false), exitCode: 7)
}

let pb = NSPasteboard.general
let savedString = pb.string(forType: .string)
defer {
    if let s = savedString {
        pb.clearContents()
        pb.setString(s, forType: .string)
    }
}

// 1. Cmd+F -> clear -> paste target display name -> Return
postKey(3, flags: .maskCommand) // Cmd+F
Thread.sleep(forTimeInterval: 0.35)
postKey(0, flags: .maskCommand) // Cmd+A
postKey(51) // Delete
pb.clearContents()
pb.setString(searchName, forType: .string)
postKey(9, flags: .maskCommand) // Cmd+V
Thread.sleep(forTimeInterval: 0.85)
postKey(36) // Return
Thread.sleep(forTimeInterval: 0.55)

// 2. Vision OCR chat header safety check before pasting file
var headerText = ""
var headerVerified = false
if verifyHeader && scOk {
    headerText = ocrHeaderStrip(winBounds: bounds)
    let normHeader = normalizeForMatch(headerText)
    let normTarget = normalizeForMatch(searchName)
    if !normHeader.isEmpty && !normTarget.isEmpty {
        // Match full name or significant prefix (handles group member count suffix like 项目交流群(12))
        let prefixLen = min(normTarget.count, 4)
        let targetPrefix = String(normTarget.prefix(prefixLen))
        headerVerified = normHeader.contains(normTarget) || (prefixLen >= 3 && normHeader.contains(targetPrefix))
        if !headerVerified {
            emit(ResultPayload(
                ok: false,
                code: "target_mismatch",
                message: "安全拦截：当前打开的微信窗口标题（\(headerText)）与目标会话（\(searchName)）不匹配，已中止发送防误发",
                pid: pid,
                screen_locked: false,
                ax_trusted: axOk,
                screen_capture: scOk,
                header_ocr: headerText,
                header_verified: false
            ), exitCode: 8)
        }
    }
}

// 3. Focus chat composer (bottom-right area), paste file URL, press Return
let inputPt = CGPoint(x: bounds.origin.x + bounds.width * 0.72, y: bounds.origin.y + bounds.height - 70)
clickPoint(inputPt)
Thread.sleep(forTimeInterval: 0.25)

pb.clearContents()
let fileURL = NSURL(fileURLWithPath: filePath)
guard pb.writeObjects([fileURL]) else {
    emit(ResultPayload(ok: false, code: "pasteboard_failed", message: "写入系统剪贴板失败", pid: pid, screen_locked: false, ax_trusted: axOk, screen_capture: scOk, header_ocr: headerText, header_verified: headerVerified), exitCode: 9)
}

postKey(9, flags: .maskCommand) // Cmd+V
Thread.sleep(forTimeInterval: 0.65)
postKey(36) // Return
Thread.sleep(forTimeInterval: 0.85)

emit(ResultPayload(
    ok: true,
    code: "sent",
    message: "已通过 WeChat-Chatter 桌面端完成文件粘贴发送",
    pid: pid,
    screen_locked: false,
    ax_trusted: axOk,
    screen_capture: scOk,
    header_ocr: headerText,
    header_verified: headerVerified
))
"""


class GuiSendError(RuntimeError):
    def __init__(self, message: str, code: str = "gui_send_error", detail: Optional[Dict[str, Any]] = None):
        super().__init__(message)
        self.code = code
        self.detail = detail or {}


def _helper_binary_path() -> Path:
    base = Path.home() / ".wechat-kit" / "bin"
    base.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256(_SWIFT_HELPER_SOURCE.encode("utf-8")).hexdigest()[:12]
    return base / f"wx-gui-send-{digest}"


def ensure_swift_helper() -> Tuple[Optional[Path], Optional[Path]]:
    """编译并缓存 macOS Swift 桌面发送助手（仅源码变动时编译一次），返回 (binary, fallback_swift_file)。"""
    bin_path = _helper_binary_path()
    if bin_path.is_file() and os.access(bin_path, os.X_OK):
        return bin_path, None

    src_path = bin_path.with_suffix(".swift")
    src_path.write_text(_SWIFT_HELPER_SOURCE, encoding="utf-8")
    swiftc = shutil.which("swiftc")
    if swiftc:
        tmp_bin = bin_path.with_suffix(".tmp")
        proc = subprocess.run(
            [swiftc, "-O", "-o", str(tmp_bin), str(src_path)],
            capture_output=True,
            text=True,
            timeout=60,
        )
        if proc.returncode == 0 and tmp_bin.is_file():
            os.chmod(tmp_bin, 0o755)
            os.replace(tmp_bin, bin_path)
            return bin_path, None
    return None, src_path


def _run_helper(args: list[str], timeout: float = 30.0) -> Dict[str, Any]:
    bin_path, src_path = ensure_swift_helper()
    if bin_path is not None:
        cmd = [str(bin_path), *args]
    elif src_path is not None:
        cmd = ["swift", str(src_path), *args]
    else:
        raise GuiSendError("未找到可用的 swift / swiftc 运行环境", code="swift_unavailable")

    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    raw = (proc.stdout or "").strip()
    for line in reversed(raw.splitlines()):
        line = line.strip()
        if line.startswith("{") and line.endswith("}"):
            try:
                return json.loads(line)
            except json.JSONDecodeError:
                pass
    raise GuiSendError(
        f"桌面发送助手返回异常 (rc={proc.returncode}): {(proc.stderr or raw)[:300]}",
        code="helper_parse_error",
    )


def _default_wechat_app() -> str:
    return os.environ.get("WECHAT_KIT_APP") or "/Applications/WeChat-Chatter.app"


def find_wechat_chatter_pid(wechat_app: Optional[str] = None) -> int:
    app_path = os.path.expanduser(wechat_app or _default_wechat_app())
    target = os.path.join(app_path, "Contents", "MacOS", "WeChat")
    res = subprocess.run(["ps", "-axo", "pid=,command="], capture_output=True, text=True)
    for line in res.stdout.splitlines():
        parts = line.strip().split(None, 1)
        if len(parts) == 2 and parts[1] == target:
            try:
                return int(parts[0])
            except ValueError:
                pass
    return 0


def should_use_gui_for_media(wechat_conf_path: str) -> bool:
    """判断当前 OneBot Bridge 是否需要回退桌面粘贴发送。

    - 若版本配置已开启 R3 原生媒体协议（r3MediaSend == "true"），直接走底层无头协议（锁屏可用），返回 False。
    - 仅当处于 R3 模式且未开启 r3MediaSend 时才回退桌面粘贴发送。
    """
    if not wechat_conf_path or not os.path.isfile(wechat_conf_path):
        return True
    try:
        data = json.loads(Path(wechat_conf_path).read_text(encoding="utf-8"))
        if str(data.get("r3MediaSend") or "").strip().lower() == "true":
            return False
        return str(data.get("req2bufSendMode") or "").strip().lower() == "r3"
    except Exception:
        return True


def write_pending_filename_meta(
    wechat_conf_path: str,
    receiver: str,
    local_file_path: str,
) -> Optional[str]:
    """写入原始文件名元数据给 R3 sendappmsg 底层协议补丁，确保接收方看到真实文件名与扩展名。"""
    if not local_file_path or not os.path.isfile(local_file_path):
        return None
    meta_path = ""
    if wechat_conf_path and os.path.isfile(wechat_conf_path):
        try:
            data = json.loads(Path(wechat_conf_path).read_text(encoding="utf-8"))
            meta_path = str(data.get("r3MediaMetaPath") or "").strip()
        except Exception:
            meta_path = ""
    if not meta_path:
        return None

    p = Path(local_file_path)
    ext = p.suffix.lstrip(".").lower()
    payload = {
        "receiver": receiver,
        "name": p.name,
        "ext": ext,
        "size": p.stat().st_size,
        "ts": int(time.time() * 1000),
    }
    try:
        dest = Path(meta_path)
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, dest)
        return str(dest)
    except Exception:
        return None


def _resolve_pending_at_meta_path(wechat_conf_path: str) -> str:
    if wechat_conf_path and os.path.isfile(wechat_conf_path):
        try:
            data = json.loads(Path(wechat_conf_path).read_text(encoding="utf-8"))
            file_meta = str(data.get("r3MediaMetaPath") or "").strip()
            if file_meta:
                return str(Path(file_meta).parent / "pending_at_meta.json")
        except Exception:
            return ""
    return ""


def write_pending_at_meta(
    wechat_conf_path: str,
    receiver: str,
    at_users: list[str],
    names_map: Dict[str, str],
    *,
    content: str = "",
) -> Optional[str]:
    """写入群聊 @ 成员元数据给 R3 newsendmsg 协议补丁，注入 <atuserlist> 并防止正文露出 wxid。"""
    clean_users = [str(u).strip() for u in (at_users or []) if str(u).strip()]
    if not clean_users or not receiver:
        return None
    meta_path = _resolve_pending_at_meta_path(wechat_conf_path)
    if not meta_path:
        return None

    payload = {
        "receiver": receiver,
        "at_users": clean_users,
        "names": {k: v for k, v in (names_map or {}).items() if k and v},
        "content": content,
        "ts": int(time.time() * 1000),
    }
    try:
        dest = Path(meta_path)
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, dest)
        return str(dest)
    except Exception:
        return None


def clear_pending_at_meta(wechat_conf_path: str) -> None:
    """清理上一次残留的群聊 @ 元数据，避免误注入到后续无 @ 的普通群消息。"""
    meta_path = _resolve_pending_at_meta_path(wechat_conf_path)
    if meta_path:
        try:
            os.remove(meta_path)
        except OSError:
            pass


def _resolve_bridge_media_dir(wechat_conf_path: str) -> Optional[Path]:
    if wechat_conf_path and os.path.isfile(wechat_conf_path):
        try:
            data = json.loads(Path(wechat_conf_path).read_text(encoding="utf-8"))
            file_meta = str(data.get("r3MediaMetaPath") or "").strip()
            if file_meta:
                return Path(file_meta).parent
        except Exception:
            return None
    return None


def write_pending_revoke_meta(
    wechat_conf_path: str,
    *,
    from_user: str,
    to_user: str,
    svr_new_msg_id: str,
    client_msg_id: str = "",
    create_time: int = 0,
    ts_ms: int = 0,
) -> Optional[Tuple[str, int]]:
    """写入撤回消息元数据给 R3 revokemsg 底层协议补丁。"""
    media_dir = _resolve_bridge_media_dir(wechat_conf_path)
    if media_dir is None:
        return None
    ts_val = int(ts_ms or int(time.time() * 1000))
    payload = {
        "from_user": str(from_user or "").strip(),
        "to_user": str(to_user or "").strip(),
        "svr_new_msg_id": str(svr_new_msg_id or "").strip(),
        "client_msg_id": str(client_msg_id or f"{ts_val}"),
        "new_client_msg_id": int(ts_val % 1_000_000_000),
        "create_time": int(create_time or int(time.time())),
        "ts": ts_val,
    }
    try:
        media_dir.mkdir(parents=True, exist_ok=True)
        dest = media_dir / "pending_revoke_meta.json"
        tmp = dest.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, dest)
        return str(dest), ts_val
    except Exception:
        return None


def read_last_revoke_result(wechat_conf_path: str, *, after_ts_ms: int = 0, timeout_secs: float = 5.0) -> Optional[Dict[str, Any]]:
    media_dir = _resolve_bridge_media_dir(wechat_conf_path)
    if media_dir is None:
        return None
    res_path = media_dir / "last_revoke_result.json"
    deadline = time.time() + max(0.5, timeout_secs)
    while time.time() < deadline:
        if res_path.is_file():
            try:
                data = json.loads(res_path.read_text(encoding="utf-8"))
                if int(data.get("ts") or 0) >= int(after_ts_ms):
                    return data
            except Exception:
                pass
        time.sleep(0.25)
    return None


def probe_gui_send_status(wechat_app: Optional[str] = None) -> Dict[str, Any]:
    app_path = os.path.expanduser(wechat_app or _default_wechat_app())
    pid = find_wechat_chatter_pid(app_path)
    return _run_helper(["probe", str(pid)], timeout=15.0)


def materialize_media_source(source: str, *, default_name: str = "attachment.bin") -> Tuple[str, Optional[Path]]:
    """把本地路径、file://、base64:// 或 http(s):// 规范化为本地绝对文件路径，返回 (abs_path, cleanup_dir)。"""
    raw = str(source or "").strip()
    if not raw:
        raise GuiSendError("文件路径不能为空", code="empty_source")

    if raw.startswith("file://"):
        parsed = urllib.parse.urlparse(raw)
        local_path = urllib.request.url2pathname(parsed.path)
        if not os.path.isfile(local_path):
            raise GuiSendError(f"本地文件不存在: {local_path}", code="file_not_found")
        return os.path.abspath(local_path), None

    if raw.startswith(("http://", "https://")):
        tmp_dir = Path(tempfile.mkdtemp(prefix="wx-send-url-"))
        parsed = urllib.parse.urlparse(raw)
        fname = os.path.basename(urllib.parse.unquote(parsed.path)) or default_name
        dest = tmp_dir / fname
        try:
            with urllib.request.urlopen(raw, timeout=30.0) as resp:
                dest.write_bytes(resp.read())
        except Exception as exc:
            shutil.rmtree(tmp_dir, ignore_errors=True)
            raise GuiSendError(f"下载远程文件失败: {exc}", code="download_failed") from exc
        return str(dest), tmp_dir

    if raw.startswith("base64://"):
        tmp_dir = Path(tempfile.mkdtemp(prefix="wx-send-b64-"))
        dest = tmp_dir / default_name
        try:
            dest.write_bytes(base64.b64decode(raw[len("base64://") :]))
        except Exception as exc:
            shutil.rmtree(tmp_dir, ignore_errors=True)
            raise GuiSendError(f"解码 base64 文件失败: {exc}", code="base64_decode_failed") from exc
        return str(dest), tmp_dir

    abs_path = os.path.abspath(os.path.expanduser(raw))
    if not os.path.isfile(abs_path):
        raise GuiSendError(f"本地文件不存在: {abs_path}", code="file_not_found")
    return abs_path, None


def _inbox_max_id(inbox_db: Path) -> int:
    try:
        if not inbox_db.is_file():
            return 0
        con = sqlite3.connect(f"file:{inbox_db}?mode=ro", uri=True, timeout=2.0)
        try:
            row = con.execute("SELECT COALESCE(MAX(id), 0) FROM inbox_events").fetchone()
            return int(row[0]) if row else 0
        finally:
            con.close()
    except Exception:
        return 0


def _wait_delivery_in_inbox(inbox_db: Path, target_id: str, after_id: int, timeout_secs: float = 4.0) -> Optional[Dict[str, Any]]:
    try:
        if not target_id or not inbox_db.is_file():
            return None
    except OSError:
        return None
    deadline = time.time() + max(0.5, timeout_secs)
    while time.time() < deadline:
        try:
            con = sqlite3.connect(f"file:{inbox_db}?mode=ro", uri=True, timeout=2.0)
            con.row_factory = sqlite3.Row
            try:
                row = con.execute(
                    """
                    SELECT id, message_id, msg_type, content, local_time
                    FROM inbox_events
                    WHERE id > ? AND chat_id = ? AND is_self = 1
                    ORDER BY id DESC LIMIT 1
                    """,
                    (after_id, target_id),
                ).fetchone()
                if row:
                    return dict(row)
            finally:
                con.close()
        except Exception:
            pass
        time.sleep(0.35)
    return None


def send_wechat_media_gui(
    target_id: str,
    search_name: str,
    source: str,
    *,
    wechat_app: Optional[str] = None,
    verify_header: bool = True,
    inbox_db: Path = DEFAULT_INBOX_DB,
) -> Dict[str, Any]:
    """通过 macOS WeChat-Chatter 桌面端剪贴板粘贴发送任意本地文件/图片/视频。"""
    app_path = os.path.expanduser(wechat_app or _default_wechat_app())
    abs_path, cleanup_dir = materialize_media_source(source)
    try:
        pid = find_wechat_chatter_pid(app_path)
        if pid <= 0:
            raise GuiSendError("WeChat-Chatter 进程未运行，请先启动并登录微信", code="wechat_not_running")

        before_id = _inbox_max_id(inbox_db)
        res = _run_helper(
            ["send", str(pid), search_name, abs_path, "1" if verify_header else "0", app_path],
            timeout=30.0,
        )
        if not res.get("ok"):
            raise GuiSendError(
                str(res.get("message") or "桌面端文件发送失败"),
                code=str(res.get("code") or "gui_send_failed"),
                detail=res,
            )

        delivered = _wait_delivery_in_inbox(inbox_db, target_id, before_id, timeout_secs=3.5)
        fname = os.path.basename(abs_path)
        record_ai_sent(
            target_id,
            delivered["content"] if delivered else f"[文件: {fname}]",
            message_id=str(delivered["message_id"]) if delivered else "",
            only_if_initialized=True,
        )
        return {
            "ok": True,
            "channel": "gui_paste",
            "target_id": target_id,
            "search_name": search_name,
            "file_name": fname,
            "file_path": abs_path,
            "file_size": os.path.getsize(abs_path),
            "header_verified": bool(res.get("header_verified")),
            "header_ocr": str(res.get("header_ocr") or ""),
            "delivery_verified": delivered is not None,
            "inbox_event_id": int(delivered["id"]) if delivered else None,
            "message_id": str(delivered["message_id"]) if delivered else "",
        }
    finally:
        if cleanup_dir is not None:
            shutil.rmtree(cleanup_dir, ignore_errors=True)

// Проверочный клиент Accessibility: только переданный PID, без полей ввода и документов.
import AppKit
import ApplicationServices
import Foundation

func fail(_ message: String) -> Never {
    FileHandle.standardError.write(Data((message + "\n").utf8))
    exit(1)
}
guard CommandLine.arguments.count >= 3,
      let pid = Int32(CommandLine.arguments[1]), pid > 0,
      let app = NSRunningApplication(processIdentifier: pid), !app.isTerminated else {
    fail("OWN_PROCESS_NOT_FOUND")
}
let action = CommandLine.arguments[2]
let wanted = CommandLine.arguments.count > 3 ? CommandLine.arguments[3] : ""
guard ["inspect", "click"].contains(action) else { fail("UNKNOWN_ACTION") }
guard AXIsProcessTrusted() else { fail("AX_NOT_TRUSTED") }
app.activate(options: [.activateIgnoringOtherApps])
let root = AXUIElementCreateApplication(pid)
AXUIElementSetMessagingTimeout(root, 2)
func attr(_ node: AXUIElement, _ name: String) -> CFTypeRef? {
    var result: CFTypeRef?
    guard AXUIElementCopyAttributeValue(node, name as CFString, &result) == .success else { return nil }
    return result
}
func frame(_ node: AXUIElement) -> [String: Double] {
    var point = CGPoint.zero
    var size = CGSize.zero
    guard let p = attr(node, "AXPosition"), CFGetTypeID(p) == AXValueGetTypeID(),
          let s = attr(node, "AXSize"), CFGetTypeID(s) == AXValueGetTypeID(),
          AXValueGetValue(p as! AXValue, .cgPoint, &point),
          AXValueGetValue(s as! AXValue, .cgSize, &size) else { return [:] }
    return ["x": point.x, "y": point.y, "width": size.width, "height": size.height]
}
let windows = attr(root, "AXWindows") as? [AXUIElement] ?? []
guard !windows.isEmpty else { fail("OWN_WINDOW_NOT_FOUND") }
let excluded: Set<String> = ["AXTextField", "AXTextArea", "AXSecureTextField", "AXDocument"]
let controls: Set<String> = ["AXButton", "AXRadioButton", "AXCheckBox", "AXLink", "AXMenuItem"]
var names = [[String: Any]]()
var found = [AXUIElement]()
var bars = [[String: Double]]()
var count = 0
var structure = [[String: Any]]()
var visited = [AXUIElement]()
// WebKit отдаёт AX-детей окна через отдельный системный WebContent-процесс.
// До них доходим только от AXWindows точного PID; чужие корни не открываем.
var webProcesses = [pid_t: String]()
func ownedProcess(_ actual: pid_t) -> Bool {
    if actual == pid { return true }
    if webProcesses[actual] != nil { return true }
    guard let running = NSRunningApplication(processIdentifier: actual),
          let executable = running.executableURL?.resolvingSymlinksInPath().path,
          (executable.hasPrefix("/System/Library/Frameworks/WebKit.framework/") ||
           executable.hasPrefix("/System/Volumes/Preboot/Cryptexes/OS/System/Library/Frameworks/WebKit.framework/")),
          executable.hasSuffix("/com.apple.WebKit.WebContent.xpc/Contents/MacOS/com.apple.WebKit.WebContent") else { return false }
    webProcesses[actual] = executable
    return true
}
let started = ProcessInfo.processInfo.systemUptime
func walk(_ node: AXUIElement, _ depth: Int) {
    if visited.contains(where: { CFEqual($0, node) }) { return }
    visited.append(node)
    count += 1
    guard count <= 7000, depth <= 35,
          ProcessInfo.processInfo.systemUptime - started < 15 else { fail("AX_SCAN_LIMIT") }
    var actual: pid_t = 0
    guard AXUIElementGetPid(node, &actual) == .success else { return }
    let role = attr(node, "AXRole") as? String ?? "unknown"
    structure.append(["role": role, "pid": actual, "depth": depth,
        "executable": actual == pid ? "owned app" : (NSRunningApplication(processIdentifier: actual)?.executableURL?.resolvingSymlinksInPath().path ?? "unknown")])
    guard ownedProcess(actual), !excluded.contains(role) else { return }
    if controls.contains(role) {
        let labels = [attr(node, "AXTitle") as? String, attr(node, "AXDescription") as? String]
            .compactMap { $0 }.filter { !$0.isEmpty }
        names.append(["role": role, "labels": labels, "frame": frame(node)])
        if labels.contains(wanted) { found.append(node) }
    }
    if role == "AXScrollBar" { bars.append(frame(node)) }
    for key in ["AXChildren", "AXSheets"] {
        for child in attr(node, key) as? [AXUIElement] ?? [] { walk(child, depth + 1) }
    }
}
for window in windows { walk(window, 0) }
// NSAlert может отсутствовать в AXWindows, но быть focused/main-окном того же приложения.
var additionalWindows = [String]()
for key in ["AXFocusedWindow", "AXMainWindow", "AXFocusedUIElement"] {
    if let value = attr(root, key), CFGetTypeID(value) == AXUIElementGetTypeID() {
        let node = value as! AXUIElement
        var actual: pid_t = 0
        if AXUIElementGetPid(node, &actual) == .success && actual == pid {
            additionalWindows.append(key)
            walk(node, 0)
        }
    }
}
for node in attr(root, "AXChildren") as? [AXUIElement] ?? [] {
    let role = attr(node, "AXRole") as? String ?? ""
    if ["AXWindow", "AXDialog", "AXSheet"].contains(role) { walk(node, 0) }
}
if action == "click" {
    guard found.count == 1 else { fail("OWN_CONTROL_MATCHES_\(found.count)_\(wanted)") }
    let result = AXUIElementPerformAction(found[0], kAXPressAction as CFString)
    guard result == .success else { fail("OWN_PRESS_FAILED_\(result.rawValue)_\(wanted)") }
}
let result: [String: Any] = ["windows": windows.count, "window_frames": windows.map { frame($0) },
    "controls": names, "scrollbars": bars, "nodes": count,
    "structure": structure, "web_content_pids": webProcesses.keys.sorted(),
    "elapsed_seconds": ProcessInfo.processInfo.systemUptime - started,
    "clicked": action == "click" ? wanted as Any : NSNull()]
let data = try JSONSerialization.data(withJSONObject: result, options: [.sortedKeys])
FileHandle.standardOutput.write(data)

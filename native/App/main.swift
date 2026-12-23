import AVFoundation
import Cocoa
import Darwin
import WebKit

final class KotoNoteAppDelegate: NSObject, NSApplicationDelegate, WKScriptMessageHandler, WKNavigationDelegate {
    private var window: NSWindow!
    private var webView: WKWebView!
    private var statusItem: NSStatusItem!
    private var statusMenuLabel: NSMenuItem!
    private var pinMenuItem: NSMenuItem!
    private var backendProcess: Process?
    private var backendPort: UInt16 = 0
    private var authToken: String = ""
    private var isAlwaysOnTop = false
    private var currentSessionPath: String?
    private var sleepAssertion: NSObjectProtocol?

    func applicationDidFinishLaunching(_ notification: Notification) {
        NSApp.setActivationPolicy(.regular)
        sleepAssertion = ProcessInfo.processInfo.beginActivity(
            options: [.userInitiated, .idleSystemSleepDisabled],
            reason: "KotoNote live Japanese lecture transcription"
        )
        setupMainMenu()
        setupStatusBar()
        setupWindow()
        requestMicPermissionIfNeeded()
        startBackendAndLoadUI()
    }

    func applicationShouldHandleReopen(_ sender: NSApplication, hasVisibleWindows flag: Bool) -> Bool {
        if !flag {
            window.makeKeyAndOrderFront(nil)
        }
        NSApp.activate(ignoringOtherApps: true)
        return true
    }

    func applicationWillTerminate(_ notification: Notification) {
        shutdownBackend()
    }

    // MARK: - Main Menu (Enables Cmd+C/V/X/A/Z/Q inside WKWebView)

    private func setupMainMenu() {
        let mainMenu = NSMenu()

        // App menu
        let appItem = NSMenuItem()
        let appMenu = NSMenu(title: "KotoNote")
        appMenu.addItem(withTitle: "关于 KotoNote", action: #selector(NSApplication.orderFrontStandardAboutPanel(_:)), keyEquivalent: "")
        appMenu.addItem(NSMenuItem.separator())
        appMenu.addItem(withTitle: "隐藏 KotoNote", action: #selector(NSApplication.hide(_:)), keyEquivalent: "h")
        appMenu.addItem(withTitle: "退出 KotoNote", action: #selector(NSApplication.terminate(_:)), keyEquivalent: "q")
        appItem.submenu = appMenu
        mainMenu.addItem(appItem)

        // Edit menu
        let editItem = NSMenuItem()
        let editMenu = NSMenu(title: "编辑")
        editMenu.addItem(withTitle: "撤销", action: Selector(("undo:")), keyEquivalent: "z")
        editMenu.addItem(withTitle: "重做", action: Selector(("redo:")), keyEquivalent: "Z")
        editMenu.addItem(NSMenuItem.separator())
        editMenu.addItem(withTitle: "剪切", action: #selector(NSText.cut(_:)), keyEquivalent: "x")
        editMenu.addItem(withTitle: "拷贝", action: #selector(NSText.copy(_:)), keyEquivalent: "c")
        editMenu.addItem(withTitle: "粘贴", action: #selector(NSText.paste(_:)), keyEquivalent: "v")
        editMenu.addItem(withTitle: "全选", action: #selector(NSText.selectAll(_:)), keyEquivalent: "a")
        editItem.submenu = editMenu
        mainMenu.addItem(editItem)

        // Window menu
        let winItem = NSMenuItem()
        let winMenu = NSMenu(title: "窗口")
        winMenu.addItem(withTitle: "最小化", action: #selector(NSWindow.performMiniaturize(_:)), keyEquivalent: "m")
        winMenu.addItem(withTitle: "关闭窗口", action: #selector(NSWindow.performClose(_:)), keyEquivalent: "w")
        winMenu.addItem(withTitle: "切换窗口置顶", action: #selector(toggleAlwaysOnTop), keyEquivalent: "t")
        winItem.submenu = winMenu
        mainMenu.addItem(winItem)

        NSApp.mainMenu = mainMenu
    }

    // MARK: - Menu Bar Status Item

    private func setupStatusBar() {
        statusItem = NSStatusBar.system.statusItem(withLength: NSStatusItem.variableLength)
        statusItem.button?.title = "言 KotoNote"

        let menu = NSMenu()
        statusMenuLabel = NSMenuItem(title: "状态：准备就绪", action: nil, keyEquivalent: "")
        statusMenuLabel.isEnabled = false
        menu.addItem(statusMenuLabel)
        menu.addItem(NSMenuItem.separator())
        menu.addItem(withTitle: "显示 KotoNote 主窗口", action: #selector(showMainWindow), keyEquivalent: "")
        pinMenuItem = NSMenuItem(title: "窗口置顶", action: #selector(toggleAlwaysOnTop), keyEquivalent: "")
        menu.addItem(pinMenuItem)
        menu.addItem(withTitle: "在 Finder 中打开课程目录", action: #selector(openDataFolder), keyEquivalent: "")
        menu.addItem(NSMenuItem.separator())
        menu.addItem(withTitle: "退出 KotoNote", action: #selector(NSApplication.terminate(_:)), keyEquivalent: "q")
        statusItem.menu = menu
    }

    @objc private func showMainWindow() {
        window.makeKeyAndOrderFront(nil)
        NSApp.activate(ignoringOtherApps: true)
    }

    @objc private func toggleAlwaysOnTop() {
        setAlwaysOnTop(!isAlwaysOnTop)
    }

    private func setAlwaysOnTop(_ enabled: Bool) {
        isAlwaysOnTop = enabled
        window.level = enabled ? .floating : .normal
        pinMenuItem.state = enabled ? .on : .off
    }

    @objc private func openDataFolder() {
        let path = currentSessionPath ?? (NSHomeDirectory() + "/Library/Application Support/KotoNote/sessions")
        try? FileManager.default.createDirectory(atPath: path, withIntermediateDirectories: true)
        NSWorkspace.shared.open(URL(fileURLWithPath: path))
    }

    // MARK: - Main Window & WKWebView

    private func setupWindow() {
        let rect = NSRect(x: 0, y: 0, width: 1260, height: 820)
        window = NSWindow(
            contentRect: rect,
            styleMask: [.titled, .closable, .miniaturizable, .resizable],
            backing: .buffered,
            defer: false
        )
        window.title = "KotoNote · 日语课实时转写与 AI 学习助手"
        window.minSize = NSSize(width: 860, height: 580)
        window.center()
        window.isReleasedWhenClosed = false

        let config = WKWebViewConfiguration()
        config.userContentController.add(self, name: "kotonoteNative")
        config.preferences.setValue(true, forKey: "developerExtrasEnabled")
        if #available(macOS 14.0, *) {
            config.defaultWebpagePreferences.allowsContentJavaScript = true
        }

        webView = WKWebView(frame: window.contentView!.bounds, configuration: config)
        webView.autoresizingMask = [.width, .height]
        webView.navigationDelegate = self

        // Clean native splash HTML while local backend spins up
        let splash = """
        <!doctype html><html><head><meta charset="utf-8"><style>
        body{margin:0;height:100vh;display:flex;align-items:center;justify-content:center;
        font-family:-apple-system,"Hiragino Sans","PingFang SC",sans-serif;
        background:#f6f4ef;color:#1f2328;}
        @media(prefers-color-scheme:dark){body{background:#16181a;color:#eceef0;}}
        .box{text-align:center}.t{font-size:20px;font-weight:700;color:#2c5f4f;margin-bottom:8px}
        .s{font-size:13px;opacity:.75}
        </style></head><body><div class="box"><div class="t">KotoNote</div>
        <div class="s">正在启动本机转写与学习助手服务…</div></div></body></html>
        """
        webView.loadHTMLString(splash, baseURL: nil)

        window.contentView = webView
        window.makeKeyAndOrderFront(nil)
        NSApp.activate(ignoringOtherApps: true)
    }

    private func requestMicPermissionIfNeeded() {
        if AVCaptureDevice.authorizationStatus(for: .audio) == .notDetermined {
            AVCaptureDevice.requestAccess(for: .audio) { _ in }
        }
    }

    // MARK: - Local Backend Sidecar Management

    private func findFreePort() -> UInt16 {
        let sock = socket(AF_INET, SOCK_STREAM, 0)
        guard sock >= 0 else { return 18765 }
        defer { close(sock) }
        var addr = sockaddr_in()
        addr.sin_len = UInt8(MemoryLayout<sockaddr_in>.size)
        addr.sin_family = sa_family_t(AF_INET)
        addr.sin_addr.s_addr = inet_addr("127.0.0.1")
        addr.sin_port = 0
        let bound = withUnsafePointer(to: &addr) {
            $0.withMemoryRebound(to: sockaddr.self, capacity: 1) {
                Darwin.bind(sock, $0, socklen_t(MemoryLayout<sockaddr_in>.size))
            }
        }
        guard bound == 0 else { return 18765 }
        var len = socklen_t(MemoryLayout<sockaddr_in>.size)
        let ok = withUnsafeMutablePointer(to: &addr) {
            $0.withMemoryRebound(to: sockaddr.self, capacity: 1) {
                getsockname(sock, $0, &len)
            }
        }
        return ok == 0 ? UInt16(bigEndian: addr.sin_port) : 18765
    }

    private func randomToken() -> String {
        var bytes = [UInt8](repeating: 0, count: 24)
        _ = SecRandomCopyBytes(kSecRandomDefault, bytes.count, &bytes)
        return bytes.map { String(format: "%02x", $0) }.joined()
    }

    private func resolveProjectRoot() -> String {
        if let envRoot = ProcessInfo.processInfo.environment["KOTONOTE_ROOT"], !envRoot.isEmpty {
            return envRoot
        }
        // Check Info.plist KotoNoteRootPath or Bundle Resources
        if let plistRoot = Bundle.main.object(forInfoDictionaryKey: "KotoNoteRootPath") as? String,
           FileManager.default.fileExists(atPath: plistRoot + "/backend") {
            return plistRoot
        }
        let bundleRes = Bundle.main.resourcePath ?? ""
        if FileManager.default.fileExists(atPath: bundleRes + "/backend") {
            return bundleRes
        }
        // Fallback to parent of build/KotoNote.app
        let appURL = Bundle.main.bundleURL
        let parent = appURL.deletingLastPathComponent().deletingLastPathComponent().path
        if FileManager.default.fileExists(atPath: parent + "/backend") {
            return parent
        }
        return "/Users/yukio/.gemini/antigravity/scratch/kotonote"
    }

    private func startBackendAndLoadUI() {
        let root = resolveProjectRoot()
        let pythonPath = root + "/backend/.venv/bin/python"
        let backendDir = root + "/backend"
        let frontendDir = root + "/frontend"

        // Helpers inside .app/Contents/Helpers or build/
        let helperInBundle = Bundle.main.bundlePath + "/Contents/Helpers/kotonote-recorder"
        let recorderBin = FileManager.default.fileExists(atPath: helperInBundle)
            ? helperInBundle
            : (root + "/build/kotonote-recorder")
        let ocrInBundle = Bundle.main.bundlePath + "/Contents/Helpers/kotonote-ocr"
        let ocrBin = FileManager.default.fileExists(atPath: ocrInBundle)
            ? ocrInBundle
            : (root + "/build/kotonote-ocr")
        let qrInBundle = Bundle.main.bundlePath + "/Contents/Helpers/kotonote-qr"
        let qrBin = FileManager.default.fileExists(atPath: qrInBundle)
            ? qrInBundle
            : (root + "/build/kotonote-qr")
        let furiganaInBundle = Bundle.main.bundlePath + "/Contents/Helpers/kotonote-furigana"
        let furiganaBin = FileManager.default.fileExists(atPath: furiganaInBundle)
            ? furiganaInBundle
            : (root + "/build/kotonote-furigana")

        guard FileManager.default.fileExists(atPath: pythonPath) else {
            showFatalHTML("找不到本机 Python 环境：\(pythonPath)")
            return
        }

        backendPort = findFreePort()
        authToken = randomToken()

        let proc = Process()
        proc.executableURL = URL(fileURLWithPath: pythonPath)
        proc.currentDirectoryURL = URL(fileURLWithPath: backendDir)
        // Bind 0.0.0.0 so iPad LAN collaboration can be toggled live without restarting recording;
        // FastAPI middleware strictly blocks non-loopback requests unless LAN toggle is explicitly ON + valid token.
        proc.arguments = [
            "-m", "uvicorn", "app.server:app",
            "--host", "0.0.0.0",
            "--port", "\(backendPort)",
            "--log-level", "warning",
        ]
        var env = ProcessInfo.processInfo.environment
        env["KOTONOTE_TOKEN"] = authToken
        env["KOTONOTE_PORT"] = "\(backendPort)"
        env["KOTONOTE_RECORDER_BIN"] = recorderBin
        env["KOTONOTE_OCR_BIN"] = ocrBin
        env["KOTONOTE_QR_BIN"] = qrBin
        env["KOTONOTE_FURIGANA_BIN"] = furiganaBin
        env["KOTONOTE_FRONTEND_DIR"] = frontendDir
        env["PYTHONUNBUFFERED"] = "1"
        // Never route local loopback traffic through system proxy (e.g. Clash Verge)
        env["NO_PROXY"] = "127.0.0.1,localhost,::1"
        env["no_proxy"] = "127.0.0.1,localhost,::1"
        // Ensure /Users/yukio/bin and ~/.local/bin are visible for codex / helpers
        let existingPath = env["PATH"] ?? "/usr/bin:/bin:/usr/sbin:/sbin"
        env["PATH"] = "\(NSHomeDirectory())/bin:\(NSHomeDirectory())/.local/bin:/opt/homebrew/bin:\(existingPath)"
        proc.environment = env

        let logDir = NSHomeDirectory() + "/Library/Logs/KotoNote"
        try? FileManager.default.createDirectory(atPath: logDir, withIntermediateDirectories: true)
        let logFile = logDir + "/backend.log"
        FileManager.default.createFile(atPath: logFile, contents: nil)
        if let fh = FileHandle(forWritingAtPath: logFile) {
            fh.seekToEndOfFile()
            proc.standardOutput = fh
            proc.standardError = fh
        }

        do {
            try proc.run()
            backendProcess = proc
        } catch {
            showFatalHTML("无法启动本机后台服务：\(error.localizedDescription)")
            return
        }

        pollHealthAndOpen(attempt: 0)
    }

    private func pollHealthAndOpen(attempt: Int) {
        if attempt > 60 {
            showFatalHTML("本机后台服务启动超时，请查看 ~/Library/Logs/KotoNote/backend.log")
            return
        }
        guard let url = URL(string: "http://127.0.0.1:\(backendPort)/api/health") else { return }
        var req = URLRequest(url: url)
        req.timeoutInterval = 1.0
        URLSession.shared.dataTask(with: req) { [weak self] _, resp, _ in
            guard let self else { return }
            if let http = resp as? HTTPURLResponse, http.statusCode == 200 {
                DispatchQueue.main.async {
                    let pageURL = URL(string: "http://127.0.0.1:\(self.backendPort)/?token=\(self.authToken)")!
                    self.webView.load(URLRequest(url: pageURL))
                }
            } else {
                DispatchQueue.main.asyncAfter(deadline: .now() + 0.25) {
                    self.pollHealthAndOpen(attempt: attempt + 1)
                }
            }
        }.resume()
    }

    private func showFatalHTML(_ msg: String) {
        DispatchQueue.main.async {
            let escaped = msg.replacingOccurrences(of: "<", with: "&lt;")
            self.webView.loadHTMLString(
                "<html><body style='font-family:-apple-system;padding:40px'><h3>启动失败</h3><p>\(escaped)</p></body></html>",
                baseURL: nil
            )
        }
    }

    private func shutdownBackend() {
        guard backendPort > 0 else { return }
        if let url = URL(string: "http://127.0.0.1:\(backendPort)/api/shutdown") {
            var req = URLRequest(url: url)
            req.httpMethod = "POST"
            req.setValue(authToken, forHTTPHeaderField: "X-KotoNote-Token")
            req.timeoutInterval = 2.0
            let sem = DispatchSemaphore(value: 0)
            URLSession.shared.dataTask(with: req) { _, _, _ in sem.signal() }.resume()
            _ = sem.wait(timeout: .now() + 2.5)
        }
        if let proc = backendProcess, proc.isRunning {
            proc.terminate()
        }
        backendProcess = nil
    }

    // MARK: - WKWebView White-Screen Auto Recovery

    func webViewWebContentProcessDidTerminate(_ webView: WKWebView) {
        DispatchQueue.main.asyncAfter(deadline: .now() + 0.3) { [weak self] in
            guard let self, self.backendPort > 0 else { return }
            let pageURL = URL(string: "http://127.0.0.1:\(self.backendPort)/?token=\(self.authToken)")!
            webView.load(URLRequest(url: pageURL))
        }
    }

    // MARK: - JS Bridge (kotonoteNative)

    func userContentController(_ userContentController: WKUserContentController, didReceive message: WKScriptMessage) {
        guard let body = message.body as? [String: Any],
              let type = body["type"] as? String else { return }

        switch type {
        case "setAlwaysOnTop":
            let enabled = (body["enabled"] as? Bool) ?? false
            setAlwaysOnTop(enabled)

        case "openInFinder":
            if let path = body["path"] as? String, !path.isEmpty {
                currentSessionPath = path
                NSWorkspace.shared.open(URL(fileURLWithPath: path))
            } else {
                openDataFolder()
            }

        case "saveMarkdown":
            let filename = (body["filename"] as? String) ?? "日语课堂笔记.md"
            let content = (body["content"] as? String) ?? ""
            let panel = NSSavePanel()
            panel.nameFieldStringValue = filename
            panel.allowedContentTypes = [.plainText]
            panel.beginSheetModal(for: window) { resp in
                if resp == .OK, let url = panel.url {
                    try? content.write(to: url, atomically: true, encoding: .utf8)
                }
            }

        case "menuStatus":
            let rec = (body["recording"] as? Bool) ?? false
            let timer = (body["timer"] as? String) ?? "00:00:00"
            let lag = (body["lag"] as? String) ?? "0.0"
            let asrLabel = (body["asrLabel"] as? String) ?? ""
            if rec {
                statusItem.button?.title = "● \(timer)"
                statusMenuLabel.title = "录课中 \(timer) · \(asrLabel)（落后 \(lag)s）"
            } else {
                statusItem.button?.title = "言 KotoNote"
                statusMenuLabel.title = "待机 · \(asrLabel)"
            }

        default:
            break
        }
    }
}

let app = NSApplication.shared
let delegate = KotoNoteAppDelegate()
app.delegate = delegate
app.run()

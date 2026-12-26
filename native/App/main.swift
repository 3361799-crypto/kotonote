import AVFoundation
import Cocoa
import Darwin
import UserNotifications
import WebKit

final class KotoNoteAppDelegate: NSObject, NSApplicationDelegate, WKScriptMessageHandler, WKNavigationDelegate, WKUIDelegate {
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

    private var isQuitting = false
    private var pageLoaded = false
    private var restartFailures = 0
    private var healthTimer: Timer?
    private var lastHealthy = ProcessInfo.processInfo.systemUptime
    private var recorderProblem = ""
    private var askedForNotifications = false

    /// Talks to this Mac only, so a system proxy (e.g. Clash Verge) must never be involved.
    private let loopback: URLSession = {
        let config = URLSessionConfiguration.ephemeral
        config.connectionProxyDictionary = [:]
        return URLSession(configuration: config)
    }()

    private let supportDir = ProcessInfo.processInfo.environment["KOTONOTE_SUPPORT_DIR"]
        ?? NSHomeDirectory() + "/Library/Application Support/KotoNote"
    /// Exists exactly while a class is being recorded, whichever process is alive.
    private var recordingFile: String { supportDir + "/runtime/recording.json" }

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

    func applicationShouldTerminate(_ sender: NSApplication) -> NSApplication.TerminateReply {
        if isQuitting { return .terminateLater }
        if FileManager.default.fileExists(atPath: recordingFile) {
            showMainWindow()
            let alert = NSAlert()
            alert.alertStyle = .warning
            alert.messageText = "正在录课，确定要退出吗？"
            alert.informativeText = "退出会结束本节课的录音。已录内容会保存，尚未转写的部分会在下次打开时补齐。"
            alert.addButton(withTitle: "继续录课")
            alert.addButton(withTitle: "结束录音并退出")
            if alert.runModal() != .alertSecondButtonReturn { return .terminateCancel }
        }
        isQuitting = true
        healthTimer?.invalidate()
        statusItem.button?.title = "正在保存…"
        DispatchQueue.global(qos: .userInitiated).async {
            self.shutdownBackend()
            DispatchQueue.main.async { sender.reply(toApplicationShouldTerminate: true) }
        }
        return .terminateLater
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
        winMenu.addItem(NSMenuItem.separator())
        winMenu.addItem(withTitle: "打开 Open DeepTutor", action: #selector(openDeepTutorApp), keyEquivalent: "d")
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
        menu.addItem(withTitle: "🎓 打开 Open DeepTutor", action: #selector(openDeepTutorApp), keyEquivalent: "")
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

    @objc private func openDeepTutorApp() {
        let appPath = "/Applications/Open DeepTutor.app"
        if FileManager.default.fileExists(atPath: appPath) {
            let url = URL(fileURLWithPath: appPath)
            let cfg = NSWorkspace.OpenConfiguration()
            cfg.activates = true
            NSWorkspace.shared.openApplication(at: url, configuration: cfg) { _, _ in }
        } else if let webURL = URL(string: "http://127.0.0.1:18802") {
            NSWorkspace.shared.open(webURL)
        }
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
        webView.uiDelegate = self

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
        return Bundle.main.bundleURL.deletingLastPathComponent().deletingLastPathComponent().path
    }

    private func startBackendAndLoadUI() {
        backendPort = findFreePort()
        authToken = randomToken()
        rotateLogs()
        launchBackend()
        pollHealthAndOpen(attempt: 0)
        healthTimer = Timer.scheduledTimer(withTimeInterval: 2, repeats: true) { [weak self] _ in self?.checkHealth() }
    }

    private var logFile: String {
        (ProcessInfo.processInfo.environment["KOTONOTE_LOG_DIR"] ?? NSHomeDirectory() + "/Library/Logs/KotoNote") + "/backend.log"
    }

    /// Keep the logs of the last five launches: they are the only evidence after a crash.
    private func rotateLogs() {
        let fm = FileManager.default
        let dir = (logFile as NSString).deletingLastPathComponent
        try? fm.createDirectory(atPath: dir, withIntermediateDirectories: true)
        let size = (try? fm.attributesOfItem(atPath: logFile))?[.size] as? NSNumber
        guard (size?.intValue ?? 0) > 0 else { return }
        try? fm.removeItem(atPath: "\(dir)/backend.5.log")
        for i in stride(from: 4, through: 1, by: -1) {
            try? fm.moveItem(atPath: "\(dir)/backend.\(i).log", toPath: "\(dir)/backend.\(i + 1).log")
        }
        try? fm.moveItem(atPath: logFile, toPath: "\(dir)/backend.1.log")
    }

    private func launchBackend() {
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
            "--timeout-graceful-shutdown", "5",
        ]
        var env = ProcessInfo.processInfo.environment
        env["KOTONOTE_TOKEN"] = authToken
        env["KOTONOTE_PORT"] = "\(backendPort)"
        env["KOTONOTE_PARENT_PID"] = "\(ProcessInfo.processInfo.processIdentifier)"
        env["KOTONOTE_RECORDER_BIN"] = recorderBin
        env["KOTONOTE_OCR_BIN"] = ocrBin
        env["KOTONOTE_QR_BIN"] = qrBin
        env["KOTONOTE_FURIGANA_BIN"] = furiganaBin
        env["KOTONOTE_FRONTEND_DIR"] = frontendDir
        env["PYTHONUNBUFFERED"] = "1"
        // Never route local loopback traffic through system proxy (e.g. Clash Verge)
        env["NO_PROXY"] = "127.0.0.1,localhost,::1"
        env["no_proxy"] = "127.0.0.1,localhost,::1"
        // Ensure ~/bin and ~/.local/bin are visible for codex / helpers
        let existingPath = env["PATH"] ?? "/usr/bin:/bin:/usr/sbin:/sbin"
        env["PATH"] = "\(NSHomeDirectory())/bin:\(NSHomeDirectory())/.local/bin:/opt/homebrew/bin:\(existingPath)"
        proc.environment = env

        let logFD = open(logFile, O_WRONLY | O_CREAT | O_APPEND, 0o600)
        if logFD >= 0 {
            let log = FileHandle(fileDescriptor: logFD, closeOnDealloc: true)
            proc.standardOutput = log
            proc.standardError = log
        }
        proc.terminationHandler = { [weak self] ended in
            DispatchQueue.main.async { self?.backendEnded(status: ended.terminationStatus) }
        }

        do {
            try proc.run()
            backendProcess = proc
            lastHealthy = ProcessInfo.processInfo.systemUptime
        } catch {
            showFatalHTML("无法启动本机后台服务：\(error.localizedDescription)")
        }
    }

    /// The recorder keeps capturing while the backend is down; the new backend picks it up again.
    /// Same port and token, so open pages (iPad included) reconnect by themselves.
    private func backendEnded(status: Int32) {
        guard !isQuitting else { return }
        restartFailures += 1
        NSLog("KotoNote backend ended (status %d), restart %d", status, restartFailures)
        if restartFailures == 5 {
            showFatalHTML("本机后台服务反复退出，仍在重试。请查看 ~/Library/Logs/KotoNote/backend.log")
            pageLoaded = false
        }
        if restartFailures >= 3 && !pageLoaded { backendPort = findFreePort() }
        let delays = [0.5, 1, 2, 5]
        DispatchQueue.main.asyncAfter(deadline: .now() + delays[min(restartFailures, delays.count) - 1]) {
            guard !self.isQuitting else { return }
            self.launchBackend()
            if !self.pageLoaded { self.pollHealthAndOpen(attempt: 0) }
        }
    }

    // MARK: - Health (independent of the web page, which may be hidden or stuck)

    private func checkHealth() {
        guard !isQuitting, backendProcess?.isRunning == true,
              let url = URL(string: "http://127.0.0.1:\(backendPort)/api/health") else { return }
        var req = URLRequest(url: url)
        req.timeoutInterval = 1.5
        loopback.dataTask(with: req) { [weak self] data, resp, _ in
            let ok = (resp as? HTTPURLResponse)?.statusCode == 200
            let body = data.flatMap { try? JSONSerialization.jsonObject(with: $0) } as? [String: Any]
            DispatchQueue.main.async { self?.healthChecked(ok ? body : nil) }
        }.resume()
    }

    private func healthChecked(_ health: [String: Any]?) {
        guard !isQuitting else { return }
        let now = ProcessInfo.processInfo.systemUptime  // does not advance while the Mac sleeps
        guard let health else {
            if now - lastHealthy > 45, let proc = backendProcess, proc.isRunning {
                NSLog("KotoNote backend stopped answering, replacing it")
                lastHealthy = now
                kill(proc.processIdentifier, SIGKILL)
            }
            return
        }
        lastHealthy = now
        restartFailures = 0
        if !pageLoaded { pollHealthAndOpen(attempt: 0) }  // replaces the error page after a slow start
        if health["recording"] as? Bool == true { askForNotificationsOnce() }
        let problem = health["recorder_problem"] as? String ?? ""
        if problem != recorderProblem {
            recorderProblem = problem
            recorderProblemChanged()
        }
    }

    private func recorderProblemChanged() {
        let content = UNMutableNotificationContent()
        if recorderProblem.isEmpty {
            content.title = "录音已恢复"
            content.body = "KotoNote 正在继续录课。"
        } else {
            statusItem.button?.title = "⚠️ 录音中断"
            statusMenuLabel.title = recorderProblem
            NSApp.requestUserAttention(.criticalRequest)
            content.title = "⚠️ KotoNote 录音中断"
            content.body = recorderProblem
            content.sound = .default
        }
        UNUserNotificationCenter.current().add(
            UNNotificationRequest(identifier: "recorder", content: content, trigger: nil)
        )
    }

    private func askForNotificationsOnce() {
        guard !askedForNotifications else { return }
        askedForNotifications = true
        UNUserNotificationCenter.current().delegate = self
        UNUserNotificationCenter.current().requestAuthorization(options: [.alert, .sound]) { _, _ in }
    }

    private func pollHealthAndOpen(attempt: Int) {
        if isQuitting || pageLoaded { return }
        if attempt > 60 {
            showFatalHTML("本机后台服务启动超时，请查看 ~/Library/Logs/KotoNote/backend.log")
            return
        }
        guard let url = URL(string: "http://127.0.0.1:\(backendPort)/api/health") else { return }
        var req = URLRequest(url: url)
        req.timeoutInterval = 1.0
        loopback.dataTask(with: req) { [weak self] _, resp, _ in
            guard let self else { return }
            if let http = resp as? HTTPURLResponse, http.statusCode == 200 {
                DispatchQueue.main.async {
                    if self.pageLoaded { return }
                    self.pageLoaded = true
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

    /// Runs off the main thread. Never returns with a backend or recorder left behind.
    private func shutdownBackend() {
        if let proc = backendProcess, proc.isRunning {
            var req = URLRequest(url: URL(string: "http://127.0.0.1:\(backendPort)/api/shutdown")!)
            req.httpMethod = "POST"
            req.setValue(authToken, forHTTPHeaderField: "X-KotoNote-Token")
            req.timeoutInterval = 20
            let answered = DispatchSemaphore(value: 0)
            loopback.dataTask(with: req) { _, _, _ in answered.signal() }.resume()
            _ = answered.wait(timeout: .now() + 21)
            if !waitForExit(proc, seconds: 6) {
                proc.terminate()
                if !waitForExit(proc, seconds: 5) { kill(proc.processIdentifier, SIGKILL) }
            }
        }
        stopLeftoverRecorder()
    }

    private func waitForExit(_ proc: Process, seconds: Double) -> Bool {
        let deadline = Date().addingTimeInterval(seconds)
        while proc.isRunning && Date() < deadline { usleep(50_000) }
        return !proc.isRunning
    }

    /// Only needed when the backend could not end the class itself.
    private func stopLeftoverRecorder() {
        guard let data = FileManager.default.contents(atPath: recordingFile),
              let wish = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
              let dir = wish["session_dir"] as? String else { return }
        let lock = open(dir + "/recorder.lock", O_RDWR)
        if lock >= 0 {
            // A held lock proves the PID belongs to a live recorder and was not reused
            if flock(lock, LOCK_EX | LOCK_NB) != 0,
               let text = try? String(contentsOfFile: dir + "/recorder.pid", encoding: .utf8),
               let pid = Int32(text.trimmingCharacters(in: .whitespacesAndNewlines)), pid > 1 {
                kill(pid, SIGTERM)
            }
            close(lock)
        }
        try? FileManager.default.removeItem(atPath: recordingFile)
    }

    // MARK: - Web dialogs (without these, confirm() silently answers "no" and file pickers never open)

    func webView(_ webView: WKWebView, runJavaScriptAlertPanelWithMessage message: String,
                 initiatedByFrame frame: WKFrameInfo, completionHandler: @escaping () -> Void) {
        let alert = NSAlert()
        alert.messageText = message
        alert.addButton(withTitle: "好")
        alert.beginSheetModal(for: window) { _ in completionHandler() }
    }

    func webView(_ webView: WKWebView, runJavaScriptConfirmPanelWithMessage message: String,
                 initiatedByFrame frame: WKFrameInfo, completionHandler: @escaping (Bool) -> Void) {
        let parts = message.components(separatedBy: "\n\n")
        let alert = NSAlert()
        alert.messageText = parts[0]
        alert.informativeText = parts.dropFirst().joined(separator: "\n\n")
        alert.addButton(withTitle: "确定")
        alert.addButton(withTitle: "取消")
        alert.beginSheetModal(for: window) { completionHandler($0 == .alertFirstButtonReturn) }
    }

    func webView(_ webView: WKWebView, runOpenPanelWith parameters: WKOpenPanelParameters,
                 initiatedByFrame frame: WKFrameInfo, completionHandler: @escaping ([URL]?) -> Void) {
        let panel = NSOpenPanel()
        panel.allowsMultipleSelection = parameters.allowsMultipleSelection
        panel.canChooseDirectories = false
        panel.allowedContentTypes = [.image]
        panel.beginSheetModal(for: window) { completionHandler($0 == .OK ? panel.urls : nil) }
    }

    func webView(_ webView: WKWebView, createWebViewWith configuration: WKWebViewConfiguration,
                 for navigationAction: WKNavigationAction, windowFeatures: WKWindowFeatures) -> WKWebView? {
        // Open target="_blank" links (such as DeepTutor web UI) cleanly in the default browser
        if navigationAction.targetFrame == nil, let url = navigationAction.request.url {
            NSWorkspace.shared.open(url)
        }
        return nil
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

        case "openDeepTutorApp":
            openDeepTutorApp()

        case "openExternalURL":
            if let raw = body["url"] as? String,
               let url = URL(string: raw),
               let scheme = url.scheme?.lowercased(),
               scheme == "http" || scheme == "https" {
                NSWorkspace.shared.open(url)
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
            if !recorderProblem.isEmpty || isQuitting {
                break  // keep the warning visible
            }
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

extension KotoNoteAppDelegate: UNUserNotificationCenterDelegate {
    func userNotificationCenter(_ center: UNUserNotificationCenter, willPresent notification: UNNotification,
                                withCompletionHandler done: @escaping (UNNotificationPresentationOptions) -> Void) {
        done([.banner, .sound])  // also while KotoNote is in front
    }
}

let app = NSApplication.shared
let delegate = KotoNoteAppDelegate()
app.delegate = delegate
app.run()

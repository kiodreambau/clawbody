import Cocoa

// Minimal desktop control, not a robot demo. No microphone API is called here.
final class KioHermesDesktop: NSObject, NSApplicationDelegate {
    var item: NSStatusItem!
    var runtime: Process?
    var lifetime: Pipe?
    var python: String = ""
    var quitting = false
    var output: FileHandle?

    func applicationDidFinishLaunching(_ notification: Notification) {
        item = NSStatusBar.system.statusItem(withLength: NSStatusItem.variableLength)
        item.button?.title = "Kio · aus"
        let menu = NSMenu()
        for (title, action) in [
            ("Zuhören einschalten", #selector(enableVoice)),
            ("Zuhören ausschalten", #selector(disableVoice)),
            ("Status anzeigen", #selector(showStatus)),
            ("Beenden", #selector(quitApp))
        ] {
            let entry = NSMenuItem(title: title, action: action, keyEquivalent: "")
            entry.target = self
            menu.addItem(entry)
        }
        item.menu = menu
        do {
            let home = FileManager.default.homeDirectoryForCurrentUser
            let config = home.appendingPathComponent(".config/kiohermes/desktop.json")
            let value = try JSONSerialization.jsonObject(with: Data(contentsOf: config)) as? [String: String]
            guard let executable = value?["runtime_python"], FileManager.default.isExecutableFile(atPath: executable) else {
                throw NSError(domain: "kiohermes", code: 1, userInfo: [NSLocalizedDescriptionKey: "Versionierte Laufzeit fehlt. Installer erneut ausführen."])
            }
            python = executable
            let logs = home.appendingPathComponent("Library/Logs/KioHermes", isDirectory: true)
            try FileManager.default.createDirectory(at: logs, withIntermediateDirectories: true, attributes: [.posixPermissions: 0o700])
            let log = logs.appendingPathComponent("runtime.log")
            if !FileManager.default.fileExists(atPath: log.path) {
                FileManager.default.createFile(atPath: log.path, contents: nil, attributes: [.posixPermissions: 0o600])
            }
            output = try FileHandle(forWritingTo: log)
            try output?.seekToEnd()
            let pipe = Pipe()
            lifetime = pipe
            let process = Process()
            process.executableURL = URL(fileURLWithPath: python)
            process.arguments = ["-I", "-m", "kiohermes.cli", "serve"]
            var environment = ProcessInfo.processInfo.environment
            environment["PATH"] = home.appendingPathComponent(".local/bin").path + ":/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin"
            environment["KIYO_SUPERVISOR_FD"] = "0"
            environment.removeValue(forKey: "PYTHONPATH")
            environment.removeValue(forKey: "PYTHONHOME")
            process.environment = environment
            process.standardInput = pipe
            process.standardOutput = output
            process.standardError = output
            process.terminationHandler = { process in
                DispatchQueue.main.async {
                    if !self.quitting {
                        self.item.button?.title = "Kio · gestoppt"
                        exit(process.terminationStatus == 0 ? 1 : process.terminationStatus)
                    }
                }
            }
            runtime = process
            try process.run()
            Timer.scheduledTimer(withTimeInterval: 1, repeats: true) { _ in
                let statusURL = home.appendingPathComponent(".local/state/kiohermes/status.json")
                guard let data = try? Data(contentsOf: statusURL),
                      let status = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any],
                      let pid = status["pid"] as? Int, pid == Int(process.processIdentifier) else { return }
                switch status["audio_state"] as? String {
                case "on": self.item.button?.title = "Kio · hört zu"
                case "connecting": self.item.button?.title = "Kio · verbindet"
                default: self.item.button?.title = "Kio · aus"
                }
            }
        } catch {
            NSLog("KioHermes runtime startup failed (configuration or executable unavailable)")
            exit(1)
        }
    }

    func control(_ command: String) {
        guard !python.isEmpty else { return }
        DispatchQueue.global().async {
            let process = Process()
            let result = Pipe()
            process.executableURL = URL(fileURLWithPath: self.python)
            process.arguments = ["-I", "-m", "kiohermes.cli", command]
            process.standardOutput = result
            process.standardError = result
            do {
                try process.run()
                let data = result.fileHandleForReading.readDataToEndOfFile()
                process.waitUntilExit()
                let text = String(data: data, encoding: .utf8) ?? "Keine Statusausgabe"
                DispatchQueue.main.async {
                    if process.terminationStatus == 0 && command == "on" { self.item.button?.title = "Kio · hört zu" }
                    if process.terminationStatus == 0 && command == "off" { self.item.button?.title = "Kio · aus" }
                    if command == "status" || process.terminationStatus != 0 {
                        let alert = NSAlert()
                        alert.messageText = "kiohermes"
                        alert.informativeText = text
                        alert.runModal()
                    }
                }
            } catch {
                DispatchQueue.main.async { self.item.button?.title = "Kio · Fehler" }
            }
        }
    }

    @objc func enableVoice() { control("on") }
    @objc func disableVoice() { control("off") }
    @objc func showStatus() { control("status") }
    @objc func quitApp() { NSApplication.shared.terminate(nil) }

    func applicationWillTerminate(_ notification: Notification) {
        quitting = true
        try? lifetime?.fileHandleForWriting.close()
        if runtime?.isRunning == true { runtime?.terminate() }
        try? output?.close()
    }
}

let app = NSApplication.shared
app.setActivationPolicy(.accessory)
let delegate = KioHermesDesktop()
app.delegate = delegate
app.run()

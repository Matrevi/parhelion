import AppKit
import SwiftUI

private func activateExistingInstanceAndExitIfDuplicate() -> Bool {
    let myPid = ProcessInfo.processInfo.processIdentifier
    let myBundleId = Bundle.main.bundleIdentifier
    let others = NSWorkspace.shared.runningApplications.filter { app in
        guard app.processIdentifier != myPid, !app.isTerminated else { return false }
        if let bid = myBundleId, !bid.isEmpty, app.bundleIdentifier == bid {
            return true
        }
        return app.executableURL?.lastPathComponent == "Parhelion"
    }
    if let existing = others.first {
        existing.unhide()
        existing.activate(options: [.activateAllWindows])
        return true
    }
    return false
}

final class AppDelegate: NSObject, NSApplicationDelegate {
    func applicationWillFinishLaunching(_ notification: Notification) {
        if activateExistingInstanceAndExitIfDuplicate() {
            NSApp.terminate(nil)
        }
    }

    func applicationDidFinishLaunching(_ notification: Notification) {
        setenv("TZ", "Asia/Shanghai", 1)
        tzset()
        NSTimeZone.default = Formatters.shanghaiTimeZone
        NSApp.setActivationPolicy(.regular)
        NSApp.activate(ignoringOtherApps: true)
    }

    func applicationShouldTerminateAfterLastWindowClosed(_ sender: NSApplication) -> Bool {
        true
    }
}

private struct ParhelionCommands: Commands {
    @ObservedObject var store: ContestStore

    var body: some Commands {
        CommandGroup(after: .newItem) {
            // Same action as the "New Contest Chat" button, reachable when an overlay
            // covers the toolbar.
            Button(store.tr("新开比赛对话", "New Contest Chat")) {
                Task { await store.startContestChat() }
            }
            .keyboardShortcut("n", modifiers: [.command, .shift])
            .disabled(!store.canStartContestChat)

            Button(store.tr("立即刷新全局遥测", "Refresh All Telemetry")) {
                Task { await store.refreshAll() }
            }
            .keyboardShortcut("r", modifiers: [.command])

            Divider()

            Picker(store.tr("界面语言 (Language)", "Language"), selection: Binding(
                get: { store.lang },
                set: { store.setLanguage($0) }
            )) {
                Text("中文").tag(AppLanguage.zh)
                Text("English").tag(AppLanguage.en)
            }
        }
    }
}

@main
struct ParhelionApp: App {
    @NSApplicationDelegateAdaptor(AppDelegate.self) var appDelegate
    // Owned as non-observed singletons on the App struct so 1Hz `hotStore` SSE frames
    // do not re-evaluate `ParhelionApp.body` and re-propagate environment across every
    // AppKit hosting view in the window hierarchy.
    private let hotStore: HotTelemetryStore
    private let store: ContestStore

    init() {
        if activateExistingInstanceAndExitIfDuplicate() {
            exit(0)
        }
        setenv("TZ", "Asia/Shanghai", 1)
        tzset()
        NSTimeZone.default = Formatters.shanghaiTimeZone

        let hs = HotTelemetryStore()
        self.hotStore = hs
        self.store = ContestStore(hotStore: hs)
    }

    var body: some Scene {
        WindowGroup("Parhelion · Operator & NPU Supervisor") {
            AppRouterView()
                .environmentObject(store)
                .environmentObject(hotStore)
                .environment(\.timeZone, Formatters.shanghaiTimeZone)
                .frame(minWidth: 1120, minHeight: 720)
        }
        .defaultSize(width: 1340, height: 840)
        .commands {
            ParhelionCommands(store: store)
        }

        Settings {
            SettingsRootView()
                .environmentObject(store)
                .environmentObject(hotStore)
                .frame(width: 900, height: 600)
        }
    }
}

// swiftc ipados/WorkspaceModel.swift tests/workspace_model.swift -o build/check-workspace && build/check-workspace
import Foundation

@main struct CheckWorkspace {
    static func main() throws {
        var model = WorkspaceModel()
        let palette = model.scene(0), first = model.scene(1), second = model.scene(2)
        let owner = UUID(), replacement = UUID()
        let one = #"{"id":1,"title":"Terminal","width":1440,"height":900,"rect":[0,0,400,200]}"#
        let two = #"{"id":2,"title":"Terminal","width":1440,"height":900,"rect":[400,0,400,200]}"#
        let lists = #", "windows":[{"id":"opaque","name":"Editor","title":"Draft"}],"catalog":[{"id":"editor.desktop","name":"Editor"}]"#
        func state(_ apps: String, shortcut: Int = 0, extra: String = "") -> Data {
            Data("{\"active\":true,\"apps\":[\(apps)],\"palette\":\(shortcut)\(extra)}".utf8)
        }

        // Identical titles still produce independent scenes. A title update,
        // reordering or a partial palette response must not re-open either.
        precondition(model.receive(state("\(one),\(two)", shortcut: 1, extra: lists)) ==
                     [.open(first), .open(second), .open(palette)])
        precondition(model.appeared(first, owner: owner) == nil)
        precondition(model.appeared(second, owner: owner) == nil)
        precondition(model.appeared(palette, owner: owner) == WorkspaceCommand(op: "palette"))
        let changed = two.replacingOccurrences(of: "Terminal", with: "Shell")
        precondition(model.receive(state("\(changed),\(one)", shortcut: 1)).isEmpty)
        precondition(model.apps.first?.title == "Shell" && model.windows?.first?.id == "opaque")
        precondition(model.catalog?.first?.id == "editor.desktop")
        precondition(model.receive(state("\(changed),\(one)", shortcut: 2)) == [.open(palette)])
        precondition(model.appeared(palette, owner: replacement) == WorkspaceCommand(op: "palette"))
        precondition(model.disappeared(palette, owner: owner) == nil)
        precondition(model.disappeared(palette, owner: replacement) == WorkspaceCommand(op: "hide"))
        precondition(model.catalog == nil && model.windows == nil)
        precondition(model.receive(state("\(one),\(one)", shortcut: 2)).isEmpty && model.contains(second))

        // An external Linux close must not put anything away. A native close
        // must put exactly once, even if the host has not yet acknowledged it.
        precondition(model.receive(state(changed, shortcut: 2)) == [.dismiss(first)])
        precondition(model.disappeared(first, owner: owner) == nil)
        precondition(model.appeared(second, owner: replacement) == nil)
        precondition(model.disappeared(second, owner: owner) == nil && model.owns(second, replacement))
        precondition(model.disappeared(second, owner: replacement) == WorkspaceCommand(op: "put", id: 2))
        precondition(model.disappeared(second, owner: replacement) == nil)
        precondition(model.receive(state(changed, shortcut: 2)).isEmpty)
        precondition(model.receive(state(changed, shortcut: 2, extra: #", "error":"Could not return window""#)) ==
                     [.open(second), .open(palette)])
        precondition(model.appeared(second, owner: owner) == nil)
        precondition(model.appeared(palette, owner: owner) == WorkspaceCommand(op: "palette"))

        // Reused numeric IDs and late disappearances after a reconnect must
        // not change the new stream, including its picker subscription.
        precondition(model.disconnect() == [.desktop, .dismiss(second), .dismiss(palette)])
        precondition(model.disconnect().isEmpty)
        precondition(model.error == nil && !model.active && !model.contains(second))
        let restored = model.scene(2), newPalette = model.scene(0)
        precondition(restored != second && model.receive(state(two)) == [.open(restored), .open(newPalette)])
        precondition(model.requestPalette() == .open(newPalette))
        precondition(model.appeared(restored, owner: owner) == nil)
        precondition(model.appeared(newPalette, owner: owner) == WorkspaceCommand(op: "palette"))
        precondition(model.disappeared(second, owner: owner) == nil && model.owns(restored, owner))
        precondition(model.disappeared(palette, owner: owner) == nil && model.owns(newPalette, owner))

        var recovery = WorkspaceModel()
        let controls = recovery.scene(0)
        precondition(recovery.receive(state("", extra: #", "focusDesktop":-1"#)) ==
                     [.enableShortcuts, .open(controls)])
        precondition(recovery.receive(state("", extra: #", "focusDesktop":0"#)).isEmpty)
        precondition(recovery.appeared(controls, owner: owner) == WorkspaceCommand(op: "palette"))
        precondition(recovery.disappeared(controls, owner: owner) == WorkspaceCommand(op: "hide"))
        let child = recovery.scene(1)
        precondition(recovery.receive(state(one)) == [.open(child)])
        precondition(recovery.appeared(child, owner: owner) == nil)
        let focus = state(one, extra: #", "focusDesktop":1"#)
        precondition(recovery.receive(focus) == [.desktop])
        precondition(recovery.receive(focus).isEmpty && recovery.owns(child, owner))
        precondition(recovery.active && !recovery.paletteRequested)
        precondition(recovery.receive(state("", extra: #", "focusDesktop":1"#)) == [.desktop, .dismiss(child)])
        precondition(recovery.receive(state("")).isEmpty)
        precondition(recovery.disconnect() == [.desktop])
        precondition(!recovery.connected)

        var resize = WorkspaceResize()
        let app = model.apps[0]
        precondition(resize.settle(.zero, app: app) == nil)
        precondition(resize.settle(CGSize(width: 812, height: 650), app: app) == nil)
        precondition(resize.settle(CGSize(width: 960, height: 600), app: app) == nil)
        let resized = CGSize(width: 1001, height: 801)
        precondition(resize.settle(resized, app: app) == WorkspaceCommand(op: "resize", id: 2, width: 1502, height: 1202))
        precondition(resize.settle(resized, app: app) == nil)
        let request = resize.settle(CGSize(width: 3200, height: 100), app: app)
        let encoded = try JSONEncoder().encode(request)
        let decoded = try JSONSerialization.jsonObject(with: encoded) as! NSDictionary
        precondition(decoded == ["op": "resize", "id": 2, "width": 4096, "height": 360])
        print("PASS: workspace scene identity, palette edges, delayed closes, reconnect and resize")
    }
}

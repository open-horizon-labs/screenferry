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
        precondition(recovery.desktopRequested)
        recovery.closeDesktop()
        precondition(recovery.receive(focus).isEmpty && !recovery.desktopRequested && recovery.owns(child, owner))
        precondition(recovery.receive(state("", extra: #", "focusDesktop":1"#)) == [.open(controls), .dismiss(child)])
        precondition(recovery.receive(state("")).isEmpty)
        precondition(recovery.appeared(controls, owner: owner) == WorkspaceCommand(op: "palette"))
        precondition(recovery.paletteMounted && !recovery.desktopRequested)
        precondition(recovery.requestDesktop() == .desktop && recovery.desktopRequested)
        recovery.closeDesktop()
        precondition(recovery.connected && recovery.paletteMounted && !recovery.desktopRequested)
        precondition(recovery.receive(state("", extra: #", "focusDesktop":-1"#)) == [.enableShortcuts])
        precondition(!recovery.desktopRequested)
        precondition(recovery.receive(state(one)) == [.open(child)])
        precondition(recovery.receive(state("")) == [.dismiss(child)])
        precondition(recovery.receive(state("", extra: #", "focusDesktop":1"#)) == [.desktop])
        precondition(recovery.disconnect() == [.desktop, .dismiss(controls)])
        precondition(!recovery.connected && !recovery.desktopRequested && !recovery.paletteMounted)
        let nextControls = recovery.scene(0)
        precondition(recovery.receive(state("", extra: #", "focusDesktop":5"#)) == [.open(nextControls)])
        precondition(!recovery.desktopRequested && nextControls != controls)
        precondition(recovery.receive(state("", shortcut: 1, extra: #", "focusDesktop":5"#)) == [.open(nextControls)])
        precondition(!recovery.desktopRequested)

        var desktop = WorkspaceModel()
        let viewport = CGSize(width: 1101, height: 751)
        precondition(WorkspaceResize.desktop(viewport, current: nil, fit: true) == nil)
        _ = desktop.receive(state(one, extra: #", "desktopSize":[2240,1260]"#))
        precondition(WorkspaceResize.desktop(viewport, current: desktop.desktopSize, fit: true)
                     == WorkspaceCommand(op: "resize", id: 0, width: 1652, height: 1126))
        precondition(WorkspaceResize.desktop(.zero, current: desktop.desktopSize, fit: true) == nil)
        precondition(WorkspaceResize.desktop(.zero, current: desktop.desktopSize, fit: false)
                     == WorkspaceCommand(op: "resize", id: 0, width: 0, height: 0))
        precondition(WorkspaceResize.desktop(viewport, current: [1652,1126], fit: true) == nil)
        _ = desktop.receive(state(one))
        precondition(desktop.desktopSize == nil)

        let auto = WindowCurve.auto
        precondition(auto.angle(width: 750, previous: 60) == 0)
        precondition(auto.angle(width: 780, previous: 0) == 0)
        precondition(auto.angle(width: 780, previous: 30) == 30)
        for (width, bend): (CGFloat,Int) in [(800,30),(1200,60),(1600,90),(2000,120),(2730,120)] {
            precondition(auto.angle(width: width, previous: 0) == bend)
            precondition(WindowCurve.flat.angle(width: width, previous: 120) == 0)
            precondition(WindowCurve.degrees(60).angle(width: width, previous: 0) == 60)
        }
        var resize = WorkspaceResize()
        let app = model.apps[0]
        func window(_ w: CGFloat, _ h: CGFloat, _ angle: Int = 0) -> WorkspaceViewport {
            WorkspaceViewport(size: CGSize(width: w, height: h), bend: angle)
        }
        precondition(resize.settle(window(0,0), app: app) == nil)
        precondition(resize.settle(window(812,650), app: app) == nil)
        precondition(resize.settle(window(960,600), app: app) == nil)
        let resized = window(1001,801)
        precondition(resize.settle(resized, app: app) == WorkspaceCommand(op: "resize", id: 2, width: 1502, height: 1202))
        precondition(resize.settle(resized, app: app) == nil)
        for angle in [60,90,120] {
            let view = window(3224/1.5,576,angle)
            let command = resize.settle(view, app: app)!
            precondition(command.height == 864 && command.width! > 3224)
            precondition(abs(CGFloat(command.width!) * view.chordFraction - 3224) < 1)
            precondition(resize.settle(view, app: app) == nil)
        }
        precondition(resize.settle(window(3224/1.5,576), app: app)?.width == 3224)
        let wide = window(2730,900,120)
        let capped = resize.settle(wide, app: app)!
        precondition(capped.width == 4096 && abs(CGFloat(capped.height!) * 2730 / 900 - 4096 * wide.chordFraction) < 4)
        var immediate = WorkspaceResize()
        precondition(immediate.settle(window(960,600,120), app: app)?.width == 1742)
        let request = resize.settle(window(3200,100), app: app)
        let encoded = try JSONEncoder().encode(request)
        let decoded = try JSONSerialization.jsonObject(with: encoded) as! NSDictionary
        precondition(decoded == ["op": "resize", "id": 2, "width": 4096, "height": 360])
        var layout = WorkspaceModel()
        _ = layout.receive(state("\(one),\(two)", extra: #", "epoch":2"#))
        precondition(layout.layoutEpoch == nil)  // Older host: never send an unknown op.
        let geometry = #", "epoch":3, "monitors":[{"id":0,"x":100,"y":0,"width":2240,"height":1260},{"id":1,"x":2340,"y":0,"width":1440,"height":900},{"id":2,"x":2340,"y":-900,"width":1440,"height":900}]"#
        precondition(layout.receive(state("\(one),\(two)", extra: geometry)).isEmpty)
        precondition(layout.layoutEpoch == 3 && layout.monitors[2].frame.maxY == 0)
        precondition(layout.visibleMonitors(desktop: false).map(\.id) == [1, 2])
        precondition(layout.visibleMonitors(desktop: true).map(\.id) == [0, 1, 2])
        var filter = ArrangementFilter()
        let above = [1: CGPoint.zero, 2: CGPoint(x: 22.9, y: -420.7)]
        let right = [1: CGPoint.zero, 2: CGPoint(x: 1019, y: -84.49)]
        precondition(filter.settle(above, epoch: 3) == nil)
        precondition(filter.settle(above, epoch: 3) == WorkspaceCommand(op: "arrange", epoch: 3, centers: [[1,0,0],[2,23,-421]]))
        for _ in 0..<3 {
            precondition(filter.settle([1: .zero, 2: CGPoint(x: 27, y: -418)], epoch: 3) == nil)
        }
        precondition(filter.settle(right, epoch: 3) == nil)
        precondition(filter.settle([1: .zero], epoch: 3) == nil)
        precondition(filter.settle(right, epoch: 3) == nil)
        precondition(filter.settle(right, epoch: 3)?.centers == [[1,0,0],[2,1019,-84]])
        precondition(filter.settle([1: .zero, 2: CGPoint(x: CGFloat.infinity, y: 0)], epoch: 3) == nil)
        _ = layout.disconnect()
        precondition(layout.monitors.isEmpty && layout.layoutEpoch == nil)
        print("PASS: workspace lifetimes, resize, monitor readback, stable motion, jitter and legacy hosts")
    }
}

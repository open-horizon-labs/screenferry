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

        var search = WorkspaceModel()
        let editor = one.replacingOccurrences(of: "Terminal", with: "Editor")
        _ = search.receive(state(editor, extra: lists + #", "autoOpen":false"#))
        precondition(search.results(matching: "editor").primary == WorkspaceCommand(op: "focus", id: 1))
        precondition(search.autoOpen == false && search.putAll().op == "putAll")
        _ = search.receive(state("", extra: lists))
        precondition(search.autoOpen == nil && search.putAll().op == "desktop")
        precondition(search.results(matching: "Editor").primary == WorkspaceCommand(op: "bring", window: "opaque"))
        precondition(search.results(matching: "unknown").primary == nil)
        _ = search.receive(state("", extra: #", "windows":[]"#))
        precondition(search.results(matching: "Editor").primary == WorkspaceCommand(op: "launch", app: "editor.desktop"))
        let full = (1...8).map { one.replacingOccurrences(of: #""id":1"#, with: "\"id\":\($0)") }.joined(separator: ",")
        _ = search.receive(state(full, extra: lists))
        precondition(search.results(matching: "Editor").primary == nil)
        precondition(search.results(matching: "Terminal").primary == WorkspaceCommand(op: "focus", id: 1))

        // New Window must not focus a namesake or bypass the spatial capacity.
        precondition(search.results(matching: "Editor", launching: true).primary == nil)
        _ = search.receive(state(editor, extra: lists))
        let grid = search.results(matching: "ed", launching: true)
        precondition(grid.apps.isEmpty && grid.windows.isEmpty)
        precondition(grid.primary == WorkspaceCommand(op: "launch", app: "editor.desktop"))
        precondition(search.launcherIconRequest(for: grid.launchers) == nil) // build 26 host
        _ = search.receive(state(editor, extra: lists + #", "launcherIcons":{}"#))
        precondition(search.launcherIconRequest(for: grid.launchers) ==
                     WorkspaceCommand(op: "launcherIcons", app: "editor.desktop"))
        _ = search.receive(state(editor, extra: lists + #", "launcherIcons":{"editor.desktop":""}"#))
        precondition(search.launcherIconRequest(for: grid.launchers) == WorkspaceCommand(op: "launcherIcons", app: ""))
        _ = search.receive(state(editor, extra: lists + #", "launcherIcons":{}"#))
        precondition(search.launcherIconRequest(for: grid.launchers) == nil)
        precondition(search.results(matching: "Ed", launching: true).primary == grid.primary)

        var artwork = WorkspaceModel()
        let png = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
        let twinsGrid = #", "catalog":[{"id":"a.desktop","name":"Editor"},{"id":"b.desktop","name":"Editor"}]"#
        _ = artwork.receive(state(one, extra: twinsGrid + ", \"launcherIcons\":{\"a.desktop\":\"\(png)\"}"))
        let matches = artwork.results(matching: "Editor", launching: true).launchers
        precondition(artwork.launcherIcons["a.desktop"]?.base64EncodedString() == png)
        precondition(artwork.launcherIconRequest(for: matches)?.app == "b.desktop")
        _ = artwork.receive(state(one, extra: twinsGrid + #", "launcherIcons":{"b.desktop":"corrupt"}"#))
        precondition(artwork.launcherIcons["b.desktop"]?.isEmpty == true)
        precondition(artwork.launcherIcons["a.desktop"]?.base64EncodedString() == png)
        _ = artwork.receive(state(one, extra: ", \"icons\":{\"term\":\"\(png)\"}"))
        precondition(artwork.icons["term"]?.base64EncodedString() == png)
        _ = artwork.receive(state(one + "," + two, extra: #", "icons":{"term":"","unknown":"not png"}"#))
        precondition(artwork.icons.count == 1 && artwork.icons["term"] != nil && artwork.apps.count == 2)
        _ = artwork.receive(state(two))
        precondition(artwork.icons.isEmpty && artwork.apps.first?.id == 2)

        // A single app needs a pointer boundary even with no arrangement
        // samples. A transport replacement must preserve an open Desktop.
        var visibility = WorkspaceModel()
        let handshake = state(one, extra: #", "focusDesktop":-1, "supportsDesktopVisibility":true"#)
        precondition(visibility.receive(handshake).contains(.enableShortcuts))
        precondition(visibility.desktopVisibility == WorkspaceCommand(op: "desktopVisibility", visible: false))
        _ = visibility.requestDesktop()
        precondition(visibility.receive(handshake).contains(.enableShortcuts))
        precondition(visibility.desktopVisibility?.visible == true)
        visibility.closeDesktop()
        precondition(visibility.desktopVisibility?.visible == false)
        _ = visibility.receive(state(one))
        precondition(visibility.desktopVisibility == nil)

        // A saved preference must not issue unsupported commands to old hosts,
        // or re-arm resistance when only the transport changes.
        precondition(visibility.edgePreference(true) == nil)
        let edgesOff = state(one, extra: #", "focusDesktop":-1, "edgeResistance":false"#)
        precondition(visibility.receive(edgesOff).contains(.enableShortcuts))
        precondition(visibility.edgePreference(false) == nil)
        precondition(visibility.edgePreference(true) == WorkspaceCommand(op: "edgeResistance", enabled: true))
        let edgesOn = state(one, extra: #", "focusDesktop":-1, "edgeResistance":true"#)
        precondition(visibility.receive(edgesOn).contains(.enableShortcuts))
        precondition(visibility.edgePreference(true) == nil)
        precondition(visibility.edgePreference(false) == WorkspaceCommand(op: "edgeResistance", enabled: false))
        _ = visibility.disconnect()
        precondition(visibility.edgePreference(true) == nil)

        var twins = WorkspaceModel()
        let a = #"{"id":5,"name":"so.stencil.tern","label":"Tern 1","title":"Default","width":1440,"height":900}"#
        let b = #"{"id":6,"name":"so.stencil.tern","label":"Tern 2","title":"Default","width":1440,"height":900}"#
        _ = twins.receive(state(a))
        let original = twins.scene(5), sibling = twins.scene(6)
        _ = twins.appeared(original, owner: owner)
        precondition(twins.receive(state("\(a),\(b)")) == [.open(sibling)])
        _ = twins.appeared(sibling, owner: replacement)
        precondition(twins.apps.map(\.windowTitle) == ["Tern 1 — Default", "Tern 2 — Default"])
        precondition(twins.receive(state("\(b),\(a)")).isEmpty)
        precondition(twins.disappeared(sibling, owner: replacement) == WorkspaceCommand(op: "put", id: 6))
        precondition(twins.receive(state(a)) == [.dismiss(sibling)] && twins.owns(original, owner))

        // A host focus edge can raise a mounted twin, never create one.
        var follow = WorkspaceModel()
        func observed(_ output: Int, shortcut: Int = 0) -> [WorkspaceModel.Change] {
            follow.receive(state("\(a),\(b)", shortcut: shortcut, extra: ",\"focusedOutput\":\(output)"))
        }
        let leftScene = follow.scene(5), rightScene = follow.scene(6)
        precondition(observed(5) == [.open(leftScene), .open(rightScene), .open(follow.scene(0))])
        _ = follow.appeared(leftScene, owner: owner)
        _ = follow.appeared(rightScene, owner: replacement)
        precondition(observed(5).isEmpty)
        precondition(observed(6) == [.raise(6)])
        precondition(observed(6).isEmpty && observed(5) == [.raise(5)])
        precondition(observed(0).isEmpty && !follow.desktopRequested)
        precondition(observed(-1).isEmpty && observed(6) == [.raise(6)])
        _ = follow.requestDesktop()
        precondition(observed(0) == [.raise(0)])
        follow.closeDesktop()
        precondition(observed(5, shortcut: 1) == [.open(follow.scene(0))])
        precondition(observed(5, shortcut: 1).isEmpty)
        precondition(observed(888).isEmpty)
        _ = follow.disappeared(rightScene, owner: replacement)
        precondition(observed(6).isEmpty)
        precondition(follow.receive(state("\(a),\(b)")).isEmpty)
        precondition(observed(5).isEmpty) // reconnect baseline, not a switch
        precondition(follow.owns(leftScene, owner) && !follow.desktopRequested)
        precondition(follow.receive(state("\(a),\(b)", extra: #","focusedOutput":5,"error":"Could not return window""#)) == [.open(rightScene)])
        _ = follow.appeared(rightScene, owner: replacement)
        precondition(observed(6) == [.raise(6)])
        precondition(follow.receive(state(a, extra: #","focusedOutput":5"#)) == [.dismiss(rightScene), .raise(5)])
        precondition(follow.receive(state(a, extra: #","focusedOutput":0,"focusDesktop":-1"#)) == [.enableShortcuts])

        var relay = FocusRelay()
        let now = ContinuousClock.now
        precondition(relay.shouldRaise(5, now: now))
        precondition(relay.shouldRaise(6, now: now))
        precondition(!relay.shouldForwardKey(5, now: now) && !relay.shouldForwardKey(6, now: now))
        precondition(relay.shouldForwardKey(5, now: now))
        relay.sentFocus(5, now: now)
        precondition(!relay.shouldRaise(5, now: now))
        precondition(relay.shouldRaise(0, now: now))
        precondition(relay.shouldForwardKey(0, now: now + .seconds(1)))
        relay.sentFocus(6, now: now)
        precondition(relay.shouldRaise(6, now: now + .seconds(1)))

        // A popup from the second identical terminal must not target the
        // first group, even if the first one is listed first in the room.
        var placement = WorkspaceModel(), routes = WindowRoutes()
        let popup = #"{"id":14,"opener":6,"title":"Default","compact":true,"width":640,"height":570}"#
        let manual = #"{"id":15,"opener":0,"title":"Default","width":1440,"height":900}"#
        _ = placement.receive(state("\(a),\(b),\(popup),\(manual)"))
        let leftGroup = routes.open(placement.scene(5)), rightGroup = routes.open(placement.scene(6))
        let popupGroup = routes.open(placement.scene(14)), manualGroup = routes.open(placement.scene(15))
        let visible: Set<String> = [leftGroup, rightGroup, "palette"]
        let prompt = routes.app(for: popupGroup, in: placement)!
        let promptSize = prompt.initialSize!
        precondition(promptSize.width == 428 && abs(promptSize.height - 381.1875) < 0.01)
        precondition(routes.app(for: rightGroup, in: placement)?.initialSize == nil)
        var promptResize = WorkspaceResize()
        _ = promptResize.settle(WorkspaceViewport(size: promptSize, bend: 0), app: prompt)
        precondition(promptResize.settle(WorkspaceViewport(size: CGSize(width: 800, height: 600), bend: 0), app: prompt) == nil)
        precondition(routes.placement(for: popupGroup, in: placement, visible: visible) == .trailing(rightGroup))
        precondition(routes.placement(for: manualGroup, in: placement, visible: visible) == .leading("palette"))
        let neighbors = #","monitors":[{"id":6,"x":0,"y":0,"width":600,"height":400},{"id":5,"x":600,"y":0,"width":600,"height":400},{"id":15,"x":-600,"y":0,"width":600,"height":400}]"#
        _ = placement.receive(state("\(b),\(a),\(popup),\(manual)", extra: neighbors))
        precondition(routes.placement(for: popupGroup, in: placement, visible: visible) == .above(rightGroup))
        precondition(routes.open(placement.scene(6)) == rightGroup)
        precondition(routes.dismiss(placement.scene(6)) == rightGroup)
        precondition(routes.open(placement.scene(22)) == rightGroup)
        precondition(routes.existingGroup(for: placement.scene(6)) == nil)
        precondition(routes.existingGroup(for: placement.scene(5)) == leftGroup)
        precondition(routes.placement(for: popupGroup, in: placement, visible: visible) == nil)
        var fullRoom = WindowRoutes()
        let proxies = Set((1...WorkspaceModel.capacity).map { fullRoom.open(placement.scene($0 * 8)) })
        precondition(proxies.count == WorkspaceModel.capacity)
        let oneNeighbor = #","monitors":[{"id":6,"x":0,"y":0,"width":600,"height":400},{"id":5,"x":600,"y":0,"width":600,"height":400}]"#
        _ = placement.receive(state("\(a),\(b),\(popup)", extra: oneNeighbor))
        _ = routes.dismiss(placement.scene(22))
        _ = routes.open(placement.scene(6))
        precondition(routes.placement(for: popupGroup, in: placement, visible: visible) == .leading(rightGroup))
        precondition(routes.placement(for: popupGroup, in: placement, visible: [leftGroup]) == nil)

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
        precondition(model.receive(state("\(one),\(one)", shortcut: 2)) == [.invalidSnapshot] && model.contains(second))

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

        // A delayed gesture, repaint or scroll cannot follow a numeric output
        // into another mounted window, even when the same title comes back.
        var fleet = WorkspaceModel()
        let sample = state("\(one),\(two)", extra: lists + #", "epoch":8, "monitors":[]"#)
        _ = fleet.receive(sample)
        let fleetApp = fleet.scene(1)
        _ = fleet.appeared(fleetApp, owner: owner)
        precondition(fleet.ownsApp(1, owner: owner) && !fleet.ownsApp(2, owner: owner))
        _ = fleet.appeared(fleetApp, owner: replacement)
        precondition(!fleet.ownsApp(1, owner: owner) && fleet.ownsApp(1, owner: replacement))
        precondition(!fleet.ownsApp(0, owner: replacement) && !fleet.ownsApp(2, owner: nil))
        precondition(WorkspaceCommand(op: "bring", window: "opaque").allowedOnFleet(in: fleet))
        precondition(!WorkspaceCommand(op: "bring", window: "Editor").allowedOnFleet(in: fleet))
        precondition(WorkspaceCommand(op: "arrange", epoch: 8).allowedOnFleet(in: fleet))
        precondition(!WorkspaceCommand(op: "arrange", epoch: 7).allowedOnFleet(in: fleet))
        for op in ["focus", "resize", "put"] {
            precondition(WorkspaceCommand(op: op, id: 1).allowedOnFleet(in: fleet))
            precondition(!WorkspaceCommand(op: op, id: 0).allowedOnFleet(in: fleet))
            precondition(!WorkspaceCommand(op: op, id: 3).allowedOnFleet(in: fleet))
        }
        for op in ["shortcuts", "autoOpen", "edgeResistance", "launch", "launcherIcons", "desktop"] {
            precondition(!WorkspaceCommand(op: op, id: 1).allowedOnFleet(in: fleet))
        }
        let put = fleet.disappeared(fleetApp, owner: replacement)
        precondition(put?.allowedOnFleet(in: fleet) == true && !fleet.ownsApp(1, owner: replacement))
        _ = fleet.receive(state(two))
        precondition(put?.allowedOnFleet(in: fleet) == false)
        _ = fleet.disconnect()
        _ = fleet.receive(sample)
        _ = fleet.appeared(fleet.scene(1), owner: owner)
        precondition(!fleet.ownsApp(1, owner: replacement) && fleet.ownsApp(1, owner: owner))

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

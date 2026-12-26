import Foundation
import CoreGraphics

enum DesktopScene: String, Codable { case main }

// Use an opaque key, never a title, catalog entry or Linux address.
// Zero names the palette, not an app.
struct WorkspaceScene: Codable, Hashable {
    let session: UUID
    let id: Int
}

// visionOS exposes only a WindowGroup ID on a placement proxy, not its
// bound value. Lease a distinct group to each live app. A recycled group
// must never become the opener of an older app's child.
struct WindowRoutes {
    enum Placement: Equatable {
        case leading(String), trailing(String), above(String)
    }
    private var groups: [WorkspaceScene: String] = [:]

    static func group(_ slot: Int) -> String { "app-\(slot)" }

    func existingGroup(for key: WorkspaceScene) -> String? { groups[key] }

    mutating func open(_ key: WorkspaceScene) -> String {
        if key.id == 0 { return "palette" }
        if let current = groups[key] { return current }
        for slot in 0..<WorkspaceModel.capacity {
            let name = Self.group(slot)
            if !groups.values.contains(name) {
                groups[key] = name
                return name
            }
        }
        preconditionFailure("More app windows than workspace slots")
    }

    mutating func dismiss(_ key: WorkspaceScene) -> String? {
        key.id == 0 ? "palette" : groups.removeValue(forKey: key)
    }

    func app(for group: String, in model: WorkspaceModel) -> WorkspaceModel.App? {
        guard let key = groups.first(where: { $0.value == group })?.key, key.session == model.session else { return nil }
        return model.apps.first { $0.id == key.id }
    }

    func placement(for group: String, in model: WorkspaceModel, visible: Set<String>) -> Placement? {
        guard let app = app(for: group, in: model) else { return nil }
        guard let source = app.opener else {
            if model.desktopRequested && visible.contains("desktop") { return .trailing("desktop") }
            return visible.contains("palette") ? .leading("palette") : nil
        }
        if source == 0 { return visible.contains("palette") ? .leading("palette") : nil }
        guard let anchor = groups[model.scene(source)], visible.contains(anchor) else { return nil }
        let screens = model.visibleMonitors(desktop: model.desktopRequested)
        guard let parent = screens.first(where: { $0.id == source }) else { return .trailing(anchor) }
        let neighbors = screens.filter {
            $0.id != app.id && $0.id != source &&
            $0.frame.maxY > parent.frame.minY && $0.frame.minY < parent.frame.maxY
        }
        if !neighbors.contains(where: { $0.frame.minX == parent.frame.maxX }) { return .trailing(anchor) }
        if !neighbors.contains(where: { $0.frame.maxX == parent.frame.minX }) { return .leading(anchor) }
        return .above(anchor)
    }
}

// Raising a scene can make it key asynchronously. Consume that notification
// once, even if another display has already gained focus in the meantime.
struct FocusRelay {
    private var raised: [Int: ContinuousClock.Instant] = [:]
    private var sent: (id: Int, until: ContinuousClock.Instant)?

    mutating func sentFocus(_ id: Int, now: ContinuousClock.Instant = .now) {
        sent = (id, now + .milliseconds(600))
    }

    mutating func shouldRaise(_ id: Int, now: ContinuousClock.Instant = .now) -> Bool {
        defer { sent = nil }
        if let sent, sent.id == id, now < sent.until { return false }
        // visionOS need not post a notification if the scene was already key.
        raised = raised.filter { $0.value > now }
        raised[id] = now + .milliseconds(600)
        return true
    }

    mutating func shouldForwardKey(_ id: Int, now: ContinuousClock.Instant = .now) -> Bool {
        guard let until = raised.removeValue(forKey: id) else { return true }
        return now >= until
    }
}

struct WorkspaceCommand: Encodable, Equatable {
    let op: String
    var id: Int?
    var app: String?
    var window: String?
    var width: Int?
    var height: Int?
    var epoch: Int?
    var centers: [[Int]]?
    var visible: Bool?
    var enabled: Bool?

    // The fleet owns a persistent seat. Opening Desktop is a local action;
    // it grants neither seat-wide input nor control of other outputs.
    func allowedOnFleet(in model: WorkspaceModel) -> Bool {
        switch op {
        case "palette", "refresh", "hide", "desktopVisibility", "putAll": return true
        case "focus", "put", "resize":
            return model.apps.contains { $0.id == id }
        case "bring": return model.windows?.contains { $0.id == window } == true
        case "arrange": return epoch != nil && epoch == model.layoutEpoch
        default: return false
        }
    }
}

// Wait for consecutive, stable samples. Use relative centers so translating
// the entire workspace never moves a Linux monitor or sends a packet.
struct ArrangementFilter {
    private var previous: [Int: CGPoint]?
    private var sent: [Int: CGPoint]?

    mutating func settle(_ centers: [Int: CGPoint], epoch: Int) -> WorkspaceCommand? {
        func close(to sample: [Int: CGPoint]?, within limit: CGFloat) -> Bool {
            guard let sample, sample.count == centers.count else { return false }
            return centers.allSatisfy { id, point in
                guard let p = sample[id] else { return false }
                return abs(point.x - p.x) <= limit && abs(point.y - p.y) <= limit
            }
        }
        guard centers.count >= 2, centers.values.allSatisfy({
            abs($0.x) <= 65535 && abs($0.y) <= 65535
        }) else {
            previous = nil
            return nil
        }
        defer { previous = centers }
        guard close(to: previous, within: 16), !close(to: sent, within: 40) else { return nil }
        sent = centers
        let points = centers.keys.sorted().map { id in
            let p = centers[id]!
            return [id, Int(p.x.rounded()), Int(p.y.rounded())]
        }
        return WorkspaceCommand(op: "arrange", epoch: epoch, centers: points)
    }
}

struct WorkspaceModel {
    struct App: Decodable, Identifiable {
        let id: Int
        let title: String
        let name, label: String?
        let opener: Int?
        let compact: Bool?
        let width, height: Int

        var initialSize: CGSize? {
            guard compact == true, width > 0, height > 0 else { return nil }
            let scale = max(1 / 1.5, 428 / CGFloat(width), 240 / CGFloat(height))
            return CGSize(width: CGFloat(width) * scale, height: CGFloat(height) * scale)
        }

        var displayName: String { label ?? "\(name ?? title) \(id)" }
        var windowTitle: String {
            title.isEmpty || title == name || title == displayName ? displayName : "\(displayName) — \(title)"
        }
    }

    struct Monitor: Decodable, Identifiable {
        let id: Int
        let x, y, width, height: Int

        var frame: CGRect { CGRect(x: x, y: y, width: width, height: height) }
    }

    func visibleMonitors(desktop: Bool) -> [Monitor] {
        desktop ? monitors : monitors.filter { $0.id != 0 }
    }

    struct Window: Decodable, Identifiable {
        let id, title, name: String
        let label: String?
    }

    struct Launcher: Decodable, Identifiable {
        let id, name: String
    }

    struct Results {
        let apps: [App]
        let windows: [Window]
        let launchers: [Launcher]
        let full: Bool

        var primary: WorkspaceCommand? {
            if let app = apps.first { return WorkspaceCommand(op: "focus", id: app.id) }
            guard !full else { return nil }
            if let window = windows.first { return WorkspaceCommand(op: "bring", window: window.id) }
            if let launcher = launchers.first { return WorkspaceCommand(op: "launch", app: launcher.id) }
            return nil
        }
    }

    func results(matching term: String, launching: Bool = false) -> Results {
        let available = launching ? [] : windows ?? [], installed = catalog ?? []
        let apps = launching ? [] : self.apps
        return Results(
            apps: term.isEmpty ? apps : apps.filter { $0.windowTitle.localizedStandardContains(term) },
            windows: term.isEmpty ? available : available.filter {
                $0.title.localizedStandardContains(term) || ($0.label ?? $0.name).localizedStandardContains(term)
            },
            launchers: term.isEmpty ? installed : installed.filter { $0.name.localizedStandardContains(term) },
            full: self.apps.count >= Self.capacity)
    }

    // Ask only while browsing apps. The host replies in catalog order, starting
    // at the first missing match, so a search needn't wait for earlier pages.
    func launcherIconRequest(for entries: [Launcher]) -> WorkspaceCommand? {
        guard let hasPage = launcherPage else { return nil }
        if let missing = entries.first(where: { launcherIcons[$0.id] == nil }) {
            return WorkspaceCommand(op: "launcherIcons", app: missing.id)
        }
        return hasPage ? WorkspaceCommand(op: "launcherIcons", app: "") : nil
    }

    func putAll() -> WorkspaceCommand {
        WorkspaceCommand(op: autoOpen == nil ? "desktop" : "putAll")
    }

    // The viewer consumes the atlas geometry. Window lifetimes are independent
    // of the frame epoch: titles, search results and focus can change within it.
    private struct Snapshot: Decodable {
        let active: Bool
        let autoOpen: Bool?
        let apps: [App]
        let palette: Int
        let focusDesktop: Int?
        let focusedOutput: Int?
        let supportsDesktopVisibility: Bool?
        let edgeResistance: Bool?
        let desktopSize: [Int]?
        let epoch: Int?
        let monitors: [Monitor]?
        let arrangementError: String?
        let error: String?
        let windows: [Window]?
        let catalog: [Launcher]?
        let icons: [String: String]?
        let launcherIcons: [String: String]?
    }

    enum Change: Equatable {
        case open(WorkspaceScene)
        case dismiss(WorkspaceScene)
        case raise(Int)
        case desktop
        case enableShortcuts
        case invalidSnapshot
    }

    static let capacity = 8
    let session = UUID()
    private(set) var active = false
    private(set) var autoOpen: Bool?
    private(set) var layoutEpoch: Int?
    private(set) var desktopSize: [Int]?
    private(set) var monitors: [Monitor] = []
    private(set) var arrangementError: String?
    private(set) var apps: [App] = []
    private(set) var windows: [Window]?
    private(set) var catalog: [Launcher]?
    private(set) var icons: [String: Data] = [:]
    private(set) var launcherIcons: [String: Data] = [:]
    private var launcherPage: Bool?

    private static func png(_ encoded: String) -> Data? {
        guard encoded.utf8.count <= 16384, let bytes = Data(base64Encoded: encoded), bytes.count >= 24,
              bytes.starts(with: [137, 80, 78, 71, 13, 10, 26, 10]),
              bytes[16..<19].allSatisfy({ $0 == 0 }), (1...64).contains(bytes[19]),
              bytes[20..<23].allSatisfy({ $0 == 0 }), (1...64).contains(bytes[23]) else { return nil }
        return bytes
    }
    private(set) var paletteRequested = false
    private(set) var desktopRequested = false
    private(set) var edgeResistance: Bool?

    func edgePreference(_ enabled: Bool) -> WorkspaceCommand? {
        guard let edgeResistance, enabled != edgeResistance else { return nil }
        return WorkspaceCommand(op: "edgeResistance", enabled: enabled)
    }

    private var supportsDesktopVisibility = false
    var desktopVisibility: WorkspaceCommand? {
        supportsDesktopVisibility ? WorkspaceCommand(op: "desktopVisibility", visible: desktopRequested) : nil
    }
    private(set) var searchRequest = 0
    var error: String?
    private var shortcut = 0
    private var desktopShortcut = 0
    private var focusedOutput: Int?
    private(set) var connected = false
    private var owners: [Int: UUID] = [:]
    var paletteMounted: Bool { owners[0] != nil }
    private var returning = Set<Int>()

    func scene(_ id: Int) -> WorkspaceScene { WorkspaceScene(session: session, id: id) }

    func contains(_ key: WorkspaceScene) -> Bool {
        key.session == session && (key.id == 0 ? paletteRequested : apps.contains { $0.id == key.id })
    }

    func owns(_ key: WorkspaceScene, _ owner: UUID) -> Bool {
        contains(key) && owners[key.id] == owner
    }

    func ownsApp(_ id: Int, owner: UUID?) -> Bool {
        guard id > 0, let owner else { return false }
        return owners[id] == owner && !returning.contains(id)
    }

    mutating func requestPalette() -> Change {
        paletteRequested = true
        searchRequest += 1
        return .open(scene(0))
    }

    mutating func requestDesktop() -> Change {
        desktopRequested = true
        return .desktop
    }

    mutating func closeDesktop() {
        desktopRequested = false
    }

    mutating func receive(_ data: Data) -> [Change] {
        guard let next = try? JSONDecoder().decode(Snapshot.self, from: data),
              next.apps.count <= Self.capacity,
              next.apps.allSatisfy({ (1...65535).contains($0.id) }),
              Set(next.apps.map(\.id)).count == next.apps.count else { return [.invalidSnapshot] }

        var changes: [Change] = []
        let first = !connected
        connected = true
        let lastClosed = !apps.isEmpty && next.apps.isEmpty
        supportsDesktopVisibility = next.supportsDesktopVisibility == true
        edgeResistance = next.edgeResistance
        if let count = next.focusDesktop, count == -1 {
            desktopShortcut = 0
            changes.append(.enableShortcuts)
        }
        if let count = next.focusDesktop, count > desktopShortcut {
            // A newly attached viewer can inherit the broker's previous
            // shortcut count. Only a new press is a request to open Desktop.
            if !first { changes.append(requestDesktop()) }
            desktopShortcut = count
        }
        // Never use the giant screen as a fallback for a closed app. Open
        // controls before dismissing the last remaining scene.
        let recoverControls = lastClosed && !desktopRequested && !paletteRequested
        if recoverControls {
            shortcut = max(shortcut, next.palette)
            changes.append(requestPalette())
        }
        for app in apps where !next.apps.contains(where: { $0.id == app.id }) {
            owners[app.id] = nil
            returning.remove(app.id)
            changes.append(.dismiss(scene(app.id)))
        }
        for app in next.apps where !apps.contains(where: { $0.id == app.id }) {
            changes.append(.open(scene(app.id)))
        }
        active = next.active
        autoOpen = next.autoOpen
        apps = next.apps
        // Artwork is optional metadata, never a scene or picker identity.
        var artwork: [String: Data] = [:]
        for (name, png) in (next.icons ?? [:]).prefix(16) {
            artwork[name] = png.isEmpty ? icons[name] : Self.png(png)
        }
        icons = artwork
        // Older hosts have an atlas epoch but no monitor map or arrange command.
        layoutEpoch = next.monitors == nil ? nil : next.epoch
        desktopSize = next.desktopSize
        monitors = next.monitors ?? []
        arrangementError = next.arrangementError
        if let message = next.error, !message.isEmpty {
            error = message
            // A failed put must not strand an app on a headless output.
            for id in returning { changes.append(.open(scene(id))) }
            returning.removeAll()
        }
        if first || next.palette > shortcut || (error != nil && !paletteRequested) {
            shortcut = max(shortcut, next.palette)
            changes.append(requestPalette())
        }
        // Only an edge between observations can raise an existing scene.
        // The first sample after attachment is a baseline. A shortcut, new
        // window or error panel takes precedence over a simultaneous switch.
        if let id = next.focusedOutput, let previous = focusedOutput, id != previous,
           next.error == nil, !apps.isEmpty,
           (id == 0 ? desktopRequested : owners[id] != nil && !returning.contains(id)),
           changes.allSatisfy({ if case .dismiss = $0 { true } else { false } }) {
            changes.append(.raise(id))
        }
        focusedOutput = next.focusedOutput
        if paletteRequested {
            if let entries = next.windows { windows = entries }
            if let entries = next.catalog {
                if !launcherIcons.isEmpty, catalog?.elementsEqual(entries, by: { $0.id == $1.id }) != true {
                    let ids = Set(entries.map(\.id))
                    launcherIcons = launcherIcons.filter { ids.contains($0.key) }
                }
                catalog = entries
                launcherPage = next.launcherIcons.map { !$0.isEmpty }
                if let page = next.launcherIcons, !page.isEmpty {
                    for entry in entries {
                        if let png = page[entry.id] {
                            // Missing data is a completed lookup, not a reason to retry.
                            launcherIcons[entry.id] = Self.png(png) ?? Data()
                        }
                    }
                }
            }
        }
        return changes
    }

    // A replacement scene can appear before the old scene's disappearance.
    // Accept teardown only from the currently mounted instance of this key.
    mutating func appeared(_ key: WorkspaceScene, owner: UUID) -> WorkspaceCommand? {
        guard contains(key), owners[key.id] != owner else { return nil }
        owners[key.id] = owner
        return key.id == 0 ? WorkspaceCommand(op: "palette") : nil
    }

    mutating func disappeared(_ key: WorkspaceScene, owner: UUID) -> WorkspaceCommand? {
        guard owns(key, owner) else { return nil }
        owners[key.id] = nil
        if key.id != 0 {
            returning.insert(key.id)
            return WorkspaceCommand(op: "put", id: key.id)
        }
        paletteRequested = false
        windows = nil
        catalog = nil
        error = nil
        return WorkspaceCommand(op: "hide")
    }

    mutating func disconnect() -> [Change] {
        var changes: [Change] = connected ? [.desktop] : []
        changes += apps.map { Change.dismiss(scene($0.id)) }
        if paletteRequested { changes.append(.dismiss(scene(0))) }
        self = WorkspaceModel()
        return changes
    }
}

enum WindowCurve: Hashable {
    case flat, auto, degrees(Int)

    static let choices: [WindowCurve] = [.flat, .auto, .degrees(60), .degrees(90), .degrees(120)]

    var label: String {
        switch self {
        case .flat: "Flat"
        case .auto: "Auto"
        case .degrees(let value): "\(value)°"
        }
    }

    // Shared Space gives us points, not the wearer's eye position. Use the
    // settled width, with a dead band around the flat ↔ curved transition.
    func angle(width: CGFloat, previous: Int) -> Int {
        switch self {
        case .flat: return 0
        case .degrees(let value): return value
        case .auto:
            guard width >= (previous == 0 ? 800 : 752) else { return 0 }
            return min(120, max(30, Int(((width - 400) / 400 * 6).rounded()) * 5))
        }
    }
}

// visionOS measures the straight line between the resize corners. Linux
// measures the length of the video along the cylinder, not that chord.
struct WorkspaceViewport: Equatable {
    let size: CGSize
    let bend: Int

    var chordFraction: CGFloat {
        guard bend != 0 else { return 1 }
        let half = CGFloat(bend) * .pi / 360
        return sin(half) / half
    }

    var unfolded: CGSize {
        guard bend != 0, size.width > 0 else { return size }
        let width = size.width / chordFraction
        // Scale both axes at the host's width limit, rather than squeezing
        // only the width and bringing the side gaps back on large windows.
        let scale = min(1, 4096 / (1.5 * width))
        return CGSize(width: width * scale, height: size.height * scale)
    }
}

struct WorkspaceResize {
    private var settled: WorkspaceViewport?

    // Ignore initial layout (including restoration), and never derive native
    // geometry from an incoming mode change: that would create a feedback loop.
    mutating func settle(_ viewport: WorkspaceViewport, app: WorkspaceModel.App) -> WorkspaceCommand? {
        guard app.compact != true, viewport.size.width > 0, viewport.size.height > 0 else { return nil }
        defer { settled = viewport }
        guard settled != viewport, settled != nil || viewport.bend != 0 else { return nil }
        return Self.resize(viewport.unfolded, id: app.id, current: [app.width, app.height])
    }

    static func desktop(_ points: CGSize, current: [Int]?, fit: Bool) -> WorkspaceCommand? {
        guard let current, current.count == 2 else { return nil }
        if !fit { return WorkspaceCommand(op: "resize", id: 0, width: 0, height: 0) }
        guard points.width > 0, points.height > 0 else { return nil }
        return resize(points, id: 0, current: current)
    }

    private static func resize(_ points: CGSize, id: Int, current: [Int]) -> WorkspaceCommand? {
        func pixels(_ length: CGFloat, _ limits: ClosedRange<Int>) -> Int {
            let even = Int((length * 0.75).rounded()) * 2
            return min(limits.upperBound, max(limits.lowerBound, even))
        }
        let width = pixels(points.width, 640...4096)
        let height = pixels(points.height, 360...2304)
        guard width != current[0] || height != current[1] else { return nil }
        return WorkspaceCommand(op: "resize", id: id, width: width, height: height)
    }
}

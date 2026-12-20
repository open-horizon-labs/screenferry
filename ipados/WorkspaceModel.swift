import Foundation
import CoreGraphics

// Only this key goes through SwiftUI's scene restoration, never a title, a
// catalog entry or a Linux address. Zero names the palette, not an app.
struct WorkspaceScene: Codable, Hashable {
    let session: UUID
    let id: Int
    var group: String { id == 0 ? "palette" : "app" }
}

struct WorkspaceCommand: Encodable, Equatable {
    let op: String
    var id: Int?
    var app: String?
    var window: String?
    var width: Int?
    var height: Int?
}

struct WorkspaceModel {
    struct App: Decodable, Identifiable {
        let id: Int
        let title: String
        let width, height: Int
    }

    struct Window: Decodable, Identifiable {
        let id, title, name: String
    }

    struct Launcher: Decodable, Identifiable {
        let id, name: String
    }

    // The viewer consumes the atlas geometry. Window lifetimes are independent
    // of the frame epoch: titles, search results and focus can change within it.
    private struct Snapshot: Decodable {
        let active: Bool
        let apps: [App]
        let palette: Int
        let error: String?
        let windows: [Window]?
        let catalog: [Launcher]?
    }

    enum Change: Equatable {
        case open(WorkspaceScene)
        case dismiss(WorkspaceScene)
    }

    static let capacity = 8
    let session = UUID()
    private(set) var active = false
    private(set) var apps: [App] = []
    private(set) var windows: [Window]?
    private(set) var catalog: [Launcher]?
    private(set) var paletteRequested = false
    private(set) var searchRequest = 0
    var error: String?
    private var shortcut = 0
    private var owners: [Int: UUID] = [:]
    private var returning = Set<Int>()

    func scene(_ id: Int) -> WorkspaceScene { WorkspaceScene(session: session, id: id) }

    func contains(_ key: WorkspaceScene) -> Bool {
        key.session == session && (key.id == 0 ? paletteRequested : apps.contains { $0.id == key.id })
    }

    func owns(_ key: WorkspaceScene, _ owner: UUID) -> Bool {
        contains(key) && owners[key.id] == owner
    }

    mutating func requestPalette() -> Change {
        paletteRequested = true
        searchRequest += 1
        return .open(scene(0))
    }

    mutating func receive(_ data: Data) -> [Change] {
        guard let next = try? JSONDecoder().decode(Snapshot.self, from: data),
              next.apps.count <= Self.capacity,
              next.apps.allSatisfy({ (1...65535).contains($0.id) }),
              Set(next.apps.map(\.id)).count == next.apps.count else { return [] }

        var changes: [Change] = []
        for app in apps where !next.apps.contains(where: { $0.id == app.id }) {
            owners[app.id] = nil
            returning.remove(app.id)
            changes.append(.dismiss(scene(app.id)))
        }
        for app in next.apps where !apps.contains(where: { $0.id == app.id }) {
            changes.append(.open(scene(app.id)))
        }
        active = next.active
        apps = next.apps
        if let message = next.error, !message.isEmpty {
            error = message
            // A failed put must not strand an app on a headless output.
            for id in returning { changes.append(.open(scene(id))) }
            returning.removeAll()
        }
        if next.palette > shortcut || (error != nil && !paletteRequested) {
            shortcut = max(shortcut, next.palette)
            changes.append(requestPalette())
        }
        if paletteRequested {
            if let entries = next.windows { windows = entries }
            if let entries = next.catalog { catalog = entries }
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
        var changes = apps.map { Change.dismiss(scene($0.id)) }
        if paletteRequested { changes.append(.dismiss(scene(0))) }
        self = WorkspaceModel()
        return changes
    }
}

struct WorkspaceResize {
    private var settled: CGSize?

    // Ignore initial layout (including restoration), and never derive native
    // geometry from an incoming mode change: that would create a feedback loop.
    mutating func settle(_ points: CGSize, app: WorkspaceModel.App) -> WorkspaceCommand? {
        guard points.width > 0, points.height > 0 else { return nil }
        defer { settled = points }
        guard let previous = settled, previous != points else { return nil }
        func pixels(_ length: CGFloat, _ limits: ClosedRange<Int>) -> Int {
            let even = Int((length * 0.75).rounded()) * 2
            return min(limits.upperBound, max(limits.lowerBound, even))
        }
        let width = pixels(points.width, 640...4096)
        let height = pixels(points.height, 360...2304)
        guard width != app.width || height != app.height else { return nil }
        return WorkspaceCommand(op: "resize", id: app.id, width: width, height: height)
    }
}

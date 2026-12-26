import SwiftUI

struct SessionState: Equatable {
    var ready = false
    var quality = 100
    var shape = 0
    var syncing = false
    var fleet = false
    var appInput = true
}

// A throughput sample shouldn't refilter the launcher or redraw every scene.
@MainActor
final class ConnectionInfo: ObservableObject {
    @Published var summary = ""
}

@MainActor
final class Workspace: ObservableObject {
    let viewer: Viewer
    let connection = ConnectionInfo()
    @Published var session = SessionState()
    @Published private(set) var model = WorkspaceModel()
    @Published var notice: String?
    @Published var desktopCurve: WindowCurve = .flat
    @Published var desktopBend = 0
    var curved: Bool { desktopBend != 0 }
    @Published var desktopMounted = false
    var desktopVisible: Bool { desktopMounted && model.desktopRequested }

    // Use a mounted host even if the user closed the desktop.
    fileprivate struct Host {
        weak var anchor: UIView?
        let open: OpenWindowAction
        let dismiss: DismissWindowAction
    }
    fileprivate var flat: Host?
    fileprivate var children: [UUID: Host] = [:]
    private(set) var routes = WindowRoutes()
    private var focusRelay = FocusRelay()
    private var host: Host? {
        if flat?.anchor?.window != nil { return flat }
        // A native close can remove the desktop before its app windows.
        return children.values.first { $0.anchor?.window != nil }
    }

    init(viewer: Viewer) { self.viewer = viewer }

    func receive(_ data: Data) {
        let needsVisibility = viewer.fleetSpatial && model.desktopVisibility == nil
        apply(model.receive(data))
        // Fleet desktops have no global shortcuts handshake. Tell Linux about
        // the initially hidden desktop as soon as visibility is supported.
        if needsVisibility { send(model.desktopVisibility) }
    }
    func disconnect() {
        notice = nil
        apply(model.disconnect())
        routes = WindowRoutes()
        focusRelay = FocusRelay()
    }
    func openPalette() { apply([model.requestPalette()]) }

    func selectDesktopCurve(_ choice: WindowCurve) {
        if case .degrees(let angle) = choice {
            UserDefaults.standard.set(angle, forKey: "curveDegrees")
        }
        desktopCurve = choice
    }

    func desktopAppeared() {
        desktopMounted = true
        if model.connected && !model.desktopRequested {
            openPalette()
            if model.paletteMounted { host?.dismiss(id: "desktop") }
        }
    }

    func desktopDisappeared() {
        desktopMounted = false
        if model.desktopRequested {
            model.closeDesktop()
            send(model.desktopVisibility)
        }
    }

    fileprivate func closeDesktop(_ dismiss: DismissWindowAction) {
        guard model.connected, model.paletteMounted else { return }
        viewer.spatial?.closeCurve()
        model.closeDesktop()
        send(model.desktopVisibility)
        dismiss(id: "desktop")
    }

    fileprivate func showDesktop(_ open: OpenWindowAction) {
        open(id: "desktop", value: DesktopScene.main)
    }

    private func apply(_ changes: [WorkspaceModel.Change]) {
        let host = self.host
        for change in changes {
            switch change {
            case .invalidSnapshot:
                if viewer.fleetSpatial { viewer.rejectWorkspace() }
            case .open(let key):
                guard let host else { continue }
                let group = routes.open(key)
                let source = model.apps.first(where: { $0.id == key.id })?.opener
                let opener = source.flatMap { id in
                    children.first { model.owns(model.scene(id), $0.key) && $0.value.anchor?.window != nil }?.value
                }
                (opener ?? host).open(id: group, value: key)
            case .raise(let id):
                raiseExisting(id)
            case .dismiss(let key):
                if let group = routes.dismiss(key) { host?.dismiss(id: group, value: key) }
            case .enableShortcuts:
                guard !viewer.fleetSpatial else { continue }
                send(WorkspaceCommand(op: "shortcuts"))
                send(model.desktopVisibility)
                send(model.edgePreference(UserDefaults.standard.bool(forKey: "edgeResistance")))
            case .desktop:
                if model.connected {
                    send(model.desktopVisibility)
                    send(WorkspaceCommand(op: "focus", id: 0))
                }
                if let host, UIApplication.shared.applicationState != .background { showDesktop(host.open) }
            }
        }
    }

    private func raiseExisting(_ id: Int) {
        guard UIApplication.shared.applicationState == .active else { return }
        if id == 0 {
            // Desktop is a separate scene. WorkspaceScene(0) is the palette.
            guard desktopVisible, let flat, flat.anchor?.window != nil, focusRelay.shouldRaise(id) else { return }
            showDesktop(flat.open)
        } else {
            let key = model.scene(id)
            guard let group = routes.existingGroup(for: key),
                  let target = children.first(where: { model.owns(key, $0.key) })?.value,
                  target.anchor?.window != nil, focusRelay.shouldRaise(id) else { return }
            target.open(id: group, value: key)
        }
    }

    func resizeDesktop(_ points: CGSize, fit: Bool) {
        send(WorkspaceResize.desktop(points, current: model.desktopSize, fit: fit))
    }

    func arrange(_ command: WorkspaceCommand) {
        guard command.epoch == model.layoutEpoch else { return }
        send(command)
    }

    private func send(_ command: WorkspaceCommand?) {
        guard let command, !viewer.fleetSpatial || command.allowedOnFleet(in: model),
              let data = try? JSONEncoder().encode(command) else { return }
        if command.op == "focus", let id = command.id { focusRelay.sentFocus(id) }
        viewer.workspaceCommand(data)
    }

    fileprivate func appeared(_ key: WorkspaceScene, owner: UUID) {
        send(model.appeared(key, owner: owner))
        if key.id != 0 && model.owns(key, owner) { viewer.appMounted() }
        // The key notification can precede both the anchor and scene ownership.
        if key.id != 0, children[owner]?.anchor?.window?.isKeyWindow == true {
            becameKey((key, owner))
        }
    }

    fileprivate func disappeared(_ key: WorkspaceScene, owner: UUID) {
        send(model.disappeared(key, owner: owner))
    }

    fileprivate func becameKey(_ app: (WorkspaceScene, UUID)?) {
        guard !model.apps.isEmpty else { return }
        if let (key, owner) = app {
            guard model.owns(key, owner), focusRelay.shouldForwardKey(key.id) else { return }
            send(WorkspaceCommand(op: "focus", id: key.id))
        } else if desktopVisible, focusRelay.shouldForwardKey(0) {
            send(WorkspaceCommand(op: "focus", id: 0))
        }
    }

    fileprivate func perform(_ command: WorkspaceCommand, from key: WorkspaceScene, owner: UUID) {
        guard model.owns(key, owner) else { return }
        if key.id == 0 && command.op != "launcherIcons" { model.error = nil }
        if command.op == "focus", command.id == 0 {
            apply([model.requestDesktop()])
        } else {
            send(command)
            if command.op == "focus", let id = command.id, model.contains(model.scene(id)) {
                apply([.open(model.scene(id))])
            }
        }
    }
}

// Track actual key-window changes, not gaze, view construction, or every
// foreground scene becoming active together when the headset wakes up.
struct WorkspaceAnchor: UIViewRepresentable {
    let workspace: Workspace
    var app: (WorkspaceScene, UUID)?
    @Environment(\.openWindow) private var open
    @Environment(\.dismissWindow) private var dismiss

    final class Marker: UIView {
        var focus: (() -> Void)?
        var detach: (() -> Void)?
        override func didMoveToWindow() {
            super.didMoveToWindow()
            if window?.isKeyWindow == true { focus?() }
        }
        @objc func becameKey(_ note: Notification) {
            if let window, window === note.object as? UIWindow { focus?() }
        }
    }

    func makeUIView(context: Context) -> Marker {
        let marker = Marker()
        marker.isUserInteractionEnabled = false
        if app?.0.id != 0 {
            marker.focus = { [weak workspace, app] in workspace?.becameKey(app) }
        }
        NotificationCenter.default.addObserver(marker, selector: #selector(Marker.becameKey(_:)),
                                               name: UIWindow.didBecomeKeyNotification, object: nil)
        let host = Workspace.Host(anchor: marker, open: open, dismiss: dismiss)
        if let (_, owner) = app {
            workspace.children[owner] = host
            marker.detach = { [weak workspace] in workspace?.children[owner] = nil }
        } else { workspace.flat = host }
        return marker
    }

    func updateUIView(_ marker: Marker, context: Context) {}
    static func dismantleUIView(_ marker: Marker, coordinator: ()) { marker.detach?() }
}

struct WorkspaceWindow: View {
    @ObservedObject var workspace: Workspace
    let key: WorkspaceScene?
    @State private var owner = UUID()
    @Environment(\.openWindow) private var open
    @Environment(\.dismissWindow) private var dismissWindow
    @Environment(\.dismiss) private var dismiss

    var body: some View {
        if let key, workspace.model.contains(key) {
            Group {
                if key.id == 0 {
                    Palette(workspace: workspace) { command in
                        workspace.perform(command, from: key, owner: owner)
                    }
                } else {
                    AppWindow(workspace: workspace, key: key, owner: owner)
                        .background {
                            if #available(visionOS 26, *) {
                                LayoutSampler(workspace: workspace, window: key.id, owner: owner)
                            }
                        }
                }
            }
            .id(key)
            .background { WorkspaceAnchor(workspace: workspace, app: (key, owner)) }
            .onAppear {
                workspace.appeared(key, owner: owner)
                // Retire the connection picker only after its replacement has
                // mounted. A delayed panel must not close a requested Desktop.
                if key.id == 0, !workspace.model.desktopRequested, workspace.desktopMounted {
                    dismissWindow(id: "desktop")
                }
            }
            .onDisappear {
                if key.id != 0, workspace.model.owns(key, owner), !workspace.model.desktopRequested,
                   !workspace.model.paletteRequested, workspace.model.apps.count == 1,
                   UIApplication.shared.applicationState == .active {
                    workspace.openPalette()
                }
                workspace.disappeared(key, owner: owner)
            }
        } else {
            // visionOS can decline to dismiss the last scene. A delayed open
            // or restored scene must still provide a way back to the picker.
            Button("Open Screenferry", systemImage: "desktopcomputer") {
                workspace.showDesktop(open)
                dismiss()
            }
            .onAppear { dismiss() }
        }
    }
}

private struct AppSurface: UIViewRepresentable {
    let viewer: Viewer
    let id: Int
    let owner: UUID
    var curve: CurveRenderer? = nil
    func makeUIView(context: Context) -> UIView { viewer.appSurface(id, owner: owner, curve: curve) }
    func updateUIView(_ view: UIView, context: Context) {}
}

private struct CurvedApp: View {
    let viewer: Viewer
    let id: Int
    let owner: UUID
    let bend: Int
    let failed: (String) -> Void
    @StateObject private var renderer = CurveRenderer()

    var body: some View {
        CurvedSurface(renderer: renderer, viewer: viewer, app: id, bend: bend, owner: owner)
            .background { AppSurface(viewer: viewer, id: id, owner: owner, curve: renderer).allowsHitTesting(false) }
            .onAppear { renderer.onFailure = failed }
            .onDisappear { renderer.onFailure = nil }
    }
}

private struct AppWindow: View {
    let workspace: Workspace
    let key: WorkspaceScene
    let owner: UUID
    @State private var resize = WorkspaceResize()
    @Environment(\.appearsActive) private var active
    @State private var revealed = true
    @State private var choice: WindowCurve = .flat
    @State private var bend = 0
    @State private var failure: String?
    private var app: WorkspaceModel.App? { workspace.model.apps.first { $0.id == key.id } }

    var body: some View {
        GeometryReader { geometry in
            let size = geometry.size
            let viewport = WorkspaceViewport(size: size, bend: choice.angle(width: size.width, previous: bend))
            Group {
                if bend == 0 {
                    AppSurface(viewer: workspace.viewer, id: key.id, owner: owner)
                } else {
                    CurvedApp(viewer: workspace.viewer, id: key.id, owner: owner, bend: bend) { reason in
                        choice = .flat
                        bend = 0
                        failure = reason
                    }
                }
            }
            .frame(width: size.width, height: size.height)
            .task(id: viewport) {
                do { try await Task.sleep(for: .milliseconds(280)) } catch { return }
                bend = viewport.bend
                guard let app = workspace.model.apps.first(where: { $0.id == key.id }),
                      let request = resize.settle(viewport, app: app) else { return }
                workspace.perform(request, from: key, owner: owner)
            }
        }
        // Keep the system's rounded corners outside the Linux picture. The
        // geometry reader, renderer and input surface all see the same inset.
        .padding(SFDesktopInset())
        .ornament(attachmentAnchor: .scene(.top), contentAlignment: .bottom) {
            WindowTools(choice: $choice, active: active, revealed: $revealed, windowName: app?.displayName,
                        windowIcon: app?.name.flatMap { workspace.model.icons[$0] }, apps: workspace.openPalette)
        }
        .overlay {
            if let failure {
                Text(failure).padding().glassBackgroundEffect()
                    .task { try? await Task.sleep(for: .seconds(4)); self.failure = nil }
            }
        }
    }
}

struct WindowIcon: View {
    let data: Data?
    var desktop = false
    private static let cache: NSCache<NSData, UIImage> = {
        let cache = NSCache<NSData, UIImage>()
        cache.countLimit = 48
        return cache
    }()

    private var image: UIImage? {
        guard let data, !data.isEmpty else { return nil }
        if let cached = Self.cache.object(forKey: data as NSData) { return cached }
        guard let icon = UIImage(data: data) else { return nil }
        Self.cache.setObject(icon, forKey: data as NSData)
        return icon
    }

    var body: some View {
        Group {
            if let image {
                Image(uiImage: image).resizable().scaledToFit()
            } else {
                Image(systemName: desktop ? "desktopcomputer" : "macwindow")
                    .resizable().scaledToFit().padding(4).foregroundStyle(.secondary)
            }
        }
        .accessibilityHidden(true)
    }
}

struct ClipboardMenu: View {
    @ObservedObject var workspace: Workspace

    var body: some View {
        if !workspace.session.fleet {
            Menu {
                Button("Send to Linux", systemImage: "arrow.up.doc") { workspace.viewer.copyToLinux() }
                Button("Receive from Linux", systemImage: "arrow.down.doc") { workspace.viewer.copyFromLinux() }
                if workspace.session.syncing {
                    Button("Stop Syncing", systemImage: "pause") { workspace.viewer.syncClipboard(false) }
                }
            } label: {
                Label(workspace.session.syncing ? "Clipboard · Syncing" : "Clipboard",
                      systemImage: workspace.session.syncing ? "arrow.triangle.2.circlepath" : "doc.on.clipboard")
            }
            .disabled(!workspace.session.ready)
        }
    }
}

struct ConnectionSummary: View {
    @ObservedObject private var connection: ConnectionInfo
    @AppStorage("showStats") private var showStats = true
    private let desktopSize: [Int]?

    init(workspace: Workspace) {
        connection = workspace.connection
        desktopSize = workspace.desktopVisible ? workspace.model.desktopSize : nil
    }

    var body: some View {
        if showStats && !connection.summary.isEmpty {
            let text = desktopSize.map { "\(connection.summary) · \($0[0])×\($0[1])" } ?? connection.summary
            Text(text).font(.footnote).monospacedDigit().foregroundStyle(.secondary)
                .accessibilityLabel("Connection: \(text)")
        }
    }
}

struct SessionPreferences: View {
    @ObservedObject var workspace: Workspace
    @AppStorage("pinchPointer") private var click = false
    @AppStorage("pinchScroll") private var scroll = true
    @AppStorage("sharePointer") private var share = false
    @AppStorage("showStats") private var stats = true
    @State private var confirmDisconnect = false
    @State private var requestedQuality: Int?

    var body: some View {
        Section {
            Toggle("Pinch to click", isOn: $click)
            Toggle("Pinch and drag to scroll", isOn: $scroll)
            Toggle("Share pointer", isOn: $share)
        } header: { Text("Input") } footer: {
            Text(workspace.session.fleet
                 ? (workspace.session.appInput ? "Input goes only to individual Linux windows. Desktop is view only."
                    : "Reconnect with input to use pinch or trackpad gestures.")
                 : "Use a Bluetooth mouse or trackpad connected to Vision Pro across Linux windows and Desktop.")
        }
        .disabled(!workspace.session.appInput)
        .onChange(of: [click, scroll, share, stats]) { workspace.viewer.applyPreferences() }

        if !workspace.session.fleet {
            Section {
                Toggle("Sync clipboard", isOn: Binding(get: { workspace.session.syncing }, set: workspace.viewer.syncClipboard))
            } header: { Text("Clipboard") } footer: {
                Text("Share newly copied text both ways for this connection, including passwords.")
            }
        }

        Section {
            Picker("Resolution", selection: Binding(get: { workspace.session.quality }, set: { requestedQuality = $0 })) {
                Text("Native").tag(100)
                Text("75%").tag(75)
                Text("50%").tag(50)
            }
            .pickerStyle(.menu)
            .disabled(workspace.session.fleet)
            .confirmationDialog("Change stream resolution?", isPresented: Binding(
                get: { requestedQuality != nil }, set: { if !$0 { requestedQuality = nil } }
            ), titleVisibility: .visible, presenting: requestedQuality) { percent in
                Button("Reconnect at \(percent)%") { workspace.viewer.requestQuality(percent) }
            } message: { _ in
                Text("This briefly interrupts all Linux windows, not just Desktop.")
            }
            Toggle("Connection stats", isOn: $stats)
            ConnectionSummary(workspace: workspace)
        } header: { Text("Shared stream") }

        Section {
            Button("Disconnect", role: .destructive) { confirmDisconnect = true }
                .confirmationDialog("Disconnect from Linux?", isPresented: $confirmDisconnect, titleVisibility: .visible) {
                    Button("Disconnect", role: .destructive) { workspace.viewer.disconnectSession() }
                } message: {
                    Text("End this session and return your windows to Linux. The apps keep running.")
                }
        }
    }
}

private struct WorkspaceSettings: View {
    @ObservedObject var workspace: Workspace
    let send: (WorkspaceCommand) -> Void
    @AppStorage("edgeResistance") private var edges = false
    @Environment(\.dismiss) private var dismiss

    var body: some View {
        NavigationStack {
            Form {
                if !workspace.session.fleet {
                    Section {
                        if let automatic = workspace.model.autoOpen {
                            Toggle("Open new Linux windows in space", isOn: Binding(get: { automatic }, set: {
                                send(WorkspaceCommand(op: "autoOpen", enabled: $0))
                            }))
                        } else {
                            Text("Update the Linux host to change automatic opening independently.")
                        }
                    } header: { Text("Window placement") } footer: {
                        if workspace.model.autoOpen != nil {
                            Text(workspace.model.active
                                 ? "Only affects future windows. You can still use Bring Here and New Window."
                                 : "Starts when you bring or launch a window. You can still open windows manually.")
                        }
                    }
                    if let enabled = workspace.model.edgeResistance {
                        Section {
                            Toggle("Edge resistance", isOn: Binding(get: { enabled }, set: { value in
                                edges = value
                                if let command = workspace.model.edgePreference(value) { send(command) }
                            }))
                        } header: { Text("Linux pointer") } footer: {
                            Text("Catch the pointer at window edges. Push through or swipe quickly to cross.")
                        }
                    }
                }
                SessionPreferences(workspace: workspace)
            }
            .disabled(!workspace.session.ready)
            .frame(minWidth: 480, minHeight: 420)
            .navigationTitle("Workspace Settings")
            .toolbar { ToolbarItem(placement: .confirmationAction) { Button("Done") { dismiss() } } }
        }
    }
}

private struct LauncherGrid: View {
    let results: WorkspaceModel.Results
    let icons: [String: Data]
    let primary: WorkspaceCommand?
    let send: (WorkspaceCommand) -> Void
    @ScaledMetric(relativeTo: .caption) private var cellWidth = 104.0

    var body: some View {
        LazyVGrid(columns: [GridItem(.adaptive(minimum: cellWidth), spacing: 8)], spacing: 12) {
            ForEach(results.launchers) { launcher in
                let command = WorkspaceCommand(op: "launch", app: launcher.id)
                Button { send(command) } label: {
                    VStack(spacing: 6) {
                        WindowIcon(data: icons[launcher.id]).frame(width: 54, height: 54)
                        Text(launcher.name).font(.caption).lineLimit(2, reservesSpace: true)
                            .multilineTextAlignment(.center)
                    }
                    .padding(.vertical, 8).frame(maxWidth: .infinity)
                    .overlay(alignment: .topTrailing) {
                        if primary == command { Image(systemName: "return").font(.caption).foregroundStyle(.secondary) }
                    }
                    .contentShape(RoundedRectangle(cornerRadius: 16))
                }
                .buttonStyle(.plain)
                .hoverEffect(.highlight)
                .accessibilityLabel("Open a new \(launcher.name) window")
                .help(launcher.name)
                .disabled(results.full)
            }
        }
    }
}

private struct Palette: View {
    @ObservedObject var workspace: Workspace
    private var model: WorkspaceModel { workspace.model }
    @Environment(\.dismissWindow) private var dismissWindow
    let send: (WorkspaceCommand) -> Void
    @State private var query = ""
    @State private var launching = false
    @FocusState private var searching: Bool
    @State private var settings = false
    @State private var desktopSettings = false
    @State private var putAll = false
    @AppStorage("followWindows") private var follow = true

    var body: some View {
        let term = query.trimmingCharacters(in: .whitespacesAndNewlines)
        let results = model.results(matching: term, launching: launching)
        let fleet = workspace.session.fleet
        let showGrid = !fleet && (launching || !term.isEmpty)
        let iconRequest = fleet ? nil : model.launcherIconRequest(for: showGrid ? results.launchers : [])
        VStack(spacing: 12) {
            HStack {
                Text("Spatial Workspace").font(.title2).fontWeight(.semibold).accessibilityAddTraits(.isHeader)
                Spacer()
                if #available(visionOS 26, *), model.apps.count + (workspace.desktopVisible ? 1 : 0) >= 2 {
                    ArrangementButton(workspace: workspace)
                        .labelStyle(.iconOnly)
                        .help("Arrangement")
                        .accessibilityValue(follow ? "Following windows" : "Following paused")
                        .overlay(alignment: .topTrailing) {
                            if model.arrangementError != nil || !follow {
                                Image(systemName: model.arrangementError != nil ? "exclamationmark.triangle.fill" : "pause.circle.fill")
                                    .font(.caption).allowsHitTesting(false).accessibilityHidden(true)
                            }
                        }
                }
                Button { send(WorkspaceCommand(op: "refresh")) } label: {
                    Label("Refresh", systemImage: "arrow.clockwise").labelStyle(.iconOnly)
                        .frame(minWidth: 44, minHeight: 44).contentShape(Rectangle())
                }
                .help("Refresh Linux windows and apps")
                Button { settings = true } label: {
                    Label("Workspace Settings", systemImage: "gearshape").labelStyle(.iconOnly)
                        .frame(minWidth: 44, minHeight: 44).contentShape(Rectangle())
                }
                .help("Workspace Settings")
            }
            if !fleet {
                Picker("Browse", selection: $launching) {
                    Text("Windows").tag(false)
                    Text("New Window").tag(true)
                }
                .pickerStyle(.segmented)
                .accessibilityLabel("Browse")
            }
            HStack {
                TextField(fleet ? "Search windows" : launching ? "Search apps" : "Search windows and apps", text: $query)
                    .textFieldStyle(.roundedBorder)
                    .focused($searching)
                    .autocorrectionDisabled()
                    .submitLabel(.go)
                    .onSubmit {
                        if !term.isEmpty, let command = results.primary { send(command) }
                    }
                if !query.isEmpty {
                    Button("Clear search", systemImage: "xmark.circle.fill") { query = "" }.labelStyle(.iconOnly)
                }
            }
            List {
                if let notice = workspace.notice {
                    Text(notice).font(.callout).accessibilityAddTraits(.updatesFrequently)
                }
                if let error = model.error {
                    Label(error, systemImage: "exclamationmark.triangle")
                }
                if let error = model.arrangementError {
                    Label("Arrangement: \(error)", systemImage: "rectangle.3.group")
                }
                if results.full {
                    Text("8 of 8 windows in space. Put one away to bring another.")
                }
                if !results.apps.isEmpty {
                    Section {
                        ForEach(results.apps) { app in
                            HStack {
                                let command = WorkspaceCommand(op: "focus", id: app.id)
                                Button { send(command) } label: {
                                    windowLabel(app.displayName, icon: app.name, title: app.title, action: nil,
                                                primary: !term.isEmpty && results.primary == command)
                                }
                                .tint(.primary)
                                .accessibilityHint("Focus this window")
                                Button("Put Away") { send(WorkspaceCommand(op: "put", id: app.id)) }
                                    .accessibilityLabel("Return \(app.windowTitle) to Linux")
                            }
                            .buttonStyle(.borderless)
                        }
                    } header: {
                        HStack {
                            Text("In Space · \(results.apps.count)")
                            Spacer()
                            if model.apps.count > 1 && term.isEmpty {
                                Button("Put All Away") { putAll = true }
                                    .confirmationDialog("Return all \(model.apps.count) windows to Linux?",
                                                        isPresented: $putAll, titleVisibility: .visible) {
                                        Button("Put All Away") { send(fleet ? WorkspaceCommand(op: "putAll") : model.putAll()) }
                                    } message: { Text("Your Linux apps keep running.") }
                            }
                        }
                    }
                }
                if !results.windows.isEmpty {
                    Section("Available Windows") {
                        ForEach(results.windows) { window in
                            let command = WorkspaceCommand(op: "bring", window: window.id)
                            Button { send(command) } label: {
                                windowLabel(window.label ?? window.name, icon: window.name, title: window.title, action: "Bring Here",
                                            primary: !term.isEmpty && results.primary == command)
                            }
                            .disabled(results.full)
                        }
                    }
                }
                if showGrid && !results.launchers.isEmpty {
                    Section {
                        LauncherGrid(results: results, icons: model.launcherIcons,
                                     primary: term.isEmpty ? nil : results.primary, send: send)
                            .listRowInsets(EdgeInsets()).listRowSeparator(.hidden)
                    } header: {
                        if !launching { Text("New Window") }
                    }
                }
                if model.windows == nil || (!fleet && model.catalog == nil) {
                    if model.error == nil { ProgressView(fleet ? "Loading Linux windows…" : "Loading Linux windows and apps…") }
                } else if results.apps.isEmpty && results.windows.isEmpty && (!showGrid || results.launchers.isEmpty) {
                    if !term.isEmpty {
                        Text(launching ? "No matching apps." : "No matches. Try another name or window title.")
                            .foregroundStyle(.secondary)
                    } else if fleet {
                        Text("No Linux windows available. Open an app on this workspace, then refresh.")
                    } else if launching {
                        Text("No apps available. Refresh to check again.").foregroundStyle(.secondary)
                    } else {
                        Button("Open a New Window", systemImage: "square.grid.3x3.fill") { launching = true }
                    }
                }
            }
            .listStyle(.plain)
            .id(launching)
            .onChange(of: iconRequest, initial: true) {
                if let iconRequest { send(iconRequest) }
            }
            Divider()
            ViewThatFits(in: .horizontal) {
                HStack { desktopAction; Spacer(); ClipboardMenu(workspace: workspace) }
                VStack { desktopAction; ClipboardMenu(workspace: workspace) }
            }
            ConnectionSummary(workspace: workspace)
        }
        .padding(24)
        .disabled(!workspace.session.ready)
        .sheet(isPresented: $settings) { WorkspaceSettings(workspace: workspace, send: send) }
        .popover(isPresented: $desktopSettings) { DesktopSettings(workspace: workspace) }
        .onChange(of: model.searchRequest, initial: true) {
            searching = false
            launching = false
            query = ""
        }
    }

    @ViewBuilder private var desktopAction: some View {
        if model.desktopRequested {
            Menu {
                Button("Focus Desktop") { send(WorkspaceCommand(op: "focus", id: 0)) }
                Button("Desktop Settings") { desktopSettings = true }
                Button("Close Desktop") { workspace.closeDesktop(dismissWindow) }
            } label: { Label("Desktop", systemImage: "desktopcomputer") }
        } else {
            Button("Open Desktop", systemImage: "desktopcomputer") { send(WorkspaceCommand(op: "focus", id: 0)) }
        }
    }

    private var returnHint: some View {
        Image(systemName: "return").foregroundStyle(.secondary).accessibilityLabel("Default search result")
    }

    private func windowLabel(_ name: String, icon: String?, title: String, action: String?, primary: Bool) -> some View {
        HStack(spacing: 12) {
            WindowIcon(data: icon.flatMap { model.icons[$0] }).frame(width: 36, height: 36)
            VStack(alignment: .leading) {
                Text(name).lineLimit(2).truncationMode(.middle)
                if !title.isEmpty && title != name {
                    Text(title).font(.subheadline).foregroundStyle(.secondary).lineLimit(2).truncationMode(.middle)
                }
            }
            Spacer()
            if primary { returnHint }
            if let action { Text(action) }
        }
        .frame(minHeight: 48).contentShape(Rectangle())
    }
}

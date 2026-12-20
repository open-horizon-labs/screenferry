import SwiftUI

@MainActor
final class Workspace: ObservableObject {
    let viewer: Viewer
    @Published private(set) var model = WorkspaceModel()
    @Published var notice: String?
    @Published var curved = false
    @Published var desktopVisible = false
    private var curveRequested = false

    // pushWindow hides the flat scene. Use actions from the visible scene,
    // without ever opening a second copy of the desktop's view controller.
    fileprivate struct Host {
        weak var anchor: UIView?
        let open: OpenWindowAction
        let dismiss: DismissWindowAction
    }
    fileprivate var flat: Host?
    fileprivate var curve: Host?
    fileprivate var children: [UUID: Host] = [:]
    private var host: Host? {
        if curve?.anchor?.window != nil { return curve }
        if flat?.anchor?.window != nil { return flat }
        // A native close can remove the desktop before its app windows.
        return children.values.first { $0.anchor?.window != nil }
    }

    init(viewer: Viewer) { self.viewer = viewer }

    func receive(_ data: Data) { apply(model.receive(data)) }
    func disconnect() {
        curveRequested = false
        notice = nil
        apply(model.disconnect())
    }
    func openPalette() { apply([model.requestPalette()]) }

    func desktopAppeared() {
        desktopVisible = true
        if curveRequested {
            flatReady()
        } else if model.connected {
            openPalette()
        }
    }

    // A replacement broker has no app crops. Give its first frame a drawable
    // before the normal post-presentation workspace handshake can run.
    func restoreForFirstFrame() {
        guard !curved, let host else { return }
        showDesktop(host.open)
    }

    func restoreDesktopForCurve() {
        guard let host else { return }
        curveRequested = true
        showDesktop(host.open)
    }

    func flatReady() {
        guard curveRequested else { return }
        DispatchQueue.main.async { [weak self] in
            guard let self, curveRequested, model.connected, viewer.viewIfLoaded?.window != nil else { return }
            curveRequested = false
            viewer.spatial?.openCurve()
        }
    }

    fileprivate func showDesktop(_ open: OpenWindowAction) {
        if let session = curve?.anchor?.window?.windowScene?.session {
            UIApplication.shared.activateSceneSession(for: UISceneSessionActivationRequest(session: session))
        } else {
            // The same value reactivates the existing group member, or makes
            // a new one if its scene session was discarded.
            open(id: "desktop", value: DesktopScene.main)
        }
    }

    private func apply(_ changes: [WorkspaceModel.Change]) {
        guard let host else { return }
        for change in changes {
            switch change {
            case .open(let key): host.open(id: key.group, value: key)
            case .dismiss(let key): host.dismiss(id: key.group, value: key)
            case .enableShortcuts: send(WorkspaceCommand(op: "shortcuts"))
            case .desktop:
                if model.connected { send(WorkspaceCommand(op: "focus", id: 0)) }
                if UIApplication.shared.applicationState != .background { showDesktop(host.open) }
            }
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
        guard let command, let data = try? JSONEncoder().encode(command) else { return }
        viewer.workspaceCommand(data)
    }

    fileprivate func appeared(_ key: WorkspaceScene, owner: UUID) {
        send(model.appeared(key, owner: owner))
    }

    fileprivate func disappeared(_ key: WorkspaceScene, owner: UUID) {
        send(model.disappeared(key, owner: owner))
    }

    fileprivate func becameKey(_ app: (WorkspaceScene, UUID)?) {
        guard !model.apps.isEmpty else { return }
        if let (key, owner) = app {
            guard model.owns(key, owner) else { return }
            send(WorkspaceCommand(op: "focus", id: key.id))
        } else {
            send(WorkspaceCommand(op: "focus", id: 0))
        }
    }

    fileprivate func perform(_ command: WorkspaceCommand, from key: WorkspaceScene, owner: UUID) {
        guard model.owns(key, owner) else { return }
        if key.id == 0 { model.error = nil }
        send(command)
        guard command.op == "focus", let id = command.id else { return }
        if id != 0 {
            apply([.open(model.scene(id))])
        } else if let host {
            showDesktop(host.open)
        }
    }
}

// Track actual key-window changes, not gaze, view construction, or every
// foreground scene becoming active together when the headset wakes up.
struct WorkspaceAnchor: UIViewRepresentable {
    let workspace: Workspace
    var curved = false
    var app: (WorkspaceScene, UUID)?
    @Environment(\.openWindow) private var open
    @Environment(\.dismissWindow) private var dismiss

    final class Marker: UIView {
        var focus: (() -> Void)?
        var detach: (() -> Void)?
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
        } else if curved { workspace.curve = host }
        else { workspace.flat = host }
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
            .onAppear { workspace.appeared(key, owner: owner) }
            .onDisappear {
                if workspace.model.owns(key, owner), workspace.flat?.anchor?.window == nil,
                   workspace.curve?.anchor?.window == nil, workspace.children.count <= 1,
                   UIApplication.shared.applicationState == .active {
                    workspace.showDesktop(open)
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
    var curve: CurveRenderer? = nil
    func makeUIView(context: Context) -> UIView { viewer.appSurface(id, curve: curve) }
    func updateUIView(_ view: UIView, context: Context) {}
}

private struct CurvedApp: View {
    let viewer: Viewer
    let id: Int
    let bend: Int
    let failed: (String) -> Void
    @StateObject private var renderer = CurveRenderer()

    var body: some View {
        CurvedSurface(renderer: renderer, viewer: viewer, app: id, bend: bend) { EmptyView() }
            .background { AppSurface(viewer: viewer, id: id, curve: renderer).allowsHitTesting(false) }
            .onAppear { renderer.onFailure = failed }
            .onDisappear { renderer.onFailure = nil }
    }
}

private struct AppWindow: View {
    let workspace: Workspace
    let key: WorkspaceScene
    let owner: UUID
    @State private var resize = WorkspaceResize()
    @State private var bend = 0
    @State private var failure: String?

    var body: some View {
        GeometryReader { geometry in
            let size = geometry.size
            Group {
                if bend == 0 {
                    AppSurface(viewer: workspace.viewer, id: key.id)
                        .glassBackgroundEffect()
                } else {
                    CurvedApp(viewer: workspace.viewer, id: key.id, bend: bend) { reason in
                        bend = 0
                        failure = reason
                    }
                }
            }
            .frame(width: size.width, height: size.height)
            .task(id: size) {
                do { try await Task.sleep(for: .milliseconds(280)) } catch { return }
                guard let app = workspace.model.apps.first(where: { $0.id == key.id }),
                      let request = resize.settle(size, app: app) else { return }
                workspace.perform(request, from: key, owner: owner)
            }
        }
        .ornament(attachmentAnchor: .scene(.trailing)) {
            WindowTools(bend: $bend, apps: workspace.openPalette)
                .padding(8).glassBackgroundEffect(in: Capsule()).offset(x: 48)
        }
        .overlay {
            if let failure {
                Text(failure).padding().glassBackgroundEffect()
                    .task { try? await Task.sleep(for: .seconds(4)); self.failure = nil }
            }
        }
    }
}

private struct SessionControls: UIViewRepresentable {
    let viewer: Viewer
    func makeCoordinator() -> Viewer { viewer }
    func makeUIView(context: Context) -> UIStackView {
        let bar = UIStackView()
        bar.distribution = .fillEqually
        bar.spacing = 8
        viewer.mountSessionControls(bar)
        return bar
    }
    func updateUIView(_ view: UIStackView, context: Context) {}
    static func dismantleUIView(_ view: UIStackView, coordinator: Viewer) {
        coordinator.unmountSessionControls(view)
    }
}

private struct Palette: View {
    @ObservedObject var workspace: Workspace
    private var model: WorkspaceModel { workspace.model }
    @AppStorage("curveDegrees") private var bend = 90
    let send: (WorkspaceCommand) -> Void
    @State private var query = ""
    @FocusState private var searching: Bool

    private var full: Bool { model.apps.count >= WorkspaceModel.capacity }
    private var mode: Binding<Bool> {
        Binding(get: { model.active }, set: { send(WorkspaceCommand(op: $0 ? "enter" : "desktop")) })
    }

    var body: some View {
        VStack(spacing: 12) {
            HStack {
                Text("Apps").font(.title)
                Spacer()
                Menu {
                    Button("Flat") { if workspace.curved { workspace.viewer.spatial?.closeCurve() } }
                    ForEach(CurveGeometry.bends, id: \.self) { angle in
                        Button("\(angle)°") {
                            bend = angle
                            if !workspace.curved { workspace.viewer.spatial?.openCurve() }
                        }
                    }
                } label: { Text(workspace.curved ? "\(bend)°" : "Curve") }
                .accessibilityLabel("Desktop curvature")
                Button { send(WorkspaceCommand(op: "focus", id: 0)) } label: {
                    Label("Focus Desktop", systemImage: "desktopcomputer")
                }
                .help("Show Desktop without moving any windows")
                Button { send(WorkspaceCommand(op: "refresh")) } label: {
                    Label("Refresh", systemImage: "arrow.clockwise").labelStyle(.iconOnly)
                }
            }
            SessionControls(viewer: workspace.viewer).frame(height: 60)
            if let notice = workspace.notice {
                Text(notice).font(.callout).accessibilityAddTraits(.updatesFrequently)
            }
            Picker("Workspace", selection: mode) {
                Text("Desktop").tag(false)
                Text("Spatial Workspace").tag(true)
            }
            .pickerStyle(.segmented)
            Text(model.active ? "Linux shortcuts open windows in space. Desktop puts them all back."
                              : "Open an app or bring a window here to start Spatial Workspace.")
                .font(.subheadline).foregroundStyle(.secondary)
                .frame(maxWidth: .infinity, alignment: .leading)
            if let error = model.error {
                Label(error, systemImage: "exclamationmark.triangle")
                    .frame(maxWidth: .infinity, alignment: .leading)
            }
            if full {
                Text("All eight spaces are in use. Put a window away to open another.")
            }
            results
            if #available(visionOS 26, *) {
                ArrangementButton(workspace: workspace).padding(.bottom, 12)
            }
        }
        .padding([.top, .horizontal], 24)
        .onChange(of: model.searchRequest, initial: true) {
            query = ""
            searching = true
        }
    }

    @ViewBuilder private var results: some View {
        let term = query.trimmingCharacters(in: .whitespacesAndNewlines)
        let apps = term.isEmpty ? model.apps : model.apps.filter { $0.title.localizedStandardContains(term) }
        let windows = term.isEmpty ? model.windows : model.windows?.filter {
            $0.title.localizedStandardContains(term) || $0.name.localizedStandardContains(term)
        }
        let launchers = term.isEmpty ? model.catalog : model.catalog?.filter { $0.name.localizedStandardContains(term) }
        HStack {
            TextField("Search apps and windows", text: $query)
                .textFieldStyle(.roundedBorder)
                .focused($searching)
                .autocorrectionDisabled()
                .submitLabel(.go)
                .onSubmit {
                    guard !term.isEmpty else { return }
                    if !full, let launcher = launchers?.first {
                        send(WorkspaceCommand(op: "launch", app: launcher.id))
                    } else if let app = apps.first {
                        send(WorkspaceCommand(op: "focus", id: app.id))
                    } else if !full, let window = windows?.first {
                        send(WorkspaceCommand(op: "bring", window: window.id))
                    }
                }
            if !query.isEmpty {
                Button { query = ""; searching = true } label: {
                    Label("Clear search", systemImage: "xmark.circle.fill").labelStyle(.iconOnly)
                }
            }
        }
        List {
            if !term.isEmpty { newWindows(launchers) }
            if !apps.isEmpty {
                Section {
                    ForEach(apps) { app in
                        HStack {
                            Button { send(WorkspaceCommand(op: "focus", id: app.id)) } label: {
                                HStack {
                                    Text("#\(app.id)").monospacedDigit().foregroundStyle(.secondary)
                                    Text(app.title).lineLimit(2).truncationMode(.middle)
                                    Spacer()
                                }
                                .frame(minHeight: 48).contentShape(Rectangle())
                            }
                            .accessibilityHint("Focus this window")
                            Button("Put Away") { send(WorkspaceCommand(op: "put", id: app.id)) }
                                .accessibilityLabel("Put window \(app.id) back on Desktop")
                        }
                        .buttonStyle(.borderless)
                    }
                } header: {
                    Text("In Space")
                } footer: {
                    Text("Closing a spatial window puts it away. Super+W closes the Linux window.")
                }
            }
            if let windows, !windows.isEmpty {
                Section("On Desktop") {
                    ForEach(windows) { window in
                        Button { send(WorkspaceCommand(op: "bring", window: window.id)) } label: {
                            HStack {
                                VStack(alignment: .leading) {
                                    Text(window.title.isEmpty ? window.name : window.title)
                                        .lineLimit(2).truncationMode(.middle)
                                    if !window.title.isEmpty && window.title != window.name {
                                        Text(window.name).font(.subheadline).foregroundStyle(.secondary)
                                    }
                                }
                                Spacer()
                                Text("Bring Here").fixedSize()
                            }
                        }
                        .disabled(full)
                    }
                }
            }
            if term.isEmpty { newWindows(launchers) }
            if windows == nil || launchers == nil {
                if model.error == nil { ProgressView("Loading Linux apps…") }
            } else if apps.isEmpty && windows?.isEmpty == true && launchers?.isEmpty == true {
                Text(term.isEmpty ? "No apps or windows available. Refresh to check again."
                                  : "No matches. Try another name or window title.")
                    .foregroundStyle(.secondary)
            }
        }
        .listStyle(.plain)
    }

    @ViewBuilder private func newWindows(_ launchers: [WorkspaceModel.Launcher]?) -> some View {
        if let launchers, !launchers.isEmpty {
            Section("New Window") {
                ForEach(launchers) { launcher in
                    Button { send(WorkspaceCommand(op: "launch", app: launcher.id)) } label: {
                        Label(launcher.name, systemImage: "plus")
                    }
                    .disabled(full)
                }
            }
        }
    }
}

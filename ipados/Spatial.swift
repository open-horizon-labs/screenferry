import SwiftUI
import RealityKit
import Metal

// SceneBuilder doesn't support availability branches. Keep the same groups
// on visionOS 2, where the first scene is the default launch destination.
@main
enum Screenferry {
    @MainActor static func main() {
        if #available(visionOS 26, *) { ScreenferryApp.main() }
        else { LegacyApp.main() }
    }
}

@available(visionOS 26, *)
private struct ScreenferryApp: App {
    @StateObject private var desktop = Desktop()
    @StateObject private var probe = LayoutProbe()

    var body: some SwiftUI.Scene {
        MainWindow(desktop: desktop)
            .environmentObject(probe)
            .defaultLaunchBehavior(.presented)
        SecondaryWindows(desktop: desktop)
            .environmentObject(probe)
            .defaultLaunchBehavior(.suppressed)
            .restorationBehavior(.disabled)
    }
}

private struct LegacyApp: App {
    @StateObject private var desktop = Desktop()

    var body: some SwiftUI.Scene {
        MainWindow(desktop: desktop)
        SecondaryWindows(desktop: desktop)
    }
}

private struct MainWindow: SwiftUI.Scene {
    @ObservedObject var desktop: Desktop

    var body: some SwiftUI.Scene {
        WindowGroup(id: "desktop", for: DesktopScene.self) { _ in
            DesktopWindow(desktop: desktop, workspace: desktop.workspace)
                .background { DesktopSizing(desktop: desktop, workspace: desktop.workspace) }
                .background { WorkspaceAnchor(workspace: desktop.workspace) }
                .background {
                    if #available(visionOS 26, *) {
                        LayoutSampler(workspace: desktop.workspace, window: 0, owner: nil)
                    }
                }
                .onAppear { desktop.workspace.desktopAppeared() }
                .onDisappear { desktop.workspace.desktopDisappeared() }
                .handlesExternalEvents(preferring: ["*"], allowing: ["*"])
                .onOpenURL { desktop.viewer.openSpatialWorkspace($0) }
        } defaultValue: { .main }
        .handlesExternalEvents(matching: ["*"])
        .windowStyle(.plain)
        .defaultSize(width: 1280 + 2 * SFDesktopInset(), height: 720 + 2 * SFDesktopInset())
    }
}

private struct SecondaryWindows: SwiftUI.Scene {
    let desktop: Desktop

    var body: some SwiftUI.Scene {
        WindowGroup("Spatial Workspace", id: "palette", for: WorkspaceScene.self) { key in
            WorkspaceWindow(workspace: desktop.workspace, key: key.wrappedValue)
                .id(key.wrappedValue)
                .frame(minWidth: 560, maxWidth: 960, minHeight: 500)
        }
        .defaultSize(width: 680, height: 760)
        .windowResizability(.contentSize)
        .defaultWindowPlacement { _, context in
            if let app = context.windows.first(where: { $0.id?.hasPrefix("app-") == true && $0.phase == .active }) {
                return WindowPlacement(.trailing(app))
            }
            return WindowPlacement()
        }

        // SceneBuilder has no dynamic loop. Declare one placement anchor per
        // concurrent app, not one per launch or per application class.
        appWindow(0)
        appWindow(1)
        appWindow(2)
        appWindow(3)
        appWindow(4)
        appWindow(5)
        appWindow(6)
        appWindow(7)
    }

    private func appWindow(_ slot: Int) -> some SwiftUI.Scene {
        let group = WindowRoutes.group(slot)
        let margins = 2 * SFDesktopInset()
        return WindowGroup("Linux Window", id: group, for: WorkspaceScene.self) { key in
            WorkspaceWindow(workspace: desktop.workspace, key: key.wrappedValue)
                .id(key.wrappedValue)
                .frame(minWidth: 428 + margins, maxWidth: 2730 + margins,
                       minHeight: 240 + margins, maxHeight: 1536 + margins)
        }
        .windowStyle(.plain)
        .defaultSize(width: 960 + margins, height: 600 + margins)
        .windowResizability(.contentSize)
        .defaultWindowPlacement { _, context in
            let visible = context.windows.filter { $0.phase != .background }
            let workspace = desktop.workspace
            let size = workspace.routes.app(for: group, in: workspace.model)?.initialSize.map {
                CGSize(width: $0.width + margins, height: $0.height + margins)
            }
            let placement = workspace.routes.placement(for: group, in: workspace.model,
                                                       visible: Set(visible.compactMap(\.id)))
            let position: WindowPlacement.Position?
            switch placement {
            case .leading(let id): position = visible.first { $0.id == id }.map(WindowPlacement.Position.leading)
            case .trailing(let id): position = visible.first { $0.id == id }.map(WindowPlacement.Position.trailing)
            case .above(let id): position = visible.first { $0.id == id }.map(WindowPlacement.Position.above)
            case nil: position = nil
            }
            return WindowPlacement(position, size: size)
        }
    }
}

// Keep one scene, controller and key-window anchor for both presentations.
// A separate pushed volume can clip the desktop and leave a frozen flat copy.
private struct DesktopWindow: View {
    @ObservedObject var desktop: Desktop
    @ObservedObject var workspace: Workspace
    @Environment(\.appearsActive) private var active
    @State private var revealed = true
    var body: some View {
        DesktopController(desktop: desktop)
            .overlay {
                if workspace.curved {
                    let mode = workspace.model.desktopSize.map { CGSize(width: $0[0], height: $0[1]) }
                    CurvedSurface(renderer: desktop, viewer: desktop.viewer, app: 0, bend: workspace.desktopBend, mode: mode)
                        .padding(SFDesktopInset())
                }
            }
            .ornament(attachmentAnchor: .scene(.top), contentAlignment: .bottom) {
                if desktop.toolsVisible {
                    DesktopTools(desktop: desktop, workspace: workspace, active: active, revealed: $revealed)
                }
            }
            .ornament(attachmentAnchor: .scene(.trailing), contentAlignment: .leading) {
                if desktop.toolsVisible && revealed && !workspace.model.paletteMounted {
                    VStack(spacing: 8) {
                        ClipboardMenu(workspace: workspace).labelStyle(.iconOnly)
                        ConnectionSummary(workspace: workspace)
                            .multilineTextAlignment(.center).frame(maxWidth: 108)
                    }
                    .padding(10)
                    .glassBackgroundEffect(in: RoundedRectangle(cornerRadius: 28))
                }
            }
            .onChange(of: desktop.toolsVisible) { _, visible in revealed = visible && active }
            .onDisappear { desktop.closeCurve() }
    }
}

private struct DesktopController: UIViewControllerRepresentable {
    let desktop: Desktop

    func makeUIViewController(context: Context) -> Viewer {
        desktop.viewer.spatial = desktop
        return desktop.viewer
    }

    func updateUIViewController(_ controller: Viewer, context: Context) {}
}

@MainActor
private final class Desktop: CurveRenderer, SpatialDisplay {
    let viewer = Viewer()
    lazy var workspace = Workspace(viewer: viewer)
    private var momentum = ScrollMomentum()

    private var momentumOwner: UUID?

    func ownsApp(_ app: Int, owner: UUID?) -> Bool {
        workspace.model.ownsApp(app, owner: owner)
    }

    func startMomentum(_ app: Int, owner: UUID?, at target: CGPoint, velocity: CGFloat, remainder: CGFloat) {
        guard app == 0 || ownsApp(app, owner: owner) else { return }
        momentumOwner = owner
        momentum.start(app: app, target: target, velocity: velocity, remainder: remainder, now: CACurrentMediaTime())
    }

    func cancelMomentum() { momentum.cancel() }

    func advanceMomentum(_ time: Double) {
        let steps = momentum.advance(time)
        guard steps != 0 else { return }
        if (momentum.app != 0 && !ownsApp(momentum.app, owner: momentumOwner)) ||
            !viewer.pinchAction(3, app: momentum.app, at: momentum.target, steps: Int32(steps)) {
            cancelMomentum()
        }
    }

    func workspaceState(_ json: Data) { workspace.receive(json) }
    func closeWorkspace() { workspace.disconnect() }
    var desktopRequested: Bool { workspace.model.desktopRequested }
    @Published private(set) var toolsVisible = false
    @Published private(set) var appsAvailable = false
    func showWindowTools(_ visible: Bool, apps: Bool) {
        if visible != toolsVisible { toolsVisible = visible }
        if apps != appsAvailable { appsAvailable = apps }
    }
    func sessionReady(_ ready: Bool, quality: Int, shape: Int, syncing: Bool) {
        let state = SessionState(ready: ready, quality: quality, shape: shape, syncing: syncing,
                                 fleet: viewer.fleetSpatial, appInput: viewer.appInputEnabled)
        if workspace.session != state { workspace.session = state }
    }

    func connectionStats(_ stats: String) {
        if workspace.connection.summary != stats { workspace.connection.summary = stats }
    }

    func notice(_ message: String?) {
        if workspace.notice != message { workspace.notice = message }
    }

    override func renderFailed(_ reason: String) { closeCurve() }

    func openCurve() {
        let saved = UserDefaults.standard.integer(forKey: "curveDegrees")
        workspace.desktopCurve = .degrees(saved == 0 ? 90 : saved)
    }

    func closeCurve() {
        workspace.desktopCurve = .flat
        applyCurve(0)
    }

    func applyCurve(_ angle: Int) {
        guard angle != workspace.desktopBend else { return }
        if angle == 0 {
            workspace.desktopBend = 0
            viewer.returnToFlat(failure)
            reset()
        } else if workspace.curved || viewer.beginCurve() {
            workspace.desktopBend = angle
        } else {
            workspace.desktopCurve = .flat
        }
    }
}

@MainActor
class CurveRenderer: NSObject, ObservableObject, CurvedTarget {
    let root = Entity()
    fileprivate let screen = ModelEntity()
    private var geometry: CurveGeometry?
    private var collision: Task<Void, Never>?
    private var hand: SpatialEventCollection.Event.ID?
    private var interruptedHand: SpatialEventCollection.Event.ID?
    private var pinch: CurvePinch?
    private var texture: LowLevelTexture?
    private var material: UnlitMaterial?
    private(set) var failure: String?
    var onFailure: ((String) -> Void)?
    @Published private(set) var pixels = CGSize.zero

    override init() {
        super.init()
        root.addChild(screen)
        screen.components.set(InputTargetComponent())
    }

    func videoPoint(_ hit: CGPoint) -> CGPoint { geometry?.videoPoint(hit) ?? hit }
    @objc func surfacePoint(_ video: CGPoint) -> CGPoint { geometry?.surfacePoint(video) ?? video }

    func cancelPinch() {
        hand = nil
        pinch = nil
    }
    private func interruptPinch() {
        // An active sample after a map change is not a new pinch-down.
        if let hand { interruptedHand = hand }
        cancelPinch()
    }

    func handle(_ value: EntityTargetValue<SpatialEventCollection>, viewer: Viewer, app: Int, owner: UUID?) {
        guard let geometry, screen.isEnabled,
              app == 0 || viewer.spatial?.ownsApp(app, owner: owner) == true else { interruptPinch(); return }
        for event in value.gestureValue where event.kind == .indirectPinch || event.kind == .directPinch || event.kind == .touch {
            if event.id == interruptedHand {
                if event.phase != .active { interruptedHand = nil }
                continue
            }
            if hand == nil, event.phase == .active {
                let hit = value.convert(event.location3D, from: .local, to: screen)
                hand = event.id
                viewer.spatial?.cancelMomentum()
                pinch = CurvePinch(target: geometry.meshPoint(hit), start: event.location, time: event.timestamp)
            }
            guard event.id == hand else { continue }
            if event.phase == .cancelled { cancelPinch(); continue }
            guard var gesture = pinch else { continue }
            let began = !gesture.dragged
            let steps = gesture.update(event.location, time: event.timestamp)
            if gesture.dragged {
                if began { _ = viewer.pinchAction(0, app: app, at: gesture.target, steps: 0) }
                if steps != 0 {
                    _ = viewer.pinchAction(3, app: app, at: gesture.target, steps: Int32(clamping: steps))
                }
                if event.phase == .ended {
                    viewer.spatial?.startMomentum(app, owner: owner, at: gesture.target, velocity: gesture.velocity,
                                                  remainder: gesture.remainder)
                }
            } else if event.phase == .ended {
                _ = viewer.pinchAction(1, app: app, at: gesture.target, steps: 0)
            }
            if event.phase == .ended { cancelPinch() } else { pinch = gesture }
        }
    }

    func invalidatePicture() {
        interruptPinch()
        screen.isEnabled = false
    }
    func curveRenderFailed() { fail("Couldn’t render the curved display. Back to Flat.") }
    func renderFailed(_ reason: String) { onFailure?(reason) }

    func reset() {
        failure = nil
        root.removeFromParent()
        collision?.cancel()
        screen.components.remove(CollisionComponent.self)
        cancelPinch()
        material = nil
        screen.model = nil
        geometry = nil
        texture = nil
        pixels = .zero
    }

    private func fail(_ reason: String) {
        failure = reason
        // Layout can fail during a RealityView update. Dismiss outside it.
        DispatchQueue.main.async { [weak self] in
            if self?.failure != nil { self?.renderFailed(reason) }
        }
    }

    // Core Image writes directly into RealityKit's next texture with the
    // existing command buffer. No frame copy, second render loop or video queue.
    func target(_ size: CGSize, using command: MTLCommandBuffer) -> MTLTexture? {
        guard failure == nil else { return nil }
        do {
            if size != pixels {
                let next = try LowLevelTexture(descriptor: .init(pixelFormat: .bgra8Unorm_srgb,
                    width: Int(size.width), height: Int(size.height),
                    textureUsage: [.shaderRead, .shaderWrite, .renderTarget]))
                let resource = try TextureResource(from: next)
                var material = UnlitMaterial(applyPostProcessToneMap: false)
                material.color = .init(tint: .white, texture: .init(resource))
                self.material = material
                geometry = nil
                screen.isEnabled = false
                texture = next
                pixels = size
            }
            if geometry != nil && !screen.isEnabled { screen.isEnabled = true }
            return texture?.replace(using: command)
        } catch {
            fail("Couldn’t create a curved display texture. Back to Flat.")
            return nil
        }
    }

    func layout(_ bounds: BoundingBox, points: CGSize, size: CGSize, bend: Int, back: CGFloat) {
        guard let material, points.width > 0, points.height > 0, size.height > 0 else { return }
        let metres = bounds.extents.x / Float(points.width)
        guard let arc = CurveGeometry(window: bounds.extents, metresPerPoint: metres, backPoints: Float(back),
                                      aspect: Float(size.width / size.height), degrees: bend) else { return }
        root.position = bounds.center
        if geometry != arc {
            let data = arc.vertices()
            var descriptor = MeshDescriptor(name: "Screenferry")
            descriptor.positions = .init(data.positions)
            descriptor.textureCoordinates = .init(data.uv)
            descriptor.primitives = .triangles(data.indices)
            do {
                let mesh = try MeshResource.generate(from: [descriptor])
                screen.model = ModelComponent(mesh: mesh, materials: [material])
                geometry = arc
                // A convex hull would bridge the concave screen. Use the same
                // triangles as the picture, and discard stale resize results.
                collision?.cancel()
                screen.components.remove(CollisionComponent.self)
                interruptPinch()
                collision = Task { [weak self] in
                    do {
                        let shape = try await ShapeResource.generateStaticMesh(from: mesh)
                        guard !Task.isCancelled, let self else { return }
                        screen.components.set(CollisionComponent(shapes: [shape], filter: .init(group: [], mask: [])))
                    } catch {
                        if !Task.isCancelled { self?.fail("Couldn’t enable input on the curve. Back to Flat.") }
                    }
                }
            } catch {
                fail("Couldn’t build the curved display. Back to Flat.")
                return
            }
        }
        screen.isEnabled = true
    }
}

private struct Surface: UIViewRepresentable {
    let viewer: Viewer
    let app: Int
    let renderer: CurveRenderer
    let owner: UUID?
    func makeUIView(context: Context) -> UIView {
        viewer.curveInput(app, owner: owner, curve: renderer)
    }
    func updateUIView(_ view: UIView, context: Context) {}
}

@available(visionOS 26, *)
private struct WindowDepth<Content: View>: View {
    @Environment(\.windowClippingMargins) private var margins
    let content: (CGFloat) -> Content

    var body: some View { content(margins.back) }
}

struct CurvedSurface: View {
    @ObservedObject var renderer: CurveRenderer
    let viewer: Viewer
    let app: Int
    let bend: Int
    var mode: CGSize? = nil
    var owner: UUID? = nil
    @AppStorage("sharePointer") private var sharePointer = false

    var body: some View {
        GeometryReader3D { proxy in
            if #available(visionOS 26, *) {
                // A request is not a grant. Relayout when visionOS changes
                // the available depth, even while the video is completely idle.
                let sag = CGFloat(proxy.size.width * tan(Double(bend) * Double.pi / 720) / 2)
                WindowDepth { back in picture(proxy, back: back) }
                    .preferredWindowClippingMargins(.back, ceil(sag) + 2)
            } else {
                picture(proxy, back: 66)
            }
        }
    }

    private func picture(_ proxy: GeometryProxy3D, back: CGFloat) -> some View {
        let frame = proxy.frame(in: .local)
        let pixels = renderer.pixels
        return RealityView { content in
            content.add(renderer.root)
        } update: { content in
            let box = content.convert(frame, from: .local, to: .scene)
            renderer.layout(box, points: CGSize(width: proxy.size.width, height: proxy.size.height),
                            size: pixels == .zero ? .zero : (mode ?? pixels), bend: bend, back: back)
            if app == 0 { viewer.updateCurveCursor() }
        }
        .simultaneousGesture(SpatialEventGesture().targetedToEntity(renderer.screen)
            .onChanged { renderer.handle($0, viewer: viewer, app: app, owner: owner) }
            .onEnded {
                renderer.handle($0, viewer: viewer, app: app, owner: owner)
                renderer.cancelPinch()
            })
        .onDisappear {
            renderer.cancelPinch()
            viewer.spatial?.cancelMomentum()
        }
        .overlay {
            // Keep the desktop cursor above the picture, without a transparent
            // UIKit hit plane in front of hand input when sharing is off.
            Surface(viewer: viewer, app: app, renderer: renderer, owner: owner)
                .frame(maxWidth: .infinity, maxHeight: .infinity)
                .allowsHitTesting(sharePointer)
        }
    }
}

// Each window owns its curvature and collapsible controls.
struct WindowTools: View {
    @Binding var choice: WindowCurve
    let active: Bool
    @Binding var revealed: Bool
    var showApps = true
    var windowName: String?
    var windowIcon: Data?
    var settings: (() -> Void)? = nil
    var settingsPresented = false
    let apps: () -> Void
    @Environment(\.accessibilityVoiceOverEnabled) private var voiceOver
    @State private var choosing = false

    var body: some View {
        HStack(spacing: 6) {
            if !revealed {
                Button { revealed = true } label: {
                    Group {
                        if windowName != nil {
                            WindowIcon(data: windowIcon).frame(width: 32, height: 32)
                        } else {
                            Image(systemName: "ellipsis")
                        }
                    }
                    .frame(width: 48, height: 44).contentShape(Rectangle())
                }
                .accessibilityLabel(windowName.map { "Show controls for \($0)" } ?? "Show window controls")
                .help("Show window controls")
            } else if choosing {
                // Swap in place so a menu can't open behind the curve.
                ForEach(WindowCurve.choices, id: \.self) { value in
                    Button {
                        choosing = false
                        choice = value
                    } label: {
                        Text(value.label)
                            .fontWeight(choice == value ? .bold : .regular)
                            .frame(width: 68, height: 48).contentShape(Rectangle())
                    }
                    .accessibilityAddTraits(value == choice ? .isSelected : [])
                }
            } else {
                if let windowName {
                    HStack(spacing: 8) {
                        WindowIcon(data: windowIcon).frame(width: 30, height: 30)
                        Text(windowName).lineLimit(1).truncationMode(.middle)
                    }
                    .frame(maxWidth: 146).padding(.leading, 10)
                }
                if showApps {
                    Button {
                        revealed = false
                        apps()
                    } label: {
                        Image(systemName: "square.grid.2x2").frame(width: 68, height: 48)
                            .contentShape(Rectangle())
                    }
                    .accessibilityLabel("Open Spatial Workspace").help("Spatial Workspace")
                }
                Button { choosing = true } label: {
                    VStack(spacing: 1) {
                        Image(systemName: "visionpro")
                        Text(choice == .flat ? "Curve" : choice.label).font(.caption2).lineLimit(1)
                    }.frame(width: 68, height: 54).contentShape(Rectangle())
                }
                .accessibilityLabel("Curve, currently \(choice.label)")
                .help("Change curvature")
                if let settings {
                    Button(action: settings) {
                        Image(systemName: "gearshape").frame(width: 68, height: 48)
                            .contentShape(Rectangle())
                    }
                    .accessibilityLabel("Desktop settings").help("Desktop settings")
                    if choice != .flat {
                        Button { choice = .flat } label: {
                            Text("Flat").frame(width: 68, height: 48).contentShape(Rectangle())
                        }.accessibilityLabel("Return to flat desktop")
                    }
                }
            }
        }
        .buttonStyle(.plain)
        .padding(8)
        .glassBackgroundEffect(in: Capsule())
        .onChange(of: active, initial: true) { _, nowActive in
            if !nowActive && !settingsPresented {
                choosing = false
                revealed = false
            }
        }
        // Multiple visionOS scenes can continue to appear active. Time out
        // the ornament itself, not the picture, focus or layout updates.
        .task(id: [revealed, choosing, settingsPresented, voiceOver, choice == .flat]) {
            guard revealed, !settingsPresented, !voiceOver else { return }
            do { try await Task.sleep(for: .seconds(choosing ? 12 : 5)) } catch { return }
            choosing = false
            revealed = false
        }
    }
}

private struct DesktopTools: View {
    @ObservedObject var desktop: Desktop
    @ObservedObject var workspace: Workspace
    let active: Bool
    @Binding var revealed: Bool
    @State private var settings = false

    var body: some View {
        let selection = Binding(get: { workspace.desktopCurve }, set: workspace.selectDesktopCurve)
        WindowTools(choice: selection, active: active, revealed: $revealed,
                    showApps: desktop.appsAvailable, settings: { settings = true }, settingsPresented: settings) {
            workspace.openPalette()
        }
        .popover(isPresented: $settings) {
            DesktopSettings(workspace: workspace)
        }
    }
}

struct DesktopSettings: View {
    @ObservedObject var workspace: Workspace
    @AppStorage("curveDegrees") private var manual = 90
    @AppStorage("fitDesktop") private var fit = false
    @Environment(\.dismiss) private var dismiss
    @State private var requestedShape: Int?

    var body: some View {
        let shapes = workspace.viewer.desktopShapes
        NavigationStack {
            Form {
                Section {
                    Picker("Shape", selection: Binding(get: { workspace.session.shape }, set: { requestedShape = $0 })) {
                        ForEach(shapes.indices, id: \.self) { Text(shapes[$0]).tag($0) }
                    }
                    .pickerStyle(.menu)
                    .disabled(workspace.session.fleet)
                    if workspace.session.fleet {
                        Text("Desktop is view only. Resize individual app windows to reflow their contents.")
                    } else if let size = workspace.model.desktopSize {
                        Toggle("Fit Desktop to window", isOn: $fit)
                        Text("Linux: \(size[0]) × \(size[1]). " + (fit
                             ? "Resizing reflows the Linux desktop." : "Resizing only changes magnification."))
                            .font(.callout).foregroundStyle(.secondary)
                    }
                } header: { Text("Desktop size") }
                Section {
                    let choice = workspace.desktopCurve
                    let angle = choice == .auto ? workspace.desktopBend : manual
                    Picker("Curve", selection: Binding(get: { choice }, set: workspace.selectDesktopCurve)) {
                        Text("Flat").tag(WindowCurve.flat)
                        Text("Auto").tag(WindowCurve.auto)
                        Text("Manual").tag(WindowCurve.degrees(manual))
                    }
                    .pickerStyle(.segmented)
                    if case .degrees = choice {
                        LabeledContent("Depth", value: "\(angle)°")
                        Slider(value: Binding(get: { Double(angle) }, set: {
                            workspace.selectDesktopCurve(.degrees(Int($0.rounded())))
                        }), in: 30...120, step: 5)
                        .accessibilityLabel("Curve depth").accessibilityValue("\(angle) degrees")
                    } else if choice == .auto {
                        Text("Follows window width · \(angle)°").foregroundStyle(.secondary)
                    }
                } header: { Text("Desktop curve") }
                if !workspace.model.connected {
                    SessionPreferences(workspace: workspace)
                }
            }
            .disabled(!workspace.session.ready)
            .navigationTitle("Desktop Settings")
            .toolbar { ToolbarItem(placement: .confirmationAction) { Button("Done") { dismiss() } } }
            .confirmationDialog("Change Desktop shape?", isPresented: Binding(
                get: { requestedShape != nil }, set: { if !$0 { requestedShape = nil } }
            ), titleVisibility: .visible, presenting: requestedShape) { index in
                Button("Switch to \(shapes[index])") { workspace.viewer.requestShape(index) }
            } message: { _ in
                Text("This reconnects the whole session at native resolution, including spatial windows.")
            }
        }
        .frame(width: 500, height: 540)
    }
}

private struct DesktopSizing: View {
    let desktop: Desktop
    @ObservedObject var workspace: Workspace
    @AppStorage("fitDesktop") private var fit = false
    @Environment(\.scenePhase) private var phase

    private struct Request: Equatable {
        let size: CGSize
        let choice: WindowCurve
        let fit, visible, supported: Bool
        let session: UUID
    }

    var body: some View {
        GeometryReader { proxy in
            let request = Request(size: proxy.size, choice: workspace.desktopCurve, fit: fit,
                                  visible: phase != .background && (!workspace.model.connected || workspace.desktopVisible),
                                  supported: !workspace.session.fleet && workspace.model.desktopSize != nil,
                                  session: workspace.model.session)
            Color.clear.task(id: request) {
                guard request.visible else { return }
                let flexible = fit && request.supported
                if flexible || request.choice == .auto {
                    do { try await Task.sleep(for: .milliseconds(320)) } catch { return }
                }
                let size = workspace.viewer.desktopViewport()
                // A fixed desktop changes its native width to fit the chord.
                // Measure its unbent width or Auto will chase its own resize.
                let width = flexible ? size.width : size.height * workspace.viewer.desktopAspect()
                let angle = request.choice.angle(width: width, previous: workspace.desktopBend)
                desktop.applyCurve(angle)
                let content = WorkspaceViewport(size: size, bend: workspace.desktopBend)
                workspace.viewer.fitDesktop(flexible, chord: flexible ? 1 : content.chordFraction)
                if flexible { workspace.resizeDesktop(content.unfolded, fit: true) }
            }
            .onChange(of: fit) {
                if !fit && request.visible { workspace.resizeDesktop(.zero, fit: false) }
            }
        }
        .allowsHitTesting(false)
    }
}

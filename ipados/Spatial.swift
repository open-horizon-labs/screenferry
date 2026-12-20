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
            FlatWindow(desktop: desktop)
                .background { DesktopSizing(workspace: desktop.workspace, curved: false) }
                .ornament(attachmentAnchor: .scene(.trailing)) {
                    if desktop.toolsVisible {
                        DesktopTools(desktop: desktop, curved: false)
                            .padding(8).glassBackgroundEffect(in: Capsule()).offset(x: 44)
                    }
                }
                .background { WorkspaceAnchor(workspace: desktop.workspace) }
                .background {
                    if #available(visionOS 26, *) {
                        LayoutSampler(workspace: desktop.workspace, window: 0, owner: nil)
                    }
                }
                .onAppear { desktop.workspace.desktopAppeared() }
                .onDisappear { desktop.workspace.desktopVisible = false }
        } defaultValue: { .main }
        .windowStyle(.plain)
        .defaultSize(width: 1358, height: 748)
    }
}

private struct SecondaryWindows: SwiftUI.Scene {
    let desktop: Desktop

    var body: some SwiftUI.Scene {
        WindowGroup(id: "curve") {
            CurvedWindow(desktop: desktop)
                .background { WorkspaceAnchor(workspace: desktop.workspace, curved: true) }
                .background { DesktopSizing(workspace: desktop.workspace, curved: true) }
                .background {
                    if #available(visionOS 26, *) {
                        LayoutSampler(workspace: desktop.workspace, window: 0, owner: nil, curved: true)
                    }
                }
        }
        .windowStyle(.volumetric)
        .defaultSize(width: 1.8, height: 1.0, depth: 0.65, in: .meters)

        WindowGroup("Apps", id: "palette", for: WorkspaceScene.self) { key in
            WorkspaceWindow(workspace: desktop.workspace, key: key.wrappedValue)
                .frame(minWidth: 560, maxWidth: 960, minHeight: 500)
        }
        .defaultSize(width: 680, height: 760)
        .windowResizability(.contentSize)

        WindowGroup("Linux Window", id: "app", for: WorkspaceScene.self) { key in
            WorkspaceWindow(workspace: desktop.workspace, key: key.wrappedValue)
                .frame(minWidth: 428, maxWidth: 2730, minHeight: 240, maxHeight: 1536)
                .padding(14)
        }
        .windowStyle(.plain)
        .defaultSize(width: 988, height: 628)
        .windowResizability(.contentSize)
    }
}

private struct FlatWindow: UIViewControllerRepresentable {
    let desktop: Desktop
    @Environment(\.pushWindow) private var push

    func makeUIViewController(context: Context) -> Viewer {
        desktop.viewer.spatial = desktop
        return desktop.viewer
    }

    func updateUIViewController(_ controller: Viewer, context: Context) {
        desktop.open = { [push] in push(id: "curve") }
        desktop.workspace.flatReady()
    }
}

@MainActor
private final class Desktop: CurveRenderer, SpatialDisplay {
    let viewer = Viewer()
    lazy var workspace = Workspace(viewer: viewer)
    func workspaceState(_ json: Data) { workspace.receive(json) }
    func closeWorkspace() { workspace.disconnect() }
    func restoreForFirstFrame() { workspace.restoreForFirstFrame() }
    @Published private(set) var toolsVisible = false
    @Published private(set) var appsAvailable = false
    func showWindowTools(_ visible: Bool, apps: Bool) {
        if visible != toolsVisible { toolsVisible = visible }
        if apps != appsAvailable { appsAvailable = apps }
    }
    var open: (() -> Void)?
    var close: (() -> Void)?
    let sidebar = UIView()
    @Published private(set) var status: String?
    func notice(_ message: String?) {
        if status != message { status = message }
        if workspace.notice != message { workspace.notice = message }
    }

    override func renderFailed(_ reason: String) { closeCurve() }

    func openCurve() {
        if viewer.viewIfLoaded?.window == nil {
            workspace.restoreDesktopForCurve()
        } else {
            open?()
        }
    }
    func closeCurve() { close?() }

    func leaveVolume() {
        close = nil
        workspace.curved = false
        viewer.returnToFlat(failure)
        status = nil
        reset()
    }
}

@MainActor
class CurveRenderer: NSObject, ObservableObject, CurvedTarget {
    let root = Entity()
    private let screen = ModelEntity()
    private var geometry: CurveGeometry?
    private var texture: LowLevelTexture?
    private var material: UnlitMaterial?
    private(set) var failure: String?
    var onFailure: ((String) -> Void)?
    @Published private(set) var pixels = CGSize.zero

    override init() {
        super.init()
        root.addChild(screen)
    }

    func invalidatePicture() { screen.isEnabled = false }
    func curveRenderFailed() { fail("Couldn’t render the curved display. Back to Flat.") }
    func renderFailed(_ reason: String) { onFailure?(reason) }

    func reset() {
        failure = nil
        root.removeFromParent()
        for child in Array(root.children) where child !== screen { child.removeFromParent() }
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

    func layout(_ bounds: BoundingBox, points: CGSize, size: CGSize, bend: Int, desktop: Bool, attachments: RealityViewAttachments) {
        var extent = bounds.extents
        // A plain window has zero proposed depth. Keep its scene, resize
        // handles and owner; the arc projects towards the viewer in place.
        if !desktop { extent.z = extent.x * 0.36 }
        guard points.width > 0, points.height > 0 else { return }
        let aspect = size.height > 0 ? size.width / size.height : points.width / points.height
        guard let arc = CurveGeometry(bounds: extent, aspect: Float(aspect),
                                      degrees: bend, desktop: desktop) else { return }
        root.position = bounds.center
        if !desktop { root.position.z += arc.depth / 2 }
        let metres = extent.x / Float(points.width)
        // Keep Settings and Flat reachable even before the first texture,
        // while changing modes, or while recovering a stalled stream.
        if desktop, let rail = attachments.entity(for: "controls") {
            if rail.parent !== root { root.addChild(rail) }
            rail.position = [arc.width / 2, 0, arc.depth / 2]
            let scale = min(1, arc.rail / (metres * 128), extent.y / (metres * 550))
            rail.scale = SIMD3(repeating: scale)
        }
        guard let material, size.height > 0 else { return }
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
            } catch {
                fail("Couldn’t build the curved display. Back to Flat.")
                return
            }
        }
        screen.isEnabled = true
        let panel = SFStripSize()
        for i in 0..<CurveGeometry.strips {
            guard let surface = attachments.entity(for: i) else { continue }
            if surface.parent !== root { root.addChild(surface) }
            let strip = arc.strip(i)
            surface.position = strip.center + [0, 0, 0.0005]
            surface.orientation = simd_quatf(angle: strip.yaw, axis: [0, 1, 0])
            surface.scale = [strip.width / (metres * Float(panel.width)), arc.height / (metres * Float(panel.height)), 1]
        }
    }
}

private struct Surface: UIViewRepresentable {
    let viewer: Viewer
    let index: Int
    let app: Int
    func makeUIView(context: Context) -> UIView { viewer.inputStrip(index, count: CurveGeometry.strips, app: app) }
    func updateUIView(_ view: UIView, context: Context) {}
}

private struct Controls: UIViewRepresentable {
    let sidebar: UIView
    func makeUIView(context: Context) -> UIView { sidebar }
    func updateUIView(_ view: UIView, context: Context) {}
}

struct CurvedSurface<Rail: View>: View {
    @ObservedObject var renderer: CurveRenderer
    let viewer: Viewer
    let app: Int
    let bend: Int
    var mode: CGSize? = nil
    @ViewBuilder let rail: () -> Rail

    var body: some View {
        GeometryReader3D { proxy in
            let frame = proxy.frame(in: .local)
            let pixels = renderer.pixels
            RealityView { content, _ in
                content.add(renderer.root)
            } update: { content, attachments in
                let box = content.convert(frame, from: .local, to: .scene)
                renderer.layout(box, points: CGSize(width: proxy.size.width, height: proxy.size.height),
                                size: pixels == .zero ? .zero : (mode ?? pixels), bend: bend,
                                desktop: app == 0, attachments: attachments)
            } attachments: {
                ForEach(0..<CurveGeometry.strips, id: \.self) { i in
                    Attachment(id: i) {
                        Surface(viewer: viewer, index: i, app: app)
                            .frame(width: SFStripSize().width, height: SFStripSize().height)
                            .contentShape(Rectangle())
                    }
                }
                if app == 0 {
                    Attachment(id: "controls") { rail() }
                }
            }
        }
    }
}

private struct CurvedWindow: View {
    @ObservedObject var desktop: Desktop
    @ObservedObject var workspace: Workspace

    init(desktop: Desktop) {
        self.desktop = desktop
        self.workspace = desktop.workspace
    }
    @Environment(\.dismissWindow) private var dismiss
    @AppStorage("curveDegrees") private var bend = 90

    var body: some View {
        let mode = workspace.model.desktopSize.map { CGSize(width: $0[0], height: $0[1]) }
        CurvedSurface(renderer: desktop, viewer: desktop.viewer, app: 0, bend: bend, mode: mode) {
            VStack(spacing: 8) {
                DesktopTools(desktop: desktop, curved: true)
                Controls(sidebar: desktop.sidebar).frame(width: 64, height: 200)
            }
            .padding(.vertical, 12)
            .frame(width: 108)
            .glassBackgroundEffect()
        }
        .overlay {
            if let message = desktop.status {
                Text(message).padding().glassBackgroundEffect().allowsHitTesting(false)
            }
        }
        .onAppear {
            desktop.close = { [dismiss] in dismiss(id: "curve") }
            desktop.viewer.mountControls(desktop.sidebar)
            desktop.workspace.curved = true
        }
        .onDisappear { desktop.leaveVolume() }
    }
}

// This rail belongs to its own window, not to the Apps panel. Only the
// session menu model is shared; a UIView cannot be mounted in two windows.
struct WindowTools: View {
    @Binding var bend: Int
    var showApps = true
    let apps: () -> Void

    var body: some View {
        VStack(spacing: 8) {
            if showApps {
                Button(action: apps) {
                    Image(systemName: "square.grid.2x2").frame(width: 48, height: 48)
                }
                .accessibilityLabel("Open Apps").help("Open Apps")
                .buttonBorderShape(.circle)
            }
            Menu {
                Picker("Curve", selection: $bend) {
                    Text("Flat").tag(0)
                    ForEach(CurveGeometry.bends, id: \.self) { angle in
                        Text("\(angle)°").tag(angle)
                    }
                    if bend > 0 && !CurveGeometry.bends.contains(bend) {
                        Text("\(bend)°").tag(bend)
                    }
                }
            } label: {
                VStack(spacing: 1) {
                    Image(systemName: "visionpro")
                    Text(bend == 0 ? "Curve" : "\(bend)°").font(.caption2).lineLimit(1)
                }.frame(width: 60, height: 54)
            }
            .menuIndicator(.hidden)
            .buttonBorderShape(.roundedRectangle(radius: 22))
            .accessibilityLabel(bend == 0 ? "Curve, currently flat" : "Curve, \(bend) degrees")
            .help("Change curvature")
        }
    }
}

private struct DesktopTools: View {
    @ObservedObject var desktop: Desktop
    let curved: Bool
    @AppStorage("curveDegrees") private var angle = 90
    @State private var settings = false

    private var bend: Binding<Int> {
        Binding(get: { curved ? angle : 0 }, set: { value in
            if value == 0 {
                if curved { desktop.closeCurve() }
            } else {
                angle = value
                if !curved { desktop.openCurve() }
            }
        })
    }

    var body: some View {
        VStack(spacing: 8) {
            WindowTools(bend: bend, showApps: desktop.appsAvailable) { desktop.workspace.openPalette() }
            Button { settings.toggle() } label: {
                Image(systemName: "gearshape").frame(width: 48, height: 48)
            }
            .buttonBorderShape(.circle)
            .accessibilityLabel("Desktop settings").help("Desktop settings")
            .popover(isPresented: $settings) {
                DesktopSettings(workspace: desktop.workspace, bend: $angle)
            }
            if curved {
                Button("Flat") { desktop.closeCurve() }
                    .accessibilityLabel("Return to flat desktop")
            }
        }
    }
}

private struct StreamMenu: UIViewRepresentable {
    let viewer: Viewer
    func makeUIView(context: Context) -> UIButton { viewer.settingsMenu() }
    func updateUIView(_ view: UIButton, context: Context) {}
}

private struct DesktopSettings: View {
    @ObservedObject var workspace: Workspace
    @Binding var bend: Int
    @AppStorage("fitDesktop") private var fit = false
    @Environment(\.dismiss) private var dismiss

    var body: some View {
        VStack(alignment: .leading, spacing: 18) {
            HStack {
                Text("Desktop settings").font(.title2)
                Spacer()
                Button("Done") { dismiss() }
            }
            if let size = workspace.model.desktopSize {
                Toggle("Fit Desktop to window", isOn: $fit)
                Text("Linux: \(size[0]) × \(size[1]). " + (fit
                     ? "Resize this window to reflow apps on Linux."
                     : "Resizing changes magnification, not the Linux layout."))
                    .font(.callout).foregroundStyle(.secondary)
            }
            HStack {
                Text("Curve depth")
                Spacer()
                Text("\(bend)°").monospacedDigit()
            }
            Slider(value: Binding(get: { Double(bend) }, set: { bend = Int($0.rounded()) }),
                   in: 30...120, step: 5)
                .accessibilityLabel("Curve depth").accessibilityValue("\(bend) degrees")
            if !workspace.curved {
                Button("Curve Desktop") {
                    dismiss()
                    workspace.viewer.spatial?.openCurve()
                }
            }
            Divider()
            StreamMenu(viewer: workspace.viewer).frame(height: 54)
        }
        .padding(28).frame(width: 430)
    }
}

private struct DesktopSizing: View {
    @ObservedObject var workspace: Workspace
    let curved: Bool
    @AppStorage("fitDesktop") private var fit = false
    @Environment(\.scenePhase) private var phase

    private struct Request: Equatable {
        let size: CGSize
        let fit, visible, supported: Bool
        let session: UUID
    }

    var body: some View {
        GeometryReader { proxy in
            let request = Request(size: proxy.size, fit: fit,
                                  visible: phase != .background && workspace.curved == curved,
                                  supported: workspace.model.desktopSize != nil,
                                  session: workspace.model.session)
            Color.clear.task(id: request) {
                guard request.visible else { return }
                workspace.viewer.fitDesktop(fit && request.supported)
                guard fit, request.supported else { return }
                do { try await Task.sleep(for: .milliseconds(320)) } catch { return }
                let size = curved ? request.size : workspace.viewer.desktopViewport()
                workspace.resizeDesktop(size, fit: true)
            }
            .onChange(of: fit) {
                if !fit && request.visible { workspace.resizeDesktop(.zero, fit: false) }
            }
        }
        .allowsHitTesting(false)
    }
}

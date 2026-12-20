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
    let desktop: Desktop

    var body: some SwiftUI.Scene {
        WindowGroup(id: "desktop", for: DesktopScene.self) { _ in
            FlatWindow(desktop: desktop)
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
private final class Desktop: NSObject, ObservableObject, SpatialDisplay {
    let viewer = Viewer()
    lazy var workspace = Workspace(viewer: viewer)
    func workspaceState(_ json: Data) { workspace.receive(json) }
    func closeWorkspace() { workspace.disconnect() }
    func restoreForFirstFrame() { workspace.restoreForFirstFrame() }
    func openPalette() { workspace.openPalette() }
    var open: (() -> Void)?
    var close: (() -> Void)?
    let root = Entity()
    private let screen = ModelEntity()
    private var geometry: CurveGeometry?
    private var texture: LowLevelTexture?
    private var material: UnlitMaterial?
    let sidebar = UIView()
    private var failure: String?
    @Published private(set) var pixels = CGSize.zero
    @Published private(set) var status: String?
    func notice(_ message: String?) {
        if status != message { status = message }
        if workspace.notice != message { workspace.notice = message }
    }

    override init() {
        super.init()
        root.addChild(screen)
    }

    func openCurve() {
        if viewer.viewIfLoaded?.window == nil {
            workspace.restoreDesktopForCurve()
        } else {
            open?()
        }
    }
    func closeCurve() { close?() }
    func curveRenderFailed() { fail("Couldn’t render the curved display. Back to Flat.") }

    func leaveVolume() {
        close = nil
        workspace.curved = false
        viewer.returnToFlat(failure)
        failure = nil
        status = nil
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
        DispatchQueue.main.async { [weak self] in self?.closeCurve() }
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
            return texture?.replace(using: command)
        } catch {
            fail("Couldn’t create a curved display texture. Back to Flat.")
            return nil
        }
    }

    func layout(_ bounds: BoundingBox, points: CGSize, size: CGSize, bend: Int, attachments: RealityViewAttachments) {
        guard let material, points.width > 0, points.height > 0, size.height > 0,
              let arc = CurveGeometry(bounds: bounds.extents, aspect: Float(size.width / size.height), degrees: bend) else { return }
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
            } catch {
                fail("Couldn’t build the curved display. Back to Flat.")
                return
            }
        }
        screen.isEnabled = true
        let metres = bounds.extents.x / Float(points.width)
        let panel = SFStripSize()
        for i in 0..<CurveGeometry.strips {
            guard let surface = attachments.entity(for: i) else { continue }
            if surface.parent !== root { root.addChild(surface) }
            let strip = arc.strip(i)
            surface.position = strip.center + [0, 0, 0.0005]
            surface.orientation = simd_quatf(angle: strip.yaw, axis: [0, 1, 0])
            surface.scale = [strip.width / (metres * Float(panel.width)), arc.height / (metres * Float(panel.height)), 1]
        }
        if let rail = attachments.entity(for: "controls") {
            if rail.parent !== root { root.addChild(rail) }
            rail.position = [arc.width / 2, 0, arc.depth / 2]
            let scale = min(1, arc.rail / (metres * 112), bounds.extents.y / (metres * 464))
            rail.scale = SIMD3(repeating: scale)
        }
    }
}

private struct Surface: UIViewRepresentable {
    let viewer: Viewer
    let index: Int
    func makeUIView(context: Context) -> UIView { viewer.inputStrip(index, count: CurveGeometry.strips) }
    func updateUIView(_ view: UIView, context: Context) {}
}

private struct Controls: UIViewRepresentable {
    let sidebar: UIView
    func makeUIView(context: Context) -> UIView { sidebar }
    func updateUIView(_ view: UIView, context: Context) {}
}

private struct CurvedWindow: View {
    @ObservedObject var desktop: Desktop
    @Environment(\.dismissWindow) private var dismiss
    @AppStorage("curveDegrees") private var bend = 90

    var body: some View {
        GeometryReader3D { proxy in
            let frame = proxy.frame(in: .local)
            let pixels = desktop.pixels
            let degrees = bend
            RealityView { content, _ in
                content.add(desktop.root)
            } update: { content, attachments in
                let box = content.convert(frame, from: .local, to: .scene)
                desktop.layout(box, points: CGSize(width: proxy.size.width, height: proxy.size.height),
                               size: pixels, bend: degrees, attachments: attachments)
            } attachments: {
                ForEach(0..<CurveGeometry.strips, id: \.self) { i in
                    Attachment(id: i) {
                        Surface(viewer: desktop.viewer, index: i)
                            .frame(width: SFStripSize().width, height: SFStripSize().height)
                            .contentShape(Rectangle())
                    }
                }
                Attachment(id: "controls") {
                    VStack(spacing: 8) {
                        Button("Flat") { dismiss(id: "curve") }
                            .accessibilityLabel("Return to flat window")
                        Menu {
                            Picker("Curvature", selection: $bend) {
                                ForEach(CurveGeometry.bends, id: \.self) { angle in
                                    Text("\(angle)°").tag(angle)
                                }
                            }
                        } label: { Text("\(degrees)°") }
                        .accessibilityLabel("Curvature, \(degrees) degrees")
                        Controls(sidebar: desktop.sidebar).frame(width: 64, height: 310)
                    }
                    .padding(.vertical, 12)
                    .frame(width: 100)
                    .glassBackgroundEffect()
                }
            }
            .overlay {
                if let message = desktop.status {
                    Text(message).padding().glassBackgroundEffect().allowsHitTesting(false)
                }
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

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
        } defaultValue: { .main }
        .windowStyle(.plain)
        .defaultSize(width: 1280 + 2 * SFDesktopInset(), height: 720 + 2 * SFDesktopInset())
    }
}

private struct SecondaryWindows: SwiftUI.Scene {
    let desktop: Desktop

    var body: some SwiftUI.Scene {
        WindowGroup("Apps", id: "palette", for: WorkspaceScene.self) { key in
            WorkspaceWindow(workspace: desktop.workspace, key: key.wrappedValue)
                .frame(minWidth: 560, maxWidth: 960, minHeight: 500)
        }
        .defaultSize(width: 680, height: 760)
        .windowResizability(.contentSize)
        .defaultWindowPlacement { _, context in
            if let app = context.windows.first(where: { $0.id == "app" && $0.phase != .background }) {
                return WindowPlacement(.trailing(app))
            }
            return WindowPlacement()
        }

        WindowGroup("Linux Window", id: "app", for: WorkspaceScene.self) { key in
            WorkspaceWindow(workspace: desktop.workspace, key: key.wrappedValue)
                .frame(minWidth: 428, maxWidth: 2730, minHeight: 240, maxHeight: 1536)
        }
        .windowStyle(.plain)
        .defaultSize(width: 960, height: 600)
        .windowResizability(.contentSize)
        .defaultWindowPlacement { _, context in
            if !context.windows.contains(where: { $0.id == "app" && $0.phase != .background }),
               let controls = context.windows.first(where: { $0.id == "palette" && $0.phase != .background }) {
                return WindowPlacement(.leading(controls))
            }
            return WindowPlacement()
        }
    }
}

// Keep one scene, controller and key-window anchor for both presentations.
// A separate pushed volume can clip the desktop and leave a frozen flat copy.
private struct DesktopWindow: View {
    @ObservedObject var desktop: Desktop
    @ObservedObject var workspace: Workspace
    @Environment(\.appearsActive) private var active
    @State private var revealed = false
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
                if desktop.toolsVisible && (active || revealed) && !workspace.model.paletteMounted {
                    SessionControls(viewer: desktop.viewer, vertical: true)
                        .frame(width: 88, height: 196).padding(8)
                        .glassBackgroundEffect(in: RoundedRectangle(cornerRadius: 32))
                }
            }
            .onChange(of: active) { revealed = false }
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
    func workspaceState(_ json: Data) { workspace.receive(json) }
    func closeWorkspace() { workspace.disconnect() }
    var desktopRequested: Bool { workspace.model.desktopRequested }
    @Published private(set) var toolsVisible = false
    @Published private(set) var appsAvailable = false
    func showWindowTools(_ visible: Bool, apps: Bool) {
        if visible != toolsVisible { toolsVisible = visible }
        if apps != appsAvailable { appsAvailable = apps }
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

    func videoPoint(_ hit: CGPoint) -> CGPoint { geometry?.videoPoint(hit) ?? hit }
    func stripPoint(_ video: CGPoint) -> CGPoint { geometry?.stripPoint(video) ?? video }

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

    func layout(_ bounds: BoundingBox, points: CGSize, size: CGSize, bend: Int, back: CGFloat, attachments: RealityViewAttachments) {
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
            surface.position = strip.center + [0, 0, CurveGeometry.inputLift]
            surface.orientation = simd_quatf(angle: strip.yaw, axis: [0, 1, 0])
            surface.scale = [strip.width / (metres * Float(panel.width)), arc.height / (metres * Float(panel.height)), 1]
        }
    }
}

private struct Surface: UIViewRepresentable {
    let viewer: Viewer
    let index: Int
    let app: Int
    let renderer: CurveRenderer
    func makeUIView(context: Context) -> UIView {
        viewer.inputStrip(index, count: CurveGeometry.strips, app: app, curve: renderer)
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
        return RealityView { content, _ in
            content.add(renderer.root)
        } update: { content, attachments in
            let box = content.convert(frame, from: .local, to: .scene)
            renderer.layout(box, points: CGSize(width: proxy.size.width, height: proxy.size.height),
                            size: pixels == .zero ? .zero : (mode ?? pixels), bend: bend, back: back,
                            attachments: attachments)
        } attachments: {
            ForEach(0..<CurveGeometry.strips, id: \.self) { i in
                Attachment(id: i) {
                    Surface(viewer: viewer, index: i, app: app, renderer: renderer)
                        .frame(width: SFStripSize().width, height: SFStripSize().height)
                        .contentShape(Rectangle())
                }
            }
        }
    }
}

// This toolbar belongs to its own window, not to the Apps panel. Only the
// session menu model is shared; a UIView cannot be mounted in two windows.
struct WindowTools: View {
    @Binding var choice: WindowCurve
    let active: Bool
    @Binding var revealed: Bool
    var showApps = true
    var settings: (() -> Void)? = nil
    let apps: () -> Void
    @State private var choosing = false

    var body: some View {
        HStack(spacing: 6) {
            if !active && !revealed {
                Button { revealed = true } label: {
                    Image(systemName: "ellipsis").frame(width: 48, height: 44)
                        .contentShape(Rectangle())
                }
                .accessibilityLabel("Show window controls").help("Show window controls")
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
                if showApps {
                    Button(action: apps) {
                        Image(systemName: "square.grid.2x2").frame(width: 68, height: 48)
                            .contentShape(Rectangle())
                    }
                    .accessibilityLabel("Open Apps").help("Open Apps")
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
        .onChange(of: active) { if !active { choosing = false } }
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
                    showApps: desktop.appsAvailable, settings: { settings = true }) {
            workspace.openPalette()
        }
        .popover(isPresented: $settings) {
            DesktopSettings(workspace: workspace)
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
    @AppStorage("curveDegrees") private var manual = 90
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
            let automatic = workspace.desktopCurve == .auto
            let angle = automatic ? workspace.desktopBend : manual
            HStack {
                Text("Curve depth")
                Spacer()
                Text(automatic ? "Auto · \(angle)°" : "\(angle)°").monospacedDigit()
            }
            Slider(value: Binding(get: { Double(max(30, angle)) }, set: { value in
                let degrees = Int(value.rounded())
                if workspace.desktopCurve == .flat { manual = degrees }
                else { workspace.selectDesktopCurve(.degrees(degrees)) }
            }), in: 30...120, step: 5)
                .accessibilityLabel("Curve depth").accessibilityValue("\(angle) degrees")
            if workspace.desktopCurve == .flat {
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
                                  supported: workspace.model.desktopSize != nil,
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

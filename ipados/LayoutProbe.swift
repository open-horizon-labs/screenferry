import SwiftUI
import Spatial

// The lowest numbered app owns the sampling task. Neither Apps nor the
// desktop has to stay open. Collect each scene in the same short interval:
// a GeometryProxy's coordinate space is valid only while its view is mounted.
@available(visionOS 26, *)
@MainActor final class LayoutProbe: ObservableObject {
    struct Round: Identifiable {
        let id = UUID()
        let session: UUID
        let epoch: Int
    }
    private struct Sample {
        let space: GeometryProxyCoordinateSpace3D
        let center: Point3D
    }
    @Published private(set) var round: Round?
    @Published private(set) var note: String?
    private var samples: [Int: Sample] = [:]

    func record(_ space: GeometryProxyCoordinateSpace3D, _ center: Point3D, window: Int, ticket: UUID) {
        guard round?.id == ticket else { return }
        samples[window] = Sample(space: space, center: center)
    }

    private func measure(_ model: WorkspaceModel) -> [Int: CGPoint] {
        guard let first = model.apps.map(\.id).min(), let reference = samples[first],
              model.apps.allSatisfy({ samples[$0.id] != nil }) else { return [:] }
        var centers: [Int: CGPoint] = [:]
        for (id, sample) in samples {
            // Local X/Y follow the window, not the room. Send neither a world
            // position nor depth to the host, even if the wearer turns around.
            guard let p = try? reference.space.convert(value: sample.center, from: sample.space) else { return [:] }
            let x = p.x - reference.center.x, y = p.y - reference.center.y
            guard abs(x) <= 65535, abs(y) <= 65535 else { return [:] }
            centers[id] = CGPoint(x: x, y: y)
        }
        return centers
    }

    func follow(_ workspace: Workspace, epoch: Int) async {
        var filter = ArrangementFilter()
        let session = workspace.model.session
        while !Task.isCancelled, workspace.model.session == session, workspace.model.layoutEpoch == epoch {
            let ticket = Round(session: session, epoch: epoch)
            samples.removeAll(keepingCapacity: true)
            round = ticket
            try? await Task.sleep(for: .milliseconds(200))
            guard round?.id == ticket.id else { return }
            let current = !Task.isCancelled && workspace.model.session == session && workspace.model.layoutEpoch == epoch
            let centers = current ? measure(workspace.model) : [:]
            samples.removeAll(keepingCapacity: true)
            round = nil
            guard current else { return }
            let message: String? = if centers.isEmpty {
                "Waiting for window positions. Keep your Linux windows visible."
            } else if centers[0] == nil {
                "Only app windows are tracked. Open the flat desktop to include it."
            } else { nil }
            if note != message { note = message }
            if let command = filter.settle(centers, epoch: epoch) { workspace.arrange(command) }
            try? await Task.sleep(for: .milliseconds(400))
        }
    }
}

@available(visionOS 26, *)
struct LayoutSampler: View {
    @EnvironmentObject private var probe: LayoutProbe
    @Environment(\.scenePhase) private var phase
    @AppStorage("followWindows") private var follow = true
    @ObservedObject var workspace: Workspace
    let window: Int
    let owner: UUID?

    var body: some View {
        let model = workspace.model
        let mounted = owner.map { model.owns(model.scene(window), $0) } ?? !workspace.curved
        let leader = mounted && follow && phase != .background && model.apps.map(\.id).min() == window
        let epoch = leader ? model.layoutEpoch : nil
        Color.clear.overlay {
            if mounted, let round = probe.round, round.session == model.session, round.epoch == model.layoutEpoch {
                GeometryReader3D { proxy in
                    let size = proxy.size
                    let space = proxy.coordinateSpace3D()
                    let center = Point3D(x: size.width / 2, y: size.height / 2, z: size.depth / 2)
                    Color.clear.onAppear {
                        if size.width > 0, size.height > 0 {
                            probe.record(space, center, window: window, ticket: round.id)
                        }
                    }
                }
                .id(round.id)
            }
        }
        .allowsHitTesting(false)
        .task(id: epoch) {
            if let epoch { await probe.follow(workspace, epoch: epoch) }
        }
    }
}

@available(visionOS 26, *)
struct ArrangementButton: View {
    @ObservedObject var workspace: Workspace
    @State private var showMap = false

    var body: some View {
        Button { showMap = true } label: {
            Label("Arrangement", systemImage: "rectangle.3.group")
        }
        .popover(isPresented: $showMap) { ArrangementMap(workspace: workspace) }
    }
}

@available(visionOS 26, *)
private struct ArrangementMap: View {
    @ObservedObject var workspace: Workspace
    @EnvironmentObject private var probe: LayoutProbe
    @AppStorage("followWindows") private var follow = true
    private var model: WorkspaceModel { workspace.model }

    private var caption: String {
        if model.layoutEpoch == nil { return "Update the Linux host to use automatic arrangement." }
        if model.apps.isEmpty { return "Choose Bring Here to add a Linux window to this map." }
        if !follow { return "Following paused. Moving a window won’t move its Linux monitor." }
        return model.arrangementError ?? probe.note ?? "Move a window and pause. The pointer crosses where edges touch."
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 16) {
            Text("Arrangement").font(.title2)
            if !model.monitors.isEmpty {
                MonitorDiagram(model: model).frame(height: 220)
            }
            Toggle("Follow windows", isOn: $follow).disabled(model.layoutEpoch == nil)
            Text(caption).font(.callout).foregroundStyle(.secondary).fixedSize(horizontal: false, vertical: true)
        }
        .padding(24).frame(width: 460)
    }
}

struct MonitorDiagram: View {
    let model: WorkspaceModel

    var body: some View {
        let bounds = model.monitors.reduce(CGRect.null) { $0.union($1.frame) }
        GeometryReader { proxy in
            let scale = min(proxy.size.width / bounds.width, proxy.size.height / bounds.height)
            ForEach(model.monitors) { monitor in
                let r = monitor.frame
                let name = model.apps.first(where: { $0.id == monitor.id })?.title ?? "Desktop"
                let tag = monitor.id == 0 ? "D" : "#\(monitor.id)"
                RoundedRectangle(cornerRadius: 6)
                    .fill(monitor.id == 0 ? Color.accentColor.opacity(0.35) : Color.primary.opacity(0.12))
                    .overlay { RoundedRectangle(cornerRadius: 6).strokeBorder(.primary.opacity(0.65)) }
                    .overlay {
                        ViewThatFits(in: .horizontal) {
                            Text(monitor.id == 0 ? name : "\(tag)  \(name)").padding(.horizontal, 8)
                            Text(tag)
                        }
                        .font(.callout).lineLimit(1).minimumScaleFactor(0.75)
                    }
                    .frame(width: max(1, r.width * scale - 2), height: max(1, r.height * scale - 2))
                    .clipped()
                    .position(x: proxy.size.width / 2 + (r.midX - bounds.midX) * scale,
                              y: proxy.size.height / 2 + (r.midY - bounds.midY) * scale)
                    .accessibilityElement(children: .ignore)
                    .accessibilityLabel("\(name), \(monitor.width) by \(monitor.height), x \(monitor.x), y \(monitor.y)")
            }
        }
    }
}

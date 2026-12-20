import SwiftUI
import Spatial
import OSLog

// One explicit sample per tap. Never infer placement from app order, size,
// focus or a transform that happens to return the identity.
@available(visionOS 26, *)
@MainActor final class LayoutProbe: ObservableObject {
    struct Pair: Equatable {
        let session: UUID
        let reference, target: Int
        var label: String { "#\(target) relative to " + (reference == 0 ? "Desktop" : "#\(reference)") }
    }
    struct Request: Identifiable {
        let id = UUID()
        let pair: Pair
    }
    struct Sample {
        let space: GeometryProxyCoordinateSpace3D
        let center: Point3D
        let size: Size3D
        let control: Bool
    }
    @Published private(set) var request: Request?
    @Published private(set) var readings: [String] = []
    private var last: Pair?
    private var samples: [Int: Sample] = [:]
    private let log = Logger(subsystem: "com.muness.screenferry", category: "LayoutProbe")

    func measure(_ pair: Pair) {
        if pair != last { readings.removeAll(); last = pair }
        samples.removeAll()
        let next = Request(pair: pair)
        request = next
        Task { [weak self] in
            try? await Task.sleep(for: .seconds(2))
            guard let self, self.request?.id == next.id else { return }
            self.finish("Missing window. Keep both windows visible and retry.")
        }
    }

    func record(_ sample: Sample, window: Int, ticket: UUID) {
        guard let request, request.id == ticket else { return }
        let pair = request.pair
        samples[window] = sample
        guard let a = samples[pair.reference], let b = samples[pair.target] else { return }
        // Report differences only. The world reference and window-local axes
        // have different units and orientations; compare each with itself.
        let direct = delta {
            let p = try a.space.convert(value: b.center, from: b.space)
            return (p, a.center)
        }
        let world = delta {
            (try b.space.convert(value: b.center, to: .worldReference),
             try a.space.convert(value: a.center, to: .worldReference))
        }
        let sizes = [a, b].map { String(format: "%.0fx%.0f", $0.size.width, $0.size.height) }.joined(separator: " ")
        let control = a.control && b.control ? "ok" : "failed"
        log.notice("SFLayout \(pair.label, privacy: .public) sizes=\(sizes, privacy: .public) control=\(control, privacy: .public) view=\(direct, privacy: .public) world=\(world, privacy: .public)")
        finish("View: \(direct)   World: \(world)" + (control == "ok" ? "" : "   Local control failed"))
    }

    private func delta(_ read: () throws -> (Point3D, Point3D)) -> String {
        do {
            let (b, a) = try read()
            let x = b.x - a.x, y = b.y - a.y, z = b.z - a.z
            guard x.isFinite, y.isFinite, z.isFinite else { return "invalid" }
            return String(format: "%.4g, %.4g, %.4g", x, y, z)
        } catch {
            let e = error as NSError
            log.notice("SFLayout conversion error: \(e.domain, privacy: .public) \(e.code)")
            return "unavailable"
        }
    }

    private func finish(_ result: String) {
        samples.removeAll()
        request = nil
        readings = Array((readings + [result]).suffix(2))
    }

    func results(for pair: Pair) -> [String] { pair == last ? readings : [] }
}

@available(visionOS 26, *)
struct LayoutSampler: View {
    @EnvironmentObject private var probe: LayoutProbe
    @ObservedObject var workspace: Workspace
    let window: Int
    let owner: UUID?

    var body: some View {
        if let request = probe.request, request.pair.session == workspace.model.session,
           owner.map({ workspace.model.owns(workspace.model.scene(window), $0) }) ?? !workspace.curved,
           window == request.pair.reference || window == request.pair.target {
            GeometryReader3D { proxy in
                let size = proxy.size
                let space = proxy.coordinateSpace3D()
                let center = Point3D(x: size.width / 2, y: size.height / 2, z: size.depth / 2)
                let global = proxy.coordinateSpace3D(for: .global)
                let p = try? global.convert(value: center, from: space)
                let q = try? global.convert(value: Point3D(x: center.x + 10, y: center.y, z: center.z), from: space)
                let separation = (q?.x ?? .nan) - (p?.x ?? .nan)
                let control = separation.isFinite && abs(separation) > 0.01
                Color.clear.onAppear {
                    probe.record(.init(space: space, center: center, size: size, control: control),
                                 window: window, ticket: request.id)
                }
            }
            .id(request.id)
            .allowsHitTesting(false)
        }
    }
}

@available(visionOS 26, *)
struct LayoutMeasurement: View {
    @EnvironmentObject private var probe: LayoutProbe
    let model: WorkspaceModel

    var body: some View {
        let ids = model.apps.map(\.id).sorted()
        if let first = ids.first {
            let pair = LayoutProbe.Pair(session: model.session, reference: ids.count > 1 ? first : 0,
                                        target: ids.count > 1 ? ids[1] : first)
            HStack {
                Button("Measure layout", systemImage: "ruler") { probe.measure(pair) }
                    .disabled(probe.request != nil)
                Spacer()
                Text(pair.label).foregroundStyle(.secondary)
            }
            ForEach(Array(probe.results(for: pair).enumerated()), id: \.offset) { index, value in
                Text("\(index + 1). \(value)").font(.footnote.monospacedDigit())
                    .frame(maxWidth: .infinity, alignment: .leading)
            }
        }
    }
}

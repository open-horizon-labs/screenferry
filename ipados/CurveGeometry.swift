import Foundation

// In metres, centred on the volume. +Z faces the viewer. The two ends of
// the arc are nearer than the centre; the length along it preserves pixels.
struct CurveGeometry: Equatable {
    static let strips = 16
    static let segments = strips * 8
    static let bends = [60, 90, 120]
    let angle: Float
    let radius: Float
    let height: Float
    let depth: Float
    let width: Float
    let rail: Float

    init?(bounds: SIMD3<Float>, aspect: Float, degrees: Int, desktop: Bool = true) {
        guard bounds.x > 0, bounds.y > 0, bounds.z > 0, aspect > 0, (30...120).contains(degrees) else { return nil }
        let arc = Float(degrees) * .pi / 180
        let side = desktop ? min(0.16, bounds.x * 0.16) : 0
        let half = arc / 2
        // The ends project farther out than the chord. From the cylinder
        // center the mid-depth plane is r·(1 + cos(half))/2 away.
        // Fit both projected edges there before allocating the rail.
        let projectedWidth = (1 + cos(half)) * tan(half)
        let r = min((bounds.x * 0.96 - side) / projectedWidth,
                    bounds.y * 0.96 * aspect / arc,
                    bounds.z * 0.86 / (1 - cos(half)))
        radius = r
        angle = arc
        rail = side
        height = arc * r / aspect
        width = 2 * r * sin(half)
        depth = r * (1 - cos(half))
    }

    func point(_ u: Float, _ v: Float) -> SIMD3<Float> {
        let a = (u - 0.5) * angle
        return [radius * sin(a) - rail / 2, (v - 0.5) * height, radius * (1 - cos(a)) - depth / 2]
    }

    // The transparent UIKit surfaces are chords, not tangent planes. Their
    // edges meet exactly. UIKit maps hits into each strip's local coordinates.
    func strip(_ i: Int) -> (center: SIMD3<Float>, width: Float, yaw: Float) {
        let n = Float(Self.strips)
        let center = (point(Float(i) / n, 0.5) + point(Float(i+1) / n, 0.5)) / 2
        return (center, 2 * radius * sin(angle / (2*n)), angle * (0.5 - (Float(i)+0.5) / n))
    }

    func vertices() -> (positions: [SIMD3<Float>], uv: [SIMD2<Float>], indices: [UInt32]) {
        var positions = [SIMD3<Float>](), uv = [SIMD2<Float>](), indices = [UInt32]()
        positions.reserveCapacity(2 * (Self.segments + 1))
        uv.reserveCapacity(positions.capacity)
        indices.reserveCapacity(Self.segments * 6)
        for i in 0...Self.segments {
            let u = Float(i) / Float(Self.segments)
            positions.append(point(u, 0)); positions.append(point(u, 1))
            uv.append([u, 0]); uv.append([u, 1])
            if i == Self.segments { break }
            let j = UInt32(2 * i)
            indices += [j, j+2, j+1, j+1, j+2, j+3]
        }
        return (positions, uv, indices)
    }
}

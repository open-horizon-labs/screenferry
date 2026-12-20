import Foundation

// Metres relative to the window. +Z faces the viewer.
struct CurveGeometry: Equatable {
    static let strips = 16
    static let segments = strips * 8
    let angle: Float
    let radius: Float
    let height: Float
    let width: Float
    let front: Float
    let depthScale: Float
    static let inputLift: Float = 0.0005

    // For depth the system can't display, use a gentler perspective than
    // viewing from one radius away (which shrank the center by 1/3 at 120°).
    private static let eyeRadii: Float = 2.5

    init?(window: SIMD3<Float>, metresPerPoint: Float, backPoints: Float, aspect: Float, degrees: Int) {
        guard window.x > 0, window.y > 0, metresPerPoint > 0, aspect > 0, (30...120).contains(degrees) else { return nil }
        let arc = Float(degrees) * .pi / 180
        let half = arc / 2
        // Fit the full chord, including the slight forward projection.
        let fit = 1 - min(0.04, 24 * metresPerPoint / max(window.x, window.y))
        let r = min(window.x / (2 * sin(half)), window.y * aspect / arc) * fit
        radius = r
        angle = arc
        height = arc * r / aspect
        width = 2 * r * sin(half)
        // Put the center inside the granted back plane. Use the horizontal
        // projection margin for a little forward relief before compressing Z.
        let depth = r * (1 - cos(half))
        let back = max(0, backPoints - 2) * metresPerPoint
        front = min(max(0, depth - back), 48 * metresPerPoint, r * (1 - fit) * 0.75)
        depthScale = min(1, (front + back) / depth)
    }

    // When the system clips Z, preserve the missing perspective in the
    // mesh. Full physical depth needs no scaling.
    private func columnScale(_ recession: Float) -> Float {
        (Self.eyeRadii + depthScale * recession) / (Self.eyeRadii + recession)
    }

    // A UIKit hit interpolates linearly along a chord, not along the
    // cylinder. Intersect its viewing ray with the projected video instead.
    private func chord(_ u: Float) -> (index: Float, start: SIMD3<Float>, delta: SIMD3<Float>) {
        let n = Float(Self.strips)
        let i = max(0, min(n - 1, floor(u * n)))
        let start = point(i/n, 0.5)
        return (i, start, point((i+1)/n, 0.5) - start)
    }

    func videoPoint(_ hit: CGPoint) -> CGPoint {
        let u = Float(hit.x), n = Float(Self.strips)
        let (i, start, delta) = chord(u)
        let p = start + delta * (u*n - i)
        let depth = Self.eyeRadii * radius + front - p.z
        let ray = atan2(p.x, depth)
        let a = ray + asin((Self.eyeRadii - cos(angle/2)) * sin(ray))
        let scale = (Self.eyeRadii + cos(a) - cos(angle/2)) * radius / depth
        return CGPoint(x: CGFloat(0.5 + a/angle), y: 0.5 + (hit.y - 0.5) * CGFloat(scale))
    }

    // Inverse for the desktop cursor, including a cursor spanning two strips.
    func stripPoint(_ video: CGPoint) -> CGPoint {
        let u = Float(video.x)
        let (i, start, delta) = chord(u)
        let a = (u - 0.5) * angle
        let distance = Self.eyeRadii + cos(a) - cos(angle/2)
        let slope = sin(a) / distance
        let depth = Self.eyeRadii * radius + front - start.z
        let t = (slope * depth - start.x) / (delta.x + slope * delta.z)
        let scale = (depth - t * delta.z) / (radius * distance)
        return CGPoint(x: CGFloat((i+t)/Float(Self.strips)), y: 0.5 + (video.y - 0.5) * CGFloat(scale))
    }

    func point(_ u: Float, _ v: Float) -> SIMD3<Float> {
        let a = (u - 0.5) * angle
        let recession = cos(a) - cos(angle / 2)
        let scale = columnScale(recession)
        return [radius * sin(a) * scale, (v - 0.5) * height * scale,
                front - depthScale * radius * recession]
    }

    // The transparent UIKit surfaces are chords, not tangent planes. Their
    // edges meet exactly. UIKit maps hits into each strip's local coordinates.
    func strip(_ i: Int) -> (center: SIMD3<Float>, width: Float, yaw: Float) {
        let n = Float(Self.strips)
        let a = point(Float(i) / n, 0.5), b = point(Float(i+1) / n, 0.5)
        let delta = b - a
        return ((a + b) / 2, hypot(delta.x, delta.z), atan2(-delta.z, delta.x))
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

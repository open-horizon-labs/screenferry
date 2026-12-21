import Foundation

// Metres relative to the window. +Z faces the viewer.
struct CurveGeometry: Equatable {
    static let segments = 128
    let angle: Float
    let radius: Float
    let height: Float
    let width: Float
    let front: Float
    let depthScale: Float
    private let plane: SIMD2<Float>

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
        plane = [window.x, window.y]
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

    // Hardware pointers use the window plane. Pinches hit the mesh directly.
    // Both maps use the same projection as the rendered video.
    func meshPoint(_ hit: SIMD3<Float>) -> CGPoint {
        let eye = Self.eyeRadii * radius + front
        let factor = eye / (eye - hit.z)
        return videoPoint(CGPoint(x: CGFloat(0.5 + hit.x * factor / plane.x),
                                  y: CGFloat(0.5 - hit.y * factor / plane.y)))
    }
    func videoPoint(_ hit: CGPoint) -> CGPoint {
        let eye = Self.eyeRadii * radius + front
        let ray = atan2((Float(hit.x) - 0.5) * plane.x, eye)
        let sine = (Self.eyeRadii - cos(angle/2)) * sin(ray)
        let a = ray + asin(min(1, max(-1, sine)))
        let scale = (Self.eyeRadii + cos(a) - cos(angle/2)) * radius / eye
        return CGPoint(x: CGFloat(0.5 + a/angle), y: 0.5 + (hit.y - 0.5) * CGFloat(scale * plane.y / height))
    }

    func surfacePoint(_ video: CGPoint) -> CGPoint {
        let a = (Float(video.x) - 0.5) * angle
        let scale = (Self.eyeRadii * radius + front) / ((Self.eyeRadii + cos(a) - cos(angle/2)) * radius)
        return CGPoint(x: CGFloat(0.5 + radius * sin(a) * scale / plane.x),
                       y: 0.5 + (video.y - 0.5) * CGFloat(height * scale / plane.y))
    }

    func point(_ u: Float, _ v: Float) -> SIMD3<Float> {
        let a = (u - 0.5) * angle
        let recession = cos(a) - cos(angle / 2)
        let scale = columnScale(recession)
        return [radius * sin(a) * scale, (v - 0.5) * height * scale,
                front - depthScale * radius * recession]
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

// Keep the gaze target from pinch-down. Hand motion is in SwiftUI points,
// independent of the app resolution, window depth and angle of the mesh.
struct CurvePinch {
    let target: CGPoint
    let start: CGPoint
    private(set) var dragged = false
    private var sent = 0
    private var lastTime: TimeInterval
    private var lastY: CGFloat
    private(set) var velocity: CGFloat = 0
    var remainder: CGFloat { start.y - lastY - CGFloat(sent * 16) }

    init(target: CGPoint, start: CGPoint, time: TimeInterval) {
        self.target = target
        self.start = start
        lastY = start.y
        lastTime = time
    }

    mutating func update(_ point: CGPoint, time: TimeInterval) -> Int {
        let dt = time - lastTime
        if dt > 0 {
            // A held pinch is a stop, not a delayed flick. Smooth out the
            // small, irregular final samples reported by spatial tracking.
            let speed = (lastY - point.y) / dt
            if dt > 0.10 { velocity = 0 }
            else if velocity * speed < 0 { velocity = speed }
            else { velocity += (speed - velocity) * (1 - exp(-dt / 0.035)) }
            lastY = point.y
            lastTime = time
        }
        let dy = start.y - point.y
        if !dragged { dragged = hypot(point.x - start.x, dy) >= 10 }
        let steps = Int((dy - CGFloat(sent * 16)) / 16)
        sent += steps
        return steps
    }
}

// Integrate velocity over elapsed time, not frames. Linux takes whole
// wheel steps, so carry the drag's unspent fraction across release.
struct ScrollMomentum {
    private(set) var app = 0
    private(set) var target = CGPoint.zero
    private var velocity: CGFloat = 0
    private var remainder: CGFloat = 0
    private var lastTime: TimeInterval = 0

    mutating func start(app: Int, target: CGPoint, velocity: CGFloat, remainder: CGFloat, now: TimeInterval) {
        self.app = app
        self.target = target
        self.velocity = abs(velocity) >= 180 ? min(1440, max(-1440, velocity)) : 0
        self.remainder = remainder
        lastTime = now
    }

    mutating func cancel() { velocity = 0 }

    mutating func advance(_ now: TimeInterval) -> Int {
        guard velocity != 0, now > lastTime else { return 0 }
        let dt = now - lastTime
        lastTime = now
        guard dt <= 0.10 else { cancel(); return 0 }
        let decay = exp(-6 * dt)
        remainder += velocity * (1 - decay) / 6
        velocity *= decay
        let steps = Int(remainder / 16)
        remainder -= CGFloat(steps * 16)
        if abs(velocity) < 48 { cancel() }
        return steps
    }
}

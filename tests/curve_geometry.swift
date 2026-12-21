// swiftc ipados/CurveGeometry.swift tests/curve_geometry.swift -o build/check-curve && build/check-curve
import Foundation
import CoreGraphics

@main struct CheckCurve {
    static func main() {
        let shapes: [(Float, Float)] = [(2240,1260), (2944,1260), (4096,1152), (5120,1440)]
        let windows: [SIMD3<Float>] = [[1.8,1,0], [1,0.32,0], [0.45,0.85,0]]
        let metre: Float = 0.001
        precondition(CurveGeometry(window: .zero, metresPerPoint: metre, backPoints: 66, aspect: 1, degrees: 90) == nil)
        for bounds in windows {
            for (width,height) in shapes {
                for bend in [60,90,120] {
                    let arc = CurveGeometry(window: bounds, metresPerPoint: metre, backPoints: 66, aspect: width/height, degrees: bend)!
                    let mesh = arc.vertices()
                    precondition(abs(arc.radius * arc.angle / arc.height - width / height) < 0.00001)
                    precondition(arc.point(0,0).z > arc.point(0.5,0).z)
                    precondition(arc.width < bounds.x && arc.height < bounds.y)
                    precondition(mesh.uv.first == [0,0] && mesh.uv.last == [1,1])
                    for i in stride(from: 0, to: mesh.indices.count, by: 3) {
                        let a = mesh.positions[Int(mesh.indices[i])]
                        let b = mesh.positions[Int(mesh.indices[i+1])] - a
                        let c = mesh.positions[Int(mesh.indices[i+2])] - a
                        precondition(b.x * c.y - b.y * c.x > 0, "back-facing triangle")
                    }
                    // Project the actual mesh through the eye onto the single
                    // input plane. A round trip alone could hide two wrong maps.
                    for (p, uv) in zip(mesh.positions, mesh.uv) {
                        let eye = 2.5 * arc.radius + arc.front
                        let hit = CGPoint(x: CGFloat(0.5 + p.x * eye / (eye - p.z) / bounds.x),
                                          y: CGFloat(0.5 + p.y * eye / (eye - p.z) / bounds.y))
                        let meshHit = arc.meshPoint(p)
                        precondition(abs(meshHit.x - CGFloat(uv.x)) * CGFloat(width) < 0.1)
                        precondition(abs(meshHit.y - CGFloat(1 - uv.y)) * CGFloat(height) < 0.1)
                        let video = arc.videoPoint(hit)
                        precondition(abs(video.x-CGFloat(uv.x))*CGFloat(width) < 0.1, "pointer drift")
                        precondition(abs(video.y-CGFloat(uv.y))*CGFloat(height) < 0.1, "scroll target drift")
                        let cursor = arc.surfacePoint(video)
                        precondition(abs(cursor.x-hit.x)*CGFloat(width) < 0.1)
                        precondition(abs(cursor.y-hit.y)*CGFloat(height) < 0.1)
                    }
                }
            }
        }
        for degree in stride(from: 30, through: 120, by: 5) {
            for (w,h) in shapes + [(640,1200), (1500,1000)] {
                for bounds in windows {
                    let arc = CurveGeometry(window: bounds, metresPerPoint: metre, backPoints: 66, aspect: w/h, degrees: degree)!
                    let mesh = arc.vertices()
                    for p in mesh.positions {
                        precondition(abs(p.x) < bounds.x / 2 && abs(p.y) < bounds.y / 2)
                        precondition(p.z >= -64.01 * metre && p.z <= 48.01 * metre, "clipped window depth")
                    }
                    for (p, uv) in zip(mesh.positions, mesh.uv) {
                        let projected = p.x * arc.radius / (arc.radius - p.z)
                        precondition(abs(projected) < bounds.x / 2)
                        if uv.x == 0 || uv.x == 1 {
                            precondition(abs(abs(p.x) - arc.width / 2) < 0.00001)
                        }
                    }
                }
            }
        }
        for scale: Float in [0.0006, 0.001, 0.0014] {
            for bend in [60, 90, 120] {
                for width: Float in [960, 1428, 2730, 960] {
                    // Enlarge the window with a fixed grant, then reduce and
                    // restore the grant without a resize or a new video frame.
                    for back: Float in [128, 0, 66, 900] {
                        let arc = CurveGeometry(window: [width * scale, width * 0.56 * scale, 0],
                                                metresPerPoint: scale, backPoints: back, aspect: 16.0/9, degrees: bend)!
                        precondition(arc.point(0.5,0.5).z / scale >= -back - 0.01)
                        if back == 900 { precondition(arc.depthScale == 1) }
                        if back == 128 && width >= 1428 { precondition(arc.depthScale < 1) }
                        for uv in [CGPoint(x: 0.02, y: 0.15), CGPoint(x: 0.5, y: 0.5), CGPoint(x: 0.98, y: 0.85)] {
                            let mapped = arc.videoPoint(arc.surfacePoint(uv))
                            precondition(abs(mapped.x - uv.x) * CGFloat(width) < 0.01)
                            precondition(abs(mapped.y - uv.y) * CGFloat(width) < 0.01)
                        }
                    }
                }
            }
        }
        // The 3006×714 app at 120° looked flat even though the mesh fit.
        // Compare its actual silhouette to a free cylinder from a fixed
        // eye point; synthetic perspective must disappear at full depth.
        for (w,h): (Float,Float) in [(3006,714),(1386,840),(4096,1152),(960,600)] {
            for back: Float in [0, 66, 128, 2000] {
                var previous: Float = 1
                for bend in [60,90,120] {
                    let arc = CurveGeometry(window: [w*metre,h*metre,0], metresPerPoint: metre,
                                            backPoints: back, aspect: w/h, degrees: bend)!
                    let mesh = arc.vertices()
                    let top = mesh.positions[CurveGeometry.segments+1]
                    let rim = mesh.positions[1]
                    let center = top.y / rim.y / (1 + (rim.z - top.z) / (2.5 * arc.radius))
                    precondition(previous - center > 0.045, "angle change looks flat")
                    previous = center
                    if back == 0 {
                        precondition(top.y < 0.96 * rim.y, "flat under depth clamp")
                        precondition(top.y > 0.83 * rim.y, "excess gap above move bar")
                    }
                    if back == 2000 { precondition(top.y == rim.y, "double curvature") }
                    for (p,uv) in zip(mesh.positions,mesh.uv) {
                        let a = (uv.x - 0.5) * arc.angle
                        let d = 2.5 + cos(a) - cos(arc.angle/2)
                        let z = 2.5 + (rim.z - p.z) / arc.radius
                        precondition(abs(p.x/z - arc.radius*sin(a)/d) < 0.00001)
                        precondition(abs(p.y/z - (uv.y-0.5)*arc.height/d) < 0.00001)
                        let source = CGPoint(x: CGFloat(uv.x), y: CGFloat(uv.y))
                        let hit = arc.surfacePoint(source)
                        precondition((-0.001...1.001).contains(hit.x), "unreachable horizontal edge")
                        precondition((-0.001...1.001).contains(hit.y), "unreachable edge")
                        let video = arc.videoPoint(hit)
                        precondition(abs(video.x-source.x) * CGFloat(w) < 0.01, "horizontal input drift")
                        precondition(abs(video.y-source.y) * CGFloat(h) < 0.01, "vertical input drift")
                    }
                }
            }
        }
        let target = CGPoint(x: 0.73, y: 0.35)
        var pinch = CurvePinch(target: target, start: CGPoint(x: 330, y: 220), time: 0)
        precondition(pinch.update(CGPoint(x: 331, y: 218), time: 0.01) == 0 && !pinch.dragged)
        precondition(pinch.update(CGPoint(x: 320, y: 205), time: 0.03) == 0 && pinch.dragged)
        precondition(pinch.update(CGPoint(x: 110, y: 170), time: 0.06) == 3)
        precondition(pinch.velocity > 500 && pinch.remainder == 2)
        precondition(pinch.update(CGPoint(x: 115, y: 170), time: 0.25) == 0 && pinch.velocity == 0)
        precondition(pinch.update(CGPoint(x: 120, y: 191), time: 0.28) == -1)
        precondition(pinch.update(CGPoint(x: 300, y: 220), time: 0.31) == -2 && pinch.dragged && pinch.target == target)
        precondition(pinch.velocity < -500)
        func coast(_ speed: CGFloat, _ fps: Int, remainder: CGFloat = 0) -> Int {
            var glide = ScrollMomentum()
            glide.start(app: 7, target: target, velocity: speed, remainder: remainder, now: 0)
            var total = 0
            for frame in 1...fps {
                let steps = glide.advance(Double(frame) / Double(fps))
                if steps != 0 {
                    precondition(glide.app == 7 && glide.target == target)
                    precondition(CGFloat(steps) * speed > 0 && frame < fps * 2 / 3)
                }
                total += steps
            }
            return total
        }
        for rate in [60, 90, 120] {
            precondition(coast(150, rate) == 0)
            precondition(coast(600, rate) == 5 && coast(-600, rate) == -5)
            precondition(coast(600, rate, remainder: 9) == 6)
            precondition(coast(50_000, rate) == 14)
        }
        var glide = ScrollMomentum()
        glide.start(app: 0, target: target, velocity: 950, remainder: 0, now: 0)
        precondition(glide.advance(0.02) == 1)
        glide.cancel()
        precondition(glide.advance(0.04) == 0 && glide.advance(0.08) == 0)
        glide.start(app: 1, target: .zero, velocity: -1400, remainder: -12, now: 1)
        precondition(glide.advance(1.3) == 0 && glide.advance(1.32) == 0)
        print("PASS: momentum, reversed flicks, pauses, cancellation and frame stalls at 60/90/120 Hz")
        print("PASS: projected bends, resize, clipping and continuous input mapping at 60/90/120°")
    }
}

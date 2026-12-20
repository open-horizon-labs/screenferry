// swiftc ipados/CurveGeometry.swift tests/curve_geometry.swift -o build/check-curve && build/check-curve
import Foundation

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
                    for i in 0..<CurveGeometry.strips {
                        let s = arc.strip(i)
                        for step in 0...16 {
                            let t = Float(step) / 16
                            let x = s.width * (t - 0.5)
                            let p = s.center + SIMD3<Float>(x*cos(s.yaw), 0, -x*sin(s.yaw))
                            let u = (Float(i)+t)/Float(CurveGeometry.strips)
                            let hit = CGPoint(x: CGFloat(u), y: 0.25)
                            let video = arc.videoPoint(hit)
                            let target = arc.point(Float(video.x), Float(video.y))
                            let z = 2.5 * arc.radius + arc.front
                            let projection = (z-p.z)/(z-target.z)
                            precondition(abs(target.x*projection-p.x)*width/arc.width < 0.1, "pointer drift")
                            precondition(abs(target.y*projection/arc.height+0.25)*height < 0.1)
                            let cursor = arc.stripPoint(video)
                            precondition(abs(cursor.x-hit.x)*CGFloat(width) < 0.1)
                            precondition(abs(cursor.y-hit.y)*CGFloat(height) < 0.1)
                            if step == 0 || step == 16 {
                                let diff = p - arc.point(u,0.5)
                                precondition(abs(diff.x) + abs(diff.z) < 0.00001, "input seam")
                            }
                        }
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
                        for i in 0..<CurveGeometry.strips {
                            let p = arc.strip(i).center
                            precondition(p.z / scale > -back - 0.01 && p.z / scale < 49)
                            precondition(p.z > arc.point((Float(i)+0.5)/Float(CurveGeometry.strips),0.5).z)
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
                        let hit = arc.stripPoint(source)
                        precondition((-0.001...1.001).contains(hit.y), "unreachable edge")
                        let video = arc.videoPoint(hit)
                        precondition(abs(video.x-source.x) * CGFloat(w) < 0.01, "horizontal input drift")
                        precondition(abs(video.y-source.y) * CGFloat(h) < 0.01, "vertical input drift")
                    }
                }
            }
        }
        print("PASS: projected bends, resize, clipping, input seams and vertical mapping at 60/90/120°")
    }
}

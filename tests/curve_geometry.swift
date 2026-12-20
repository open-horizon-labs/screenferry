// swiftc ipados/CurveGeometry.swift tests/curve_geometry.swift -o build/check-curve && build/check-curve
import Foundation

@main struct CheckCurve {
    static func main() {
        let shapes: [(Float, Float)] = [(2240,1260), (2944,1260), (4096,1152), (5120,1440)]
        let windows: [SIMD3<Float>] = [[1.8,1,0], [1,0.32,0], [0.45,0.85,0]]
        precondition(CurveGeometry(window: .zero, aspect: 1, degrees: 90) == nil)
        for bounds in windows {
            for (width,height) in shapes {
                for bend in [60,90,120] {
                    let arc = CurveGeometry(window: bounds, aspect: width/height, degrees: bend)!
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
                            let angle = atan2(p.x, arc.radius - p.z - arc.depth - 2 * CurveGeometry.inputLift)
                            precondition(abs(angle / arc.angle + 0.5 - u) * width < 0.1, "pointer drift")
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
                    let arc = CurveGeometry(window: bounds, aspect: w/h, degrees: degree)!
                    let mesh = arc.vertices()
                    for p in mesh.positions {
                        precondition(abs(p.x) < bounds.x / 2 && abs(p.y) < bounds.y / 2)
                        precondition(p.z + CurveGeometry.inputLift < 0, "input or image occludes a menu")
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
        print("PASS: in-place desktop/app bounds and menu clearance, 30–120°, both ultrawide edges and input seams")
    }
}

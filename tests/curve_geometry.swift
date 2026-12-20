// swiftc ipados/CurveGeometry.swift tests/curve_geometry.swift -o build/check-curve && build/check-curve
import Foundation

@main struct CheckCurve {
    static func main() {
        let shapes: [(Float, Float)] = [(2240,1260), (2944,1260), (4096,1152), (5120,1440)]
        let volumes: [SIMD3<Float>] = [[1.8,1,0.65], [1,0.32,0.5], [1.6,1,0.12]]
        precondition(CurveGeometry(bounds: .zero, aspect: 1, degrees: 90) == nil)
        for bounds in volumes {
            for (width,height) in shapes {
                for bend in [60,90,120] {
                    let arc = CurveGeometry(bounds: bounds, aspect: width/height, degrees: bend)!
                    let mesh = arc.vertices()
                    precondition(abs(arc.radius * arc.angle / arc.height - width / height) < 0.00001)
                    precondition(arc.point(0,0).z > arc.point(0.5,0).z)
                    precondition(arc.width + arc.rail <= bounds.x && arc.height < bounds.y && arc.depth < bounds.z)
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
                            let angle = atan2(p.x + arc.rail/2, arc.radius - p.z - arc.depth/2)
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
                for bounds in volumes {
                    for desktop in [true,false] {
                        let arc = CurveGeometry(bounds: bounds, aspect: w/h, degrees: degree, desktop: desktop)!
                        precondition((arc.rail > 0) == desktop)
                        precondition(arc.radius * arc.angle + arc.rail < bounds.x)
                        let eye = arc.radius - arc.depth / 2
                        for u: Float in [0,1] {
                            let end = arc.point(u, 0.5)
                            let projected = (end.x + arc.rail / 2) * eye / (eye - end.z)
                            precondition(2 * abs(projected) + arc.rail < bounds.x, "projected edge clipped")
                        }
                        for p in arc.vertices().positions {
                            precondition(abs(p.x) < bounds.x / 2 && abs(p.y) < bounds.y / 2)
                            precondition(abs(p.z) + 0.0005 < bounds.z / 2)
                        }
                        for index in [0, CurveGeometry.strips - 1] {
                            let strip = arc.strip(index)
                            precondition(abs(strip.center.x) + strip.width / 2 < bounds.x / 2)
                        }
                    }
                }
            }
        }
        print("PASS: Desktop and app bounds, 30–120°, including 4096 and 5120 ultrawide; input seams and mesh geometry")
    }
}

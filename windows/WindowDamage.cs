using System;
using System.Drawing;
using static Screenferry.VideoCom;

namespace Screenferry;

internal static unsafe class WindowDamage
{
    // IDirect3D11CaptureFrame2 is optional. Keep the default ReportOnly
    // mode: even after a lost update we must be able to copy the whole frame.
    // Return -1 for unknown/full, never interpret missing metadata as idle.
    public static int Read(nint frame, int width, int height, Span<Rectangle> rects)
    {
        Guid iid = new("37869cfa-2b48-5ebf-9afb-dffd805defdb");
        nint info = 0, view = 0;
        if (((delegate* unmanaged[Stdcall]<nint, Guid*, nint*, int>)Method(frame, 0))(frame, &iid, &info) < 0)
            return -1;
        try
        {
            if (((delegate* unmanaged[Stdcall]<nint, nint*, int>)Method(info, 6))(info, &view) < 0 || view == 0)
                return -1;
            // IVectorView<Windows.Graphics.RectInt32>.Size / GetMany.
            // Both RectInt32 and Rectangle are sequential four-int XYWH.
            uint count, copied;
            if (((delegate* unmanaged[Stdcall]<nint, uint*, int>)Method(view, 7))(view, &count) < 0 ||
                count == 0 || count > rects.Length) return -1;
            fixed (Rectangle* buffer = rects)
                if (((delegate* unmanaged[Stdcall]<nint, uint, uint, Rectangle*, uint*, int>)Method(view, 9))(
                        view, 0, count, buffer, &copied) < 0 || copied != count) return -1;
            int area = 0;
            foreach (var rect in rects[..(int)count])
            {
                if (rect.X < 0 || rect.Y < 0 || rect.Width <= 0 || rect.Height <= 0 ||
                    rect.Width > width - rect.X || rect.Height > height - rect.Y) return -1;
                area += rect.Width * rect.Height;
                if (area >= width * height / 2) return -1;
            }
            return (int)count;
        }
        finally { Release(ref view); Release(ref info); }
    }
}

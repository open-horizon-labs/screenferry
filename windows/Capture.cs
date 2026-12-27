using System;
using System.IO;
using System.Runtime.InteropServices;
using System.Windows.Media;
using System.Windows.Media.Imaging;

namespace Screenferry;

internal static class Capture
{
    public static System.Drawing.Rectangle Bounds(IntPtr hwnd)
    {
        if (IsIconic(hwnd) || !GetWindowDisplayAffinity(hwnd, out uint affinity) || affinity != 0
            || !GetWindowRect(hwnd, out var bounds))
            throw new InvalidOperationException();
        int width = bounds.Right - bounds.Left, height = bounds.Bottom - bounds.Top;
        if (width <= 0 || height <= 0 || (long)width * height > 16 * 1024 * 1024)
            throw new InvalidOperationException();
        return new(bounds.Left, bounds.Top, width, height);
    }

    // Print directly into a private bitmap. Never copy a rectangle from the desktop:
    // an overlapping window would disclose pixels outside the requested capability.
    public static byte[] Window(IntPtr hwnd, out System.Drawing.Rectangle bounds)
    {
        bounds = Bounds(hwnd);
        int width = bounds.Width, height = bounds.Height;
        var info = new BitmapInfo
        {
            Size = Marshal.SizeOf<BitmapInfo>(), Width = width, Height = -height, Planes = 1, Bits = 32
        };
        var dc = CreateCompatibleDC(0);
        if (dc == 0)
            throw new InvalidOperationException();
        IntPtr bitmap = 0, previous = 0;
        try
        {
            const int renderFullContent = 2;
            bitmap = CreateDIBSection(dc, ref info, 0, out var pixels, 0, 0);
            if (bitmap == 0 || (previous = SelectObject(dc, bitmap)) == 0
                || !PrintWindow(hwnd, dc, renderFullContent) || !GdiFlush())
                throw new InvalidOperationException();
            var frame = BitmapSource.Create(width, height, 96, 96, PixelFormats.Bgr32, null,
                pixels, width * height * 4, width * 4);
            var encoder = new PngBitmapEncoder();
            encoder.Frames.Add(BitmapFrame.Create(frame));
            using var png = new MemoryStream();
            encoder.Save(png);
            if (png.Length > 4 * 1024 * 1024)
                throw new InvalidOperationException();
            return png.ToArray();
        }
        finally
        {
            if (previous != 0) SelectObject(dc, previous);
            if (bitmap != 0) DeleteObject(bitmap);
            DeleteDC(dc);
        }
    }

    [StructLayout(LayoutKind.Sequential)]
    private struct Rect { public int Left, Top, Right, Bottom; }

    [StructLayout(LayoutKind.Sequential)]
    private struct BitmapInfo
    {
        public int Size, Width, Height;
        public ushort Planes, Bits;
        public uint Compression, SizeImage;
        public int XPels, YPels;
        public uint Colors, Important;
    }

    [DllImport("user32.dll")] private static extern bool IsIconic(IntPtr hwnd);
    [DllImport("user32.dll")] private static extern bool GetWindowRect(IntPtr hwnd, out Rect bounds);
    [DllImport("user32.dll")] private static extern bool GetWindowDisplayAffinity(IntPtr hwnd, out uint affinity);
    [DllImport("user32.dll")] private static extern bool PrintWindow(IntPtr hwnd, IntPtr dc, int flags);
    [DllImport("gdi32.dll")] private static extern IntPtr CreateCompatibleDC(IntPtr dc);
    [DllImport("gdi32.dll")] private static extern bool DeleteDC(IntPtr dc);
    [DllImport("gdi32.dll")] private static extern IntPtr CreateDIBSection(IntPtr dc, ref BitmapInfo info, int usage, out IntPtr bits, IntPtr section, int offset);
    [DllImport("gdi32.dll")] private static extern IntPtr SelectObject(IntPtr dc, IntPtr bitmap);
    [DllImport("gdi32.dll")] private static extern bool DeleteObject(IntPtr obj);
    [DllImport("gdi32.dll")] private static extern bool GdiFlush();
}

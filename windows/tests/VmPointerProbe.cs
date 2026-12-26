using System;
using System.Drawing;
using System.IO;
using System.IO.Pipes;
using System.Runtime.InteropServices;
using System.Text;
using System.Threading;
using System.Threading.Tasks;
using System.Windows.Forms;

internal static class VmPointerProbe
{
    [StructLayout(LayoutKind.Sequential)] private struct LastInput { public uint Size, Tick; }
    [DllImport("user32.dll")] private static extern bool GetLastInputInfo(ref LastInput value);
    [DllImport("user32.dll")] private static extern bool SetProcessDpiAwarenessContext(IntPtr context);

    [STAThread]
    private static int Main(string[] args)
    {
        if (args.Length != 2 || !SetProcessDpiAwarenessContext(new IntPtr(-4))) return 2;
        string output = args[0];
        var idle = new LastInput { Size = (uint)Marshal.SizeOf(typeof(LastInput)) };
        if (!GetLastInputInfo(ref idle) || unchecked((uint)Environment.TickCount - idle.Tick) < 5000)
        {
            File.WriteAllText(output, "FAIL: desktop not idle; no click sent");
            return 2;
        }
        try
        {
            var display = VmPointer.TestDisplay(args[1]);
            using (var window = new ProbeWindow(display, output, args[1])) Application.Run(window);
        }
        catch (Exception ex) { File.WriteAllText(output, "FAIL: " + ex.GetType().Name); }
        return 0;
    }

    private sealed class ProbeWindow : Form
    {
        private readonly string output, instance;
        private readonly Rectangle display;
        private int clicks;
        private readonly AutoResetEvent clicked = new AutoResetEvent(false);
        private readonly System.Windows.Forms.Timer limit = new System.Windows.Forms.Timer { Interval = 11000 };

        public ProbeWindow(Rectangle display, string output, string instance)
        {
            this.display = display; this.output = output; this.instance = instance;
            Text = "Screenferry disposable pointer test";
            TopMost = true;
            BackColor = Color.SteelBlue;
            StartPosition = FormStartPosition.Manual;
            Size = new Size(460, 200);
            Location = new Point(display.Left + (display.Width - Width) / 2, display.Top + (display.Height - Height) / 2);
            limit.Tick += (s, e) => Finish("FAIL: isolated click timed out");
        }

        protected override bool ShowWithoutActivation { get { return true; } }
        protected override void OnMouseDown(MouseEventArgs e)
        {
            if (e.Button == MouseButtons.Left) { ++clicks; clicked.Set(); }
            base.OnMouseDown(e);
        }

        protected override void OnShown(EventArgs e)
        {
            base.OnShown(e);
            VmPointer.TestTarget = Handle;
            var point = PointToScreen(new Point(ClientSize.Width / 2, ClientSize.Height / 2));
            limit.Start();
            Task.Run(() =>
            {
                try
                {
                    for (int i = 0; i < 2; i++) Probe(point);
                    if (clicks != 2) throw new IOException();
                    BeginInvoke((Action)(() => Finish("PASS: two real aux-monitor clicks over two independent attachments")));
                }
                catch (Exception ex) { BeginInvoke((Action)(() => Finish("FAIL: " + ex.GetType().Name))); }
            });
        }

        private void Probe(Point point)
        {
            var name = "Screenferry.Pointer.Test." + Guid.NewGuid().ToString("N");
            using (var server = new NamedPipeServerStream(name, PipeDirection.InOut, 1))
            using (var client = new NamedPipeClientStream(".", name, PipeDirection.InOut))
            {
                var work = Task.Run(() => { server.WaitForConnection(); VmPointer.TestInput(server, instance); });
                client.Connect(1000);
                Expect(client);
                Record(client, 30, 0, 0);
                Expect(client);
                int x = (int)((point.X - display.Left) * 65535L / (display.Width - 1));
                int y = (int)((point.Y - display.Top) * 65535L / (display.Height - 1));
                Record(client, 1, x, y);
                Record(client, 2, x, y);
                if (!clicked.WaitOne(1500)) throw new TimeoutException();
                Record(client, 31, 0, 0);
                Expect(client);
                client.Close();
                if (!work.Wait(1500)) throw new TimeoutException();
            }
        }

        private void Finish(string status)
        {
            if (!limit.Enabled) return;
            limit.Stop();
            File.WriteAllText(output, status);
            Close();
        }
    }

    private static void Record(Stream stream, byte op, int x, int y)
    {
        var record = new byte[] { op, (byte)(x >> 8), (byte)x, (byte)(y >> 8), (byte)y, 0, 0 };
        stream.Write(record, 0, record.Length);
        stream.Flush();
    }

    private static void Expect(Stream stream)
    {
        foreach (byte b in Encoding.ASCII.GetBytes("VDP1\n")) if (stream.ReadByte() != b) throw new IOException();
    }
}

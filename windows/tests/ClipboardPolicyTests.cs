using System;
using System.IO;
using System.Runtime.InteropServices;
using System.Text;
using Screenferry;

internal static class ClipboardPolicyTests
{
    internal static void Run(Action<bool, string> check)
    {
        static void Locked() => throw new UnauthorizedAccessException();
        static bool Unexpected() => throw new InvalidOperationException("Unexpected clipboard access");
        static void Active() { }

        void Expect(byte status, int exit, string line)
        {
            using var output = new MemoryStream();
            check(ClipboardPolicy.Report(status, output) == exit && Encoding.ASCII.GetString(output.ToArray()) == line,
                "Wrong clipboard response: expected " + line);
        }

        Expect(ClipboardPolicy.Check(Locked, Unexpected, Unexpected), 1, "LOCKED\n");
        Expect(ClipboardPolicy.Check(Active, () => false, Unexpected), 1, "BUSY\n");
        Expect(ClipboardPolicy.Check(Active, () => true, () => false), 1, "BUSY\n");
        int opened = 0;
        Expect(ClipboardPolicy.Check(Active, () => ++opened == 1, () => --opened == 0), 0, "READY\n");
        check(opened == 0, "Probe left clipboard open");
        bool locked = false;
        Expect(ClipboardPolicy.Check(() => { if (locked) Locked(); }, () => true, () => locked = true), 1, "LOCKED\n");
        foreach (byte response in new byte[] { 0, 1, 0xff, 0xfb })
        {
            using var output = new MemoryStream();
            try
            {
                ClipboardPolicy.Report(response, output);
                throw new InvalidOperationException("Accepted a write acknowledgement or echoed mode as a probe");
            }
            catch (IOException) { check(output.Length == 0, "Unknown broker returned a status"); }
        }

        uint sequence = 4;
        bool Write(Action set, Func<bool> available) => ClipboardPolicy.Write(Active, () => sequence, set, available);
        check(!ClipboardPolicy.Write(Locked, () => sequence, () => Unexpected(), Unexpected), "Locked write accepted");
        check(!Write(() => throw new COMException(), Unexpected), "OLE failure acknowledged");
        check(!Write(() => { }, () => true), "Stale Unicode text acknowledged");
        check(!Write(() => sequence++, () => false), "Missing Unicode text acknowledged");
        check(!Write(() => sequence++, () => { sequence++; return true; }), "Replacement acknowledged");
        check(Write(() => sequence++, () => true), "Fresh Unicode text rejected");
        Console.WriteLine("Clipboard policy checks passed.");
    }
}

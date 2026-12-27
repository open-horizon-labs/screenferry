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
        check(!ClipboardPolicy.Write(Active, () => sequence, () => Unexpected(), Unexpected, sequence - 1),
            "Stale PNG consent replaced a changed clipboard");
        check(ClipboardPolicy.Consent(Locked, () => sequence, Unexpected).Item1 == ClipboardPolicy.Locked,
            "A locked desktop showed a PNG approval");
        check(ClipboardPolicy.Consent(Active, () => sequence, () => false).Item1 == ClipboardPolicy.Declined,
            "A declined PNG offer was acknowledged");
        check(ClipboardPolicy.Consent(Active, () => sequence, () => { sequence++; return true; }).Item1 ==
            ClipboardPolicy.Busy, "PNG approval applied to a changed clipboard");
        check(ClipboardPolicy.Consent(Active, () => sequence, () => true) == (ClipboardPolicy.Ready, sequence),
            "A stable, accepted PNG offer was rejected");

        var png = Convert.FromBase64String("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAAEHRFWHRUZXN0AHByZXNlcnZlIG1l4FSQdAAAAA1JREFUeJxjEDKY0AAAAn0BU291GY0AAAAASUVORK5CYII=");
        // Check all cuts, including a good signature with truncated image or end chunks.
        check(ClipboardPolicy.PngLength(png) == png.Length, "Valid clipboard PNG was rejected");
        for (int i = 0; i < png.Length; i++)
            check(ClipboardPolicy.PngLength(png.AsSpan(0, i)) == 0, "Truncated PNG was accepted");
        var corrupt = (byte[])png.Clone();
        corrupt[44] ^= 1;
        check(ClipboardPolicy.PngLength(corrupt) == 0, "Corrupt PNG chunk was accepted");
        check(ClipboardPolicy.ReadPng(Active, () => sequence++, () => (ClipboardPolicy.Ready, png)) ==
            (ClipboardPolicy.Busy, null), "A PNG whose clipboard changed was returned");
        check(ClipboardPolicy.ReadPng(Active, () => sequence, () => (ClipboardPolicy.Ready, png)) ==
            (ClipboardPolicy.Ready, png), "PNG clipboard bytes were altered");

        const int limit = 1 << 20;
        static string? NoText() => throw new InvalidOperationException("Unexpected clipboard access");
        static uint NoSequence() => throw new InvalidOperationException("Unexpected clipboard access");

        void Reads(string name, char status, Func<string?> getText, Action? interactive = null,
            Func<uint>? count = null, Func<bool>? available = null, int max = limit, byte[]? expected = null)
        {
            byte got = ClipboardPolicy.Read(interactive ?? Active, count ?? (() => 7u), available ?? (() => true),
                getText, max, out var utf8);
            check(got == status, $"{name}: expected {status}, got {(char)got}");
            check(expected is null ? utf8 is null : utf8 is not null && utf8.AsSpan().SequenceEqual(expected),
                name + ": wrong text returned");
        }

        Action LockAfter(int allowed) => () => { if (allowed-- == 0) Locked(); };

        Reads("locked before read", 'l', NoText, Locked, NoSequence, Unexpected);
        Reads("locked after read", 'l', () => "secret", LockAfter(1));
        Reads("locked while empty", 'l', NoText, LockAfter(1), available: () => false);
        Reads("non-text clipboard", 'e', NoText, available: () => false);
        Reads("null text", 'e', () => null);
        Reads("empty text", 'e', () => "");
        Reads("busy clipboard", 'b', () => throw new COMException());
        uint changing = 7;
        Reads("changed mid-read", 'b', () => { changing++; return "stale"; }, count: () => changing);
        Reads("NUL", 't', () => "a\0b");
        Reads("unpaired surrogate", 't', () => "a\ud800");
        Reads("over limit in characters", 't', () => new string('a', limit + 1));
        Reads("over limit in bytes", 't', () => new string('é', limit / 2 + 1));
        var full = new string('é', limit / 2);
        Reads("exactly the limit", 'r', () => full, expected: Encoding.UTF8.GetBytes(full));
        Reads("unicode text", 'r', () => "naïve\r\n\ud83d\ude00", expected: "naïve\r\n\ud83d\ude00"u8.ToArray());

        foreach (var (status, line) in new[] { ('l', "LOCKED\n"), ('b', "BUSY\n"), ('e', "EMPTY\n"), ('t', "TOO_LARGE\n") })
        {
            using var error = new MemoryStream();
            check(ClipboardPolicy.Refuse((byte)status, error) == 1 && Encoding.ASCII.GetString(error.ToArray()) == line,
                "Wrong read refusal: expected " + line);
        }
        foreach (byte response in new byte[] { 0, 1, 0xfa, (byte)'r' })
        {
            using var error = new MemoryStream();
            try
            {
                ClipboardPolicy.Refuse(response, error);
                throw new InvalidOperationException("Accepted an unknown broker response as a refusal");
            }
            catch (IOException) { check(error.Length == 0, "Unknown broker returned a refusal"); }
        }
        Console.WriteLine("Clipboard policy checks passed.");
    }
}

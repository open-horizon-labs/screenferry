using System;
using System.Collections.Generic;
using System.ComponentModel;
using System.IO;
using System.Linq;
using System.Runtime.InteropServices;
using System.Security.Principal;
using System.Text.Json;
using System.Threading;

namespace Screenferry;

// Separate from capture tokens. Only the broker knows which installed Start
// entry a selection denotes. Neither a path nor a verb comes from the client.
internal static class AppLaunch
{
    private const int MaxApps = 2048, MaxBytes = 524288;
    private static readonly object Gate = new();
    private static readonly Queue<(long Until, Dictionary<string, StartApp> Apps)> Catalogs = new();

    public static void Serve(Stream pipe, SecurityIdentifier user, string? selection)
    {
        // Shell extensions run in an STA. Serialize lookup + activation so two
        // receivers do not both observe a closed application and start it twice.
        using var reply = new MemoryStream();
        Exception? failure = null;
        var thread = new Thread(() =>
        {
            try
            {
                if (!Monitor.TryEnter(Gate)) throw new InvalidOperationException();
                try
                {
                    Desktop.RequireInteractive();
                    while (Catalogs.TryPeek(out var oldest) && oldest.Until <= Environment.TickCount64)
                        Catalogs.Dequeue();
                    if (selection == null) List(reply);
                    else Open(reply, user, selection);
                }
                finally { Monitor.Exit(Gate); }
            }
            catch (Exception e) when (e is IOException or UnauthorizedAccessException or InvalidOperationException
                or ArgumentException or Win32Exception or ExternalException or InvalidCastException or NotSupportedException
                or DllNotFoundException or EntryPointNotFoundException or TimeoutException)
            {
                failure = e;
            }
        }) { IsBackground = true };
        thread.SetApartmentState(ApartmentState.STA);
        thread.Start();
        thread.Join();
        if (failure != null) throw new IOException("The Start selection was unavailable.", failure);
        Desktop.RequireInteractive();
        pipe.Write(reply.GetBuffer(), 0, (int)reply.Length);
    }

    private static void List(MemoryStream reply)
    {
        var choices = new Dictionary<string, StartApp>();
        reply.WriteByte((byte)'[');
        foreach (var app in StartCatalog.Discover())
        {
            string name = WindowTarget.Label(app.Name, 256);
            if (name.Length == 0) continue;
            string id = Guid.NewGuid().ToString("N");
            var entry = JsonSerializer.SerializeToUtf8Bytes(new { id, name });
            if (reply.Length + entry.Length + 3 > MaxBytes) break;
            if (choices.Count != 0) reply.WriteByte((byte)',');
            choices.Add(id, app);
            reply.Write(entry);
            if (choices.Count == MaxApps) break;
        }
        reply.Write("]\n"u8);
        if (Catalogs.Count == 4) Catalogs.Dequeue();
        Catalogs.Enqueue((Environment.TickCount64 + 120000, choices));
    }

    private static void Open(MemoryStream reply, SecurityIdentifier user, string selection)
    {
        StartApp? selected = null;
        foreach (var catalog in Catalogs)
            if (catalog.Apps.Remove(selection, out selected)) break;
        if (selected == null || !StartCatalog.Discover().Contains(selected)) throw new UnauthorizedAccessException();
        Desktop.RequireInteractive();
        bool reuse = WindowTarget.Reuse(selected, user);
        if (!reuse)
        {
            Desktop.RequireInteractive();
            selected.Launch();
        }

        // Activation may return before a splash window is replaced, or before a
        // desktop manager has placed it. Never substitute the foreground window.
        long until = Environment.TickCount64 + 10000;
        long stableSince = 0;
        byte[]? previous = null;
        do
        {
            reply.SetLength(0);
            WindowTarget.List(reply, user, selected);
            if (reply.Length > 3)
            {
                if (reuse) return;
                var current = reply.GetBuffer().AsSpan(0, (int)reply.Length);
                if (!current.SequenceEqual(previous))
                {
                    previous = current.ToArray();
                    stableSince = Environment.TickCount64;
                }
                else if (Environment.TickCount64 - stableSince >= 750) return;
            }
            else previous = null;
            Thread.Sleep(150);
        } while (Environment.TickCount64 < until);
        // An unidentifiable or unstable launch is not permission to open another window.
        reply.SetLength(0);
        reply.Write("[]\n"u8);
    }
}

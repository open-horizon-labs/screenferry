$ErrorActionPreference = 'Stop'

# Compiled, because interpreting each byte fell behind the mouse. This must stay
# C# 5 for the guest compiler and fit in one Windows command (see relay_command).
Add-Type @'
using System;
using System.IO;
using System.Runtime.InteropServices;
using System.Threading;
public static class Relay {
    [DllImport("kernel32")] static extern IntPtr GetStdHandle(int kind);
    [DllImport("kernel32")] static extern bool GetConsoleMode(IntPtr handle, out uint mode);
    [DllImport("kernel32")] static extern bool SetConsoleMode(IntPtr handle, uint mode);
    static readonly object gate = new object();
    static byte[] queue = new byte[8192];
    static int queued;
    static Exception ended;

    // 3 reads whole lines and 1 whatever has arrived. Neither one echoes.
    public static void Mode(uint read) {
        var input = GetStdHandle(-10);
        uint mode;
        if (!GetConsoleMode(input, out mode) || !SetConsoleMode(input, mode & ~7U | read)) throw new IOException("No console");
    }

    public static void Ack(Stream pipe) {
        foreach (char expected in "VDP1\n")
            if (pipe.ReadByte() != expected) throw new IOException("Guest refused");
        Console.WriteLine("SFVDP1_ACK");
    }

    // Drain the console on its own thread, so moves that arrive during a pipe
    // write replace each other. Clicks, releases and wheels keep their order.
    public static void Run(Stream pipe) {
        Mode(1);
        new Thread(Read) { IsBackground = true }.Start();
        var batch = new byte[queue.Length];
        for (;;) {
            int count;
            lock (gate) {
                while (queued == 0) {
                    if (ended != null) throw ended;
                    Monitor.Wait(gate);
                }
                var full = queue;
                queue = batch;
                batch = full;
                count = queued;
                queued = 0;
                Monitor.Pulse(gate);
            }
            int sent = 0;
            for (int next = 7; next <= count; next += 7) {
                bool control = batch[next - 7] == 30 || batch[next - 7] == 31;
                if (!control && next < count) continue;
                pipe.Write(batch, sent, next - sent);
                sent = next;
                if (control) Ack(pipe);
            }
        }
    }

    static void Read() {
        try {
            var input = Console.OpenStandardInput();
            byte[] text = new byte[4096], record = new byte[7];
            int digits = 0;
            for (;;) {
                int length = input.Read(text, 0, text.Length);
                if (length == 0) throw new EndOfStreamException();
                lock (gate) {
                    for (int i = 0; i < length; ++i) {
                        if (text[i] == '\r' && digits == 0) continue;
                        record[digits / 2] = (byte)(record[digits / 2] << 4 | Uri.FromHex((char)text[i]));
                        digits = (digits + 1) % 14;
                        if (digits > 0) continue;
                        if (record[0] == 0 && queued > 0 && queue[queued - 7] == 0) queued -= 7;
                        while (queued + 7 > queue.Length) Monitor.Wait(gate);
                        Buffer.BlockCopy(record, 0, queue, queued, 7);
                        queued += 7;
                    }
                    Monitor.Pulse(gate);
                }
            }
        }
        catch (Exception ex) {
            ended = ex;
            lock (gate) Monitor.Pulse(gate);
        }
    }
}
'@
[Relay]::Mode(3)
[Console]::WriteLine('SFVDP1_SELECTOR')
$pipeId = [Console]::ReadLine()
if ($pipeId -cnotmatch '^[a-f0-9]{32}$') { throw 'Invalid pipe ID' }
$user = [Security.Principal.WindowsIdentity]::GetCurrent().User
$pipe = [IO.Pipes.NamedPipeClientStream]::new('.', 'Screenferry.VmPointer.' + $pipeId,
    [IO.Pipes.PipeDirection]::InOut, 'Asynchronous', 'Identification')
try {
    $pipe.Connect(3000)
    if (!$user.Equals($pipe.GetAccessControl().GetOwner([Security.Principal.SecurityIdentifier]))) {
        throw 'Pipe belongs to a different user'
    }
    [Relay]::Ack($pipe)
    [Relay]::Run($pipe)
} finally {
    $pipe.Dispose()
}

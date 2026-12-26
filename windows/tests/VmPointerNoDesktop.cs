using System;
using System.IO;
using System.IO.Pipes;
using System.Linq;
using System.Threading.Tasks;

// This fixture never opens a window, discovers a monitor or sends input.
internal static class VmPointerNoDesktop
{
    private static readonly byte[] Ready = { 86, 68, 80, 49, 10 }; // VDP1\n

    public static int Main()
    {
        VmPointer.TestDesktopAvailable = false;
        string name = "Screenferry.VmPointer.Withheld." + Guid.NewGuid().ToString("N");
        using (var server = new NamedPipeServerStream(name, PipeDirection.InOut, 1,
                   PipeTransmissionMode.Byte, PipeOptions.Asynchronous))
        using (var client = new NamedPipeClientStream(".", name, PipeDirection.InOut, PipeOptions.Asynchronous))
        {
            var work = Task.Run(() => { server.WaitForConnection(); VmPointer.TestInput(server, "unavailable-aux"); });
            client.Connect(1000);
            Expect(client);
            Control(client, 30); // BEGIN needs no desktop.
            Expect(client);
            Control(client, 32); // PULSE keeps the transport alive.
            Control(client, 31); // END does not require input permission.
            Expect(client);
            Control(client, 30); // A fresh attachment also works on the same relay.
            Expect(client);
            Control(client, 31);
            Expect(client);
            client.Close();
            if (!work.Wait(2000)) throw new TimeoutException("Guest did not retire the relay");
        }
        Console.WriteLine("PASS: two transport attachments acknowledged with the desktop withheld; no input sent");
        return 0;
    }

    private static void Control(Stream stream, byte action)
    {
        var record = new byte[] { action, 0, 0, 0, 0, 0, 0 };
        stream.Write(record, 0, record.Length);
        stream.Flush();
    }

    private static void Expect(Stream stream)
    {
        var reply = new byte[Ready.Length];
        int offset = 0;
        while (offset < reply.Length)
        {
            var read = stream.ReadAsync(reply, offset, reply.Length - offset);
            if (!read.Wait(2000) || read.Result == 0) throw new IOException("Missing guest acknowledgement");
            offset += read.Result;
        }
        if (!reply.SequenceEqual(Ready)) throw new IOException("Invalid guest acknowledgement");
    }
}

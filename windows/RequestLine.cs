using System.IO;
using System.Text;

namespace Screenferry;

internal static class RequestLine
{
    private const int Limit = 65536;

    // Only a newline completes a request. At EOF a partial one means the peer died
    // mid-send (revocation, lost SSH), so it is dropped rather than dispatched.
    public static string? Read(TextReader input)
    {
        var line = new StringBuilder();
        int c;
        while ((c = input.Read()) != -1)
        {
            if (c == '\n')
                return line.ToString();
            if (line.Length == Limit)
                throw new IOException("Oversized request");
            line.Append((char)c);
        }
        return null;
    }
}

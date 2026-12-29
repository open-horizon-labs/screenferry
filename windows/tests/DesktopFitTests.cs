using System;
using System.Linq;
using Size = Screenferry.DesktopFit.Size;

namespace Screenferry;

internal static class DesktopFitTests
{
    internal static void Run()
    {
        Size current = new(2560, 1080);
        Size[] modes = [current, new(3840, 2160), new(4096, 2160), new(5120, 2160)];
        Check(DesktopFit.Candidates(new(3840, 3840), current, modes, maximize: true)[0] == new Size(3840, 2160),
            "Workspace maximize must prefer the least excess area when no mode covers both axes.");
        Check(DesktopFit.Candidates(new(3200, 1440), new(4096, 1080), modes, maximize: true)
                .SequenceEqual(new Size[] { new(4096, 2160), new(4096, 1080) }),
            "Workspace maximize must not trade a narrower width for height or admit an oversized mode.");
        Check(DesktopFit.Candidates(new(1920, 1080), current, [new(1920, 1080)], maximize: true)[0] == current,
            "Workspace maximize must keep the current mode when it already covers the target.");
        Check(DesktopFit.Candidates(new(1920, 1080), current, [new(3840, 2160), new(1920, 1080)], maximize: false)[0]
                == new Size(1920, 1080),
            "Fit Desktop must allow shrinking and prefer an exact mode over an oversized mode of the same aspect.");
        Check(DesktopFit.Candidates(new(3816, 2148), current, [new(2560, 1440), new(3840, 2160)], maximize: false)[0]
                == new Size(3840, 2160),
            "An equally well fitting preset must not discard useful resolution.");
        Check(DesktopFit.Candidates(new(1900, 1068), new(640, 360), [new(1920, 1080), new(2560, 1080)], maximize: false)[0]
                == new Size(1920, 1080),
            "Fit Desktop must prefer usable pixels and aspect together, not a tiny close-aspect mode or a wider mode.");
        Check(DesktopFit.Candidates(new(5120, 1844), current, [new(5120, 1844), new(5118, 1840), new(5119, 1840)],
                maximize: false).SequenceEqual(new Size[] { new(5118, 1840), current }),
            "Fit Desktop must exclude odd sizes and sizes that exceed the budget after macroblock padding.");
        const string virtio = @"PCI\VEN_1AF4&DEV_1050&SUBSYS_11001AF4&REV_01";
        foreach (var tile in new Size[] { new(3816, 1510), new(3816, 1554), new(3840, 1600) })
        {
            Check(DesktopFit.CanHint(virtio, tile) && !DesktopFit.CanHint(@"PCI\VEN_1234&DEV_1050&", tile),
                "Only the selected VirtIO display can supply custom resolutions.");
            Check(DesktopFit.Candidates(tile, new(4096, 2160), modes, false)[0] == new Size(2560, 1080),
                "Preset-only Fit should not leave a wide viewer at the existing cinema 4K mode.");
        }
        Check(!DesktopFit.CanHint(virtio, new(3815, 1510)) && !DesktopFit.CanHint(virtio, new(5120, 1844))
            && !DesktopFit.CanHint(virtio, new(320, 240)), "Invalid custom mode accepted.");
        Check(DesktopFit.TryCommand(["--fit-desktop", "65535", "65535"], out _, out var target) &&
                target == new Size(65535, 65535) &&
                !DesktopFit.TryCommand(["--maximize-workspace", "65536", "2160"], out _, out _) &&
                !DesktopFit.TryCommand(["--fit-desktop", "0", "2160"], out _, out _),
            "The command must accept full unsigned 16-bit target dimensions without allowing wraparound or zero.");
    }

    private static void Check(bool condition, string scenario)
    {
        if (!condition) throw new InvalidOperationException(scenario);
    }
}

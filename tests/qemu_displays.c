// A disposable UEFI application, not a guest disk. Paint the two VirtIO GOPs
// directly (not EDK2's virtual console splitter, which would mirror them).
#include <efi.h>

EFI_STATUS EFIAPI efi_main(EFI_HANDLE image, EFI_SYSTEM_TABLE *st) {
    EFI_GUID gop = EFI_GRAPHICS_OUTPUT_PROTOCOL_GUID;
    EFI_BOOT_SERVICES *bs = st->BootServices;
    UINTN count;
    EFI_HANDLE *handles;
    if (bs->LocateHandleBuffer(ByProtocol, &gop, NULL, &count, &handles) || count < 2)
        return EFI_NOT_FOUND;
    for (UINTN i = 0; i < 2; ++i) {
        EFI_GRAPHICS_OUTPUT_PROTOCOL *dev;
        if (bs->HandleProtocol(handles[i], &gop, (void **)&dev)) return EFI_NOT_FOUND;
        UINTN width = i ? 800 : 1024;
        for (UINTN mode = 0; mode < dev->Mode->MaxMode; ++mode) {
            EFI_GRAPHICS_OUTPUT_MODE_INFORMATION *geometry;
            UINTN size;
            if (dev->QueryMode(dev, mode, &size, &geometry)) continue;
            if (geometry->HorizontalResolution == width) {
                dev->SetMode(dev, mode);
                break;
            }
        }
        EFI_GRAPHICS_OUTPUT_BLT_PIXEL color = {0, i ? 255 : 0, i ? 0 : 255, 0};
        dev->Blt(dev, &color, EfiBltVideoFill, 0, 0, 0, 0,
                 dev->Mode->Info->HorizontalResolution, dev->Mode->Info->VerticalResolution, 0);
    }
    for (;;) bs->Stall(1000000);
}

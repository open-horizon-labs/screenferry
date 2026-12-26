#pragma once
#include "Tailnet.h"

// Never negotiate an ordinary tablet extension for a spatial request. DATA
// uses the same one-time challenge bound to this Linux CONTROL by the host.
static inline size_t SFSpatialDisplay(char *out, size_t cap, const char *workspace,
                                      unsigned input, const char *ticket) {
    if (!SFTailnetWorkspace(workspace) || (input && input!=SFTrackpad)) return 0;
    if (ticket) return SFTailnetDisplay(out,cap,workspace,"linux",input,ticket);
    int n=snprintf(out,cap,"TAILNET CONTROL %s linux display,spatial%s\n",workspace,
                   input ? ",trackpad" : "");
    return n>0 && (size_t)n<cap ? (size_t)n : 0;
}

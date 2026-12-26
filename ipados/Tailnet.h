#pragma once
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>

enum { SFKeyboard=1, SFMouse=2, SFTrackpad=4 };

// Exactly machine.tailnet.ts.net. Never interpret an address, URL, short
// search-domain name, wildcard or user-supplied port as a fleet destination.
static inline bool SFTailnetHost(const char *name) {
    if (!name) return false;
    for (int label=0; label<2; ++label) {
        size_t n=strspn(name,"abcdefghijklmnopqrstuvwxyz0123456789-");
        if (!n || n>63 || name[0]=='-' || name[n-1]=='-' || name[n]!='.') return false;
        name+=n+1;
    }
    return !strcmp(name,"ts.net");
}

static inline bool SFTailnetWorkspace(const char *name) {
    const char *alnum="ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789";
    if (!name || !*name || !strchr(alnum,*name)) return false;
    size_t n=strspn(name,"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_.:-");
    return n<=128 && !name[n];
}

static inline size_t SFTailnetDisplay(char *out, size_t cap, const char *workspace, const char *target,
                                      unsigned input, const char *ticket) {
    if (!SFTailnetWorkspace(workspace) || !target ||
        (strcmp(target,"linux") && strcmp(target,"windows") && strcmp(target,"macos")) ||
        (input & ~(SFKeyboard|SFMouse|SFTrackpad)) || ((input & SFMouse) && (input & SFTrackpad))) return 0;
    int n;
    if (ticket) {
        if (strlen(ticket)!=32 || strspn(ticket,"0123456789abcdef")!=32) return 0;
        n=snprintf(out,cap,"TAILNET DATA %s %s %s\n",workspace,target,ticket);
    } else {
        n=snprintf(out,cap,"TAILNET CONTROL %s %s display%s%s\n",workspace,target,
                   input & SFKeyboard ? ",keyboard" : "",
                   input & SFTrackpad ? ",trackpad" : input & SFMouse ? ",mouse" : "");
    }
    return n>0 && (size_t)n<cap ? (size_t)n : 0;
}

enum { SFTailnetIDBytes=20 };
static inline bool SFTailnetIdentity(const uint8_t *reply, size_t count) {
    if (!reply || count!=SFTailnetIDBytes || memcmp(reply,"ID ",3) || reply[19]!='\n') return false;
    for (int i=3;i<19;i++) {
        unsigned c=reply[i];
        if (!(c>='0' && c<='9') && !(c>='a' && c<='f')) return false;
    }
    return true;
}

#pragma once
#include <stdbool.h>
#include <stdint.h>
#include <string.h>

// Fixed offsets in SCREEN <device> <attachment> <head>\n. No C strings on the wire.
enum { SFPhoneInputDevice = 7, SFPhoneInputAttachment = 24, SFPhoneInputRowBytes = 59,
       SFPhoneInputMaxScreens = 1024, SFPhoneInputRecordBytes = 7, SFPhoneInputBacklog = 32 };

static inline bool SFPhoneInputRow(const uint8_t *p, size_t n, bool windows) {
    if (n!=SFPhoneInputRowBytes || memcmp(p,"SCREEN ",7) || p[23]!=' ' || p[56]!=' ' || p[58]!='\n')
        return false;
    for (size_t i=SFPhoneInputDevice;i<56;i++) {
        if (i==23) continue;
        if (!(p[i]>='0' && p[i]<='9') && !(p[i]>='a' && p[i]<='f')) return false;
    }
    return windows ? p[57]=='0' || p[57]=='1' : p[57]=='-';
}

static inline bool SFPhoneInputGrant(const uint8_t *p, size_t n, bool windows) {
    return windows ? n==11 && !memcmp(p,"OK windows\n",11) : n==9 && !memcmp(p,"OK linux\n",9);
}

// Only the host can arm/disarm a source. Heartbeats never come from the pad.
static inline bool SFPhoneInputAccepts(const uint8_t *p, size_t n, bool keyboard) {
    if (n!=SFPhoneInputRecordBytes) return false;
    unsigned action=p[0];
    int value=(int16_t)((p[5]<<8)|p[6]);
    bool origin=!(p[1]|p[2]|p[3]|p[4]);
    if (keyboard) return (action==17 || action==18) && origin &&
        ((value>=4 && value<=101) || value==103 || (value>=224 && value<=231));
    if (action==4) return origin && value==0;
    if (action==3 || action==10) return value!=0 && value>=-16 && value<=16;
    return (action<=2 || action==8 || action==9) && value==0;
}

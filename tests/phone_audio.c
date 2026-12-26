#include <assert.h>
#include "../ipados/PhoneAudioState.h"
#include "../ipados/AuxChannels.h"

static void negotiation(void) {
    const char *key="0123456789abcdef";
    const char *token="0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef";
    const char *sets[]={NULL,"mic","speaker","mic,speaker","camera","mic,camera",
                        "speaker,camera","mic,speaker,camera"};
    char expected[256], line[256];
    for (unsigned i=1;i<=SFPhoneRoles;++i) {
        int n=snprintf(expected,sizeof expected,"MEDIA1 %s %s desk %s\n",key,token,sets[i]);
        assert(SFMediaRequest(line,sizeof line,key,token,"desk",i)==(size_t)n && !strcmp(line,expected));
        assert(!SFMediaRequest(line,n,key,token,"desk",i));
    }
    assert(!SFMediaRequest(line,sizeof line,key,token,"desk",0));
    assert(!SFMediaRequest(line,sizeof line,key,token,"desk",8));
    assert(!SFMediaRequest(line,sizeof line,key,token,"desk\nmic",1));
    assert(!SFMediaRequest(line,sizeof line,key,key,"desk",1));
    assert(!SFMediaRequest(line,sizeof line,token,token,"desk",1));
    const uint8_t max[]="GRANTED 18446744073709551615\n";
    for (size_t n=0;n<sizeof max-1;++n) assert(!SFMediaGrant(max,n));
    assert(SFMediaGrant(max,sizeof max-1)==UINT64_MAX);
    const char *bad[]={"DENIED\n","GRANTED 0\n","GRANTED 01\n","GRANTED -1\n",
        "GRANTED 18446744073709551616\n","GRANTED 12\nx","GRANTED 1\nGRANTED 2\n","GRANTED 1\r\n"};
    for (size_t i=0;i<sizeof bad/sizeof *bad;++i)
        assert(!SFMediaGrant((const uint8_t *)bad[i],strlen(bad[i])));
    uint64_t generation=SFMediaGrant((const uint8_t *)"GRANTED 17\n",11);
    assert(generation==17);
    assert(SFAuxRequest(line,sizeof line,key,token,"desk",key,generation,SFAuxSpeaker));
    snprintf(expected,sizeof expected,"AUX1 %s %s desk %s 17 speaker\n",key,token,key);
    assert(!strcmp(line,expected));
}

static void silent(const SFPhoneState *s, uint64_t attempt) {
    assert(!SFPhoneAllows(s,attempt,SFPhoneMic,1920));
    assert(!SFPhoneAllows(s,attempt,SFPhoneSpeaker,1920));
}

static void lossAt(SFPhonePhase phase) {
    SFPhoneState s={0};
    uint64_t old=SFPhoneJoin(&s,SFPhoneDuplex);
    assert(old);
    if (phase>=SFPhoneStarting) assert(SFPhoneGrant(&s,old,SFPhoneDuplex));
    if (phase==SFPhoneLive) assert(SFPhoneReady(&s,old));
    // Cancel, background, permission loss, revoke and disconnect all use this fence.
    assert(SFPhoneEnd(&s,old));
    assert(s.micMuted && !s.roles && !SFPhoneEnd(&s,old));
    assert(!SFPhoneGrant(&s,old,SFPhoneDuplex) && !SFPhoneReady(&s,old));
    assert(!SFPhoneMute(&s,false));
    silent(&s,old);
    uint64_t next=SFPhoneJoin(&s,SFPhoneDuplex);
    assert(next && next!=old);
    assert(!SFPhoneGrant(&s,old,SFPhoneDuplex));
    assert(SFPhoneGrant(&s,next,SFPhoneDuplex));
    assert(!SFPhoneReady(&s,old));
    assert(SFPhoneReady(&s,next));
    assert(!SFPhoneEnd(&s,old));
    silent(&s,old);
    assert(SFPhoneAllows(&s,next,SFPhoneMic,1920));
    assert(SFPhoneAllows(&s,next,SFPhoneSpeaker,1920));
}

int main(void) {
    SFPhoneState s={0};
    silent(&s,0);
    negotiation();
    assert(!SFPhoneJoin(&s,0) && !SFPhoneJoin(&s,8) && !SFPhoneJoin(&s,15));
    for (unsigned roles=1; roles<=SFPhoneRoles; ++roles) {
        for (unsigned grant=0; grant<=8; ++grant) {
            uint64_t attempt=SFPhoneJoin(&s,roles);
            assert(attempt && !SFPhoneJoin(&s,roles));
            assert(!SFPhoneReady(&s,attempt));
            silent(&s,attempt);
            assert(SFPhoneGrant(&s,attempt,grant)==(roles==grant));
            silent(&s,attempt);
            if (roles!=grant) {
                assert(!SFPhoneReady(&s,attempt));
                assert(SFPhoneEnd(&s,attempt));
                continue;
            }
            assert(SFPhoneReady(&s,attempt));
            bool mic=roles & SFPhoneMic, speaker=roles & SFPhoneSpeaker;
            assert(SFPhoneAllows(&s,attempt,SFPhoneMic,1920)==mic);
            assert(SFPhoneAllows(&s,attempt,SFPhoneSpeaker,1920)==speaker);
            assert(!SFPhoneAllows(&s,attempt,SFPhoneDuplex,1920));
            assert(!SFPhoneAllows(&s,attempt,SFPhoneCamera,1920));
            assert(!SFPhoneAllows(&s,attempt,SFPhoneMic,1919));
            assert(!SFPhoneAllows(&s,attempt,SFPhoneSpeaker,1921));
            assert(SFPhoneMute(&s,true)==mic);
            assert(!SFPhoneReady(&s,attempt));
            assert(!SFPhoneAllows(&s,attempt,SFPhoneMic,1920));
            assert(SFPhoneAllows(&s,attempt,SFPhoneSpeaker,1920)==speaker);
            assert(SFPhoneMute(&s,false)==mic);
            assert(SFPhoneAllows(&s,attempt,SFPhoneMic,1920)==mic);
            assert(SFPhoneEnd(&s,attempt));
            silent(&s,attempt);
        }
    }
    lossAt(SFPhoneJoining);
    lossAt(SFPhoneStarting);
    lossAt(SFPhoneLive);
}

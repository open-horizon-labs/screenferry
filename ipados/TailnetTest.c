// cc -std=c11 -Wall -Wextra -Werror TailnetTest.c -o /tmp/sf-tailnet-test
#include "AuxChannels.h"
#include <assert.h>

static void negotiation(void) {
    SFAuxFormat fmt;
    const uint8_t hevc[]="AUX1 OK hevc cam=1280x720@15\n";
    for (size_t n=0;n<sizeof hevc-1;++n)
        assert(!SFAuxReply(SFAuxCamera,false,hevc,n,&fmt));
    assert(SFAuxReply(SFAuxCamera,false,hevc,sizeof hevc-1,&fmt));
    assert(fmt.negotiated && fmt.camera.hevc && !fmt.opus && fmt.camera.width==1280 &&
           fmt.camera.height==720 && fmt.camera.fps==15);
    const char *valid[]={"AUX1 OK cam=640x480@30\n","AUX1 OK cam=640x480@30 codec=h264\n",
                         "AUX1 OK cam=640x480@30 codec=hevc\n"};
    for (size_t i=0;i<sizeof valid/sizeof *valid;++i) {
        assert(SFAuxReply(SFAuxCamera,false,(const uint8_t *)valid[i],strlen(valid[i]),&fmt));
        assert(fmt.negotiated && fmt.camera.width==640 && fmt.camera.height==480 &&
               fmt.camera.fps==30 && fmt.camera.hevc==(i==2));
    }
    const char *bad[]={"AUX1 OK hevc\n","AUX1 OK opus\n","AUX1 OK blurred cam=640x480@30\n",
        "AUX1 OK cam=640x480@30 codec=h265\n","AUX1 OK hevc cam=640x480@30 codec=h264\n",
        "AUX1 OK cam=640x480@60 \n","AUX1 OK cam=640x480@061\n","AUX1 OK cam=640x480@61\n",
        "AUX1 OK cam=640x480@0\n","AUX1 OK cam=640x481@30\n","AUX1 OK cam=640x480@15\nx\n",
        "AUX1 OK cam=1920x1920@30\n","AUX1 OK cam=999999999999x720@15\n","AUX1 OK\r\n"};
    for (size_t i=0;i<sizeof bad/sizeof *bad;++i)
        assert(!SFAuxReply(SFAuxCamera,false,(const uint8_t *)bad[i],strlen(bad[i]),&fmt));
    const uint8_t plain[]="AUX1 OK\n", opus[]="AUX1 OK opus\n";
    assert(SFAuxReply(SFAuxCamera,false,plain,sizeof plain-1,&fmt));
    assert(!fmt.negotiated && !fmt.camera.hevc && fmt.camera.width==1280 &&
           fmt.camera.height==720 && fmt.camera.fps==15);
    assert(SFAuxReply(SFAuxMic,true,plain,sizeof plain-1,&fmt) && !fmt.opus);
    assert(SFAuxReply(SFAuxSpeaker,true,opus,sizeof opus-1,&fmt) && fmt.opus);
    assert(!SFAuxReply(SFAuxMic,false,opus,sizeof opus-1,&fmt));
    assert(!SFAuxReply(SFAuxSpeaker,true,hevc,sizeof hevc-1,&fmt));
    const uint8_t off[]="DEMAND 0\n", on[]="DEMAND 1\n";
    assert(SFAuxDemand(off,sizeof off-1)==0 && SFAuxDemand(on,sizeof on-1)==1);
    for (size_t n=0;n<sizeof on-1;++n) assert(SFAuxDemand(on,n)==-1);
    assert(SFAuxDemand(on,sizeof on)==-1);
    assert(SFAuxDemand((const uint8_t *)"DEMAND 2\n",9)==-1);
    assert(SFAuxDemand((const uint8_t *)"demand 1\n",9)==-1);

    uint8_t header[SFAuxHeaderBytes], packet[SFMaxOpus]={0};
    uint64_t us;
    unsigned sizes[]={0,1,1920,4000,4001,UINT32_MAX};
    for (size_t i=0;i<sizeof sizes/sizeof *sizes;i++) {
        unsigned size=sizes[i];
        bool validSize=size && size<=SFMaxOpus;
        SFAuxHeader(header,123,size);
        assert(SFAuxSpeakerHeader(header,sizeof header,&us,true)==(validSize ? size : 0));
        assert(SFAuxSpeakerHeader(header,sizeof header,&us,false)==(size==1920 ? size : 0));
        assert(SFAuxPayload(SFAuxMic,packet,size,true)==validSize);
        assert(SFAuxPayload(SFAuxSpeaker,packet,size,false)==(size==1920));
    }
    const uint8_t nal[]={0,0,1,0x26,1,0x80};
    assert(SFAuxPayload(SFAuxCamera,nal,sizeof nal,false));
    assert(!SFAuxPayload(SFAuxCamera,nal,sizeof nal,true));
}

int main(void) {
    negotiation();
    assert(SFTailnetHost("desk-1.tail0001.ts.net"));
    const char *bad[]={"desk", "100.64.1.1", "https://desk.a.ts.net", "desk.a.ts.net:47834",
        "desk.ts.net", "desk.a.ts.net.evil", "desk.a.ts.net.", "*.a.ts.net", "desk..ts.net",
        "desk.-a.ts.net", "desk-.a.ts.net", "desk.a.ts.net\n", "x.y.z.ts.net",
        "1234567890123456789012345678901234567890123456789012345678901234.a.ts.net"};
    for (size_t i=0;i<sizeof bad/sizeof *bad;i++) assert(!SFTailnetHost(bad[i]));
    assert(SFTailnetWorkspace("Workspace:1-v2.3_4"));
    assert(!SFTailnetWorkspace(".desk"));
    char buf[256], expected[256];
    assert(SFTailnetDisplay(buf,sizeof buf,"desk","linux",0,NULL));
    assert(!strcmp(buf,"TAILNET CONTROL desk linux display\n"));
    assert(SFTailnetDisplay(buf,sizeof buf,"desk","linux",SFKeyboard|SFTrackpad,NULL));
    assert(!strcmp(buf,"TAILNET CONTROL desk linux display,keyboard,trackpad\n"));
    assert(SFTailnetDisplay(buf,sizeof buf,"desk","windows",SFMouse,NULL));
    assert(!strcmp(buf,"TAILNET CONTROL desk windows display,mouse\n"));
    const char *ticket="0123456789abcdef0123456789abcdef";
    assert(SFTailnetDisplay(buf,sizeof buf,"desk","windows",SFKeyboard,ticket));
    assert(!strcmp(buf,"TAILNET DATA desk windows 0123456789abcdef0123456789abcdef\n"));
    assert(!SFTailnetDisplay(buf,sizeof buf,"desk","linux",0,ticket+1));
    assert(!SFTailnetDisplay(buf,sizeof buf,"desk","linux",SFMouse|SFTrackpad,NULL));
    assert(!SFTailnetDisplay(buf,sizeof buf,"desk","linux",8,NULL));
    assert(!SFTailnetDisplay(buf,sizeof buf,"desk","linux\n",0,NULL));
    assert(!SFTailnetDisplay(buf,sizeof buf,"desk\n","linux",0,NULL));
    assert(!SFTailnetDisplay(buf,16,"desk","linux",0,NULL));
    const uint8_t id[]="ID 0123456789abcdef\n";
    assert(SFTailnetIdentity(id,sizeof id-1));
    for (size_t n=0;n<sizeof id-1;n++) assert(!SFTailnetIdentity(id,n));
    assert(!SFTailnetIdentity(id,sizeof id));
    assert(!SFTailnetIdentity((const uint8_t *)"ID 0123456789abcdeG\n",20));
    assert(!SFTailnetIdentity((const uint8_t *)"ID 0123456789abcde\0\n",20));
    const char *sets[]={NULL,"mic","speaker","mic,speaker","camera","mic,camera",
                        "speaker,camera","mic,speaker,camera"};
    assert(SFMediaTargetRoles("linux",false)==7);
    assert(!SFMediaTargetRoles("windows",false));
    const char *targets[]={"linux","windows"};
    for (int windows=0;windows<=1;windows++) {
        const char *target=targets[windows];
        assert(SFMediaTargetRoles(target,true)==7u);
        int n=snprintf(expected,sizeof expected,"TAILNET ID desk %s\n",target);
        assert(SFTailnetMediaID(buf,sizeof buf,"desk",target)==(size_t)n && !strcmp(buf,expected));
        assert(!SFTailnetMediaID(buf,n,"desk",target));
        assert(!SFTailnetMediaID(buf,sizeof buf,"desk\n",target));
        n=snprintf(expected,sizeof expected,"TAILNET MEDIA1 desk %s\n",target);
        assert(SFTailnetMediaQuery(buf,sizeof buf,"desk",target)==(size_t)n && !strcmp(buf,expected));
        assert(!SFTailnetMediaQuery(buf,n,"desk",target));
        assert(!SFTailnetMediaQuery(buf,sizeof buf,"desk\n",target));
        for (int i=0;i<=7;i++) {
            n=snprintf(buf,sizeof buf,"ROLES %s\n",i ? sets[i] : "-");
            const uint8_t *p=(const uint8_t *)buf;
            assert(SFTailnetMediaRoles(p,n,target)==i);
            for (int len=0;len<n;len++) assert(SFTailnetMediaRoles(p,len,target)==-1);
            assert(SFTailnetMediaRoles(p,n+1,target)==-1);
        }
        for (unsigned i=1;i<=7;i++) {
            n=snprintf(expected,sizeof expected,"TAILNET MEDIA1 desk %s %s\n",target,sets[i]);
            assert(SFTailnetMedia(buf,sizeof buf,"desk",target,i)==(size_t)n && !strcmp(buf,expected));
            assert(!SFTailnetMedia(buf,n,"desk",target,i));
        }
        assert(!SFTailnetMedia(buf,sizeof buf,"desk",target,0));
        assert(!SFTailnetMedia(buf,sizeof buf,"desk",target,8));
        assert(!SFTailnetMedia(buf,sizeof buf,"desk linux mic",target,1));
        for (int role=1;role<=3;role++) {
            n=snprintf(expected,sizeof expected,"TAILNET AUX1 desk %s 18446744073709551615 %s\n",
                       target,role==SFAuxCamera ? "camera cam hevc" : sets[1<<(role-1)]);
            assert(SFTailnetAux(buf,sizeof buf,"desk",target,UINT64_MAX,role)==(size_t)n && !strcmp(buf,expected));
            if (role!=SFAuxCamera) {
                assert(!SFAuxOfferOpus(buf,n+5,n));
                assert(SFAuxOfferOpus(buf,sizeof buf,n)==(size_t)n+5);
                strcpy(expected+n-1," opus\n");
                assert(!strcmp(buf,expected));
            }
            assert(!SFTailnetAux(buf,n,"desk",target,UINT64_MAX,role));
        }
        assert(!SFTailnetAux(buf,sizeof buf,"desk",target,0,SFAuxMic));
        assert(!SFTailnetAux(buf,sizeof buf,"desk",target,1,0));
        assert(!SFTailnetAux(buf,sizeof buf,"desk",target,1,4));
        assert(!SFTailnetAux(buf,sizeof buf,"desk\n",target,1,SFAuxMic));
    }
    const char *invalid[]={NULL,"","macos","Windows","windows\n","windows mic","linux "};
    for (size_t i=0;i<sizeof invalid/sizeof *invalid;i++) {
        assert(!SFMediaTargetRoles(invalid[i],false));
        assert(!SFTailnetMediaID(buf,sizeof buf,"desk",invalid[i]));
        assert(!SFTailnetMedia(buf,sizeof buf,"desk",invalid[i],1));
        assert(!SFTailnetAux(buf,sizeof buf,"desk",invalid[i],1,SFAuxMic));
        assert(!SFTailnetMediaQuery(buf,sizeof buf,"desk",invalid[i]));
        assert(SFTailnetMediaRoles((const uint8_t *)"ROLES -\n",8,invalid[i])==-1);
        assert(SFTailnetMediaRoles((const uint8_t *)"ROLES mic\n",10,invalid[i])==-1);
    }
    const char *malformed[]={"DENIED\n","GRANTED 1\n","ROLES \n","ROLES camera,mic\n","ROLES mic,camera,speaker\n",
        "ROLES camera,camera\n","ROLES mic,,camera\n","ROLES mic,speaker,camera\nx",
        "ROLES mic,mic\n","ROLES speaker,mic\n","ROLES mic,\n","ROLES  mic\n","ROLES MIC\n",
        "ROLES mic\r\n","ROLES mic \n","roles mic\n","ROLES -\nx","ROLES -\nROLES -\n"};
    for (int windows=0;windows<=1;windows++) {
        const char *target=targets[windows];
        for (size_t i=0;i<sizeof malformed/sizeof *malformed;i++)
            assert(SFTailnetMediaRoles((const uint8_t *)malformed[i],strlen(malformed[i]),target)==-1);
        assert(SFTailnetMediaRoles(NULL,8,target)==-1);
        assert(SFTailnetMediaRoles((const uint8_t *)"ROLES m\0c\n",10,target)==-1);
    }
    puts("Tailnet: display, input, identity, Linux media and Windows audio discovery, grants and AUX roles passed");
}

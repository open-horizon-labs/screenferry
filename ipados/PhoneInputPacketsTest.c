#include "PhoneInputPackets.h"
#include <assert.h>

int main(void) {
    uint8_t row[]="SCREEN 0123456789abcdef fedcba98765432100123456789abcdef -\n";
    const size_t n=sizeof row-1;
    assert(SFPhoneInputRow(row,n,false) && !SFPhoneInputRow(row,n,true));
    for (size_t i=0;i<n;i++) {
        assert(!SFPhoneInputRow(row,i,false));
        uint8_t saved=row[i];
        row[i]=0;
        assert(!SFPhoneInputRow(row,n,false));
        row[i]=saved;
    }
    assert(!SFPhoneInputRow(row,n+1,false));
    row[57]='1';
    assert(!SFPhoneInputRow(row,n,false) && SFPhoneInputRow(row,n,true));
    row[57]='0';
    assert(SFPhoneInputRow(row,n,true));
    row[57]='2';
    assert(!SFPhoneInputRow(row,n,true));
    row[57]='-';
    row[24]='A';
    assert(!SFPhoneInputRow(row,n,false));

    const uint8_t grant[]="OK windows\n", linuxGrant[]="OK linux\n";
    assert(SFPhoneInputGrant(grant,sizeof grant-1,true));
    assert(SFPhoneInputGrant(linuxGrant,sizeof linuxGrant-1,false));
    assert(!SFPhoneInputGrant(grant,sizeof grant-1,false));
    assert(!SFPhoneInputGrant(linuxGrant,sizeof linuxGrant-1,true));
    assert(!SFPhoneInputGrant(grant,sizeof grant-2,true));
    assert(!SFPhoneInputGrant(grant,sizeof grant,true));
    assert(!SFPhoneInputGrant((const uint8_t *)"OK windows mouse\n",17,true));

    uint8_t key[]={17,0,0,0,0,0,224}, button[]={1,0,42,0,7,0,0}, scroll[]={10,0,32,0,26,255,240};
    assert(SFPhoneInputAccepts(key,7,true) && !SFPhoneInputAccepts(key,7,false));
    assert(!SFPhoneInputAccepts(button,7,true) && SFPhoneInputAccepts(button,7,false));
    assert(!SFPhoneInputAccepts(key,6,true) && !SFPhoneInputAccepts(button,8,false));
    assert(SFPhoneInputAccepts(scroll,7,false));
    scroll[6]=239;
    assert(!SFPhoneInputAccepts(scroll,7,false));
    scroll[5]=0;
    scroll[6]=0;
    assert(!SFPhoneInputAccepts(scroll,7,false));
    scroll[0]=3;
    scroll[6]=16;
    assert(SFPhoneInputAccepts(scroll,7,false));
    scroll[6]=17;
    assert(!SFPhoneInputAccepts(scroll,7,false));
    button[0]=4;
    assert(!SFPhoneInputAccepts(button,7,false));
    key[0]=18;
    key[6]=103;
    assert(SFPhoneInputAccepts(key,7,true));
    key[6]=102;
    assert(!SFPhoneInputAccepts(key,7,true));
    key[6]=4;
    key[1]=1;
    assert(!SFPhoneInputAccepts(key,7,true));
    const uint8_t arm[]={19,0,0,0,0,0,1}, beat[]={255,0,0,0,0,0,0};
    for (int keyboard=0;keyboard<=1;keyboard++) {
        assert(!SFPhoneInputAccepts(arm,7,keyboard));
        assert(!SFPhoneInputAccepts(beat,7,keyboard));
    }
}

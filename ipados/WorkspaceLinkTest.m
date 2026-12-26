// On macOS: xcrun clang -fobjc-arc -framework Foundation WorkspaceLinkTest.m -o /tmp/sf-workspace-link-test
#import "FleetConnection.h"
#include <assert.h>

int main(void) { @autoreleasepool {
    NSString *link=@"screenferry://workspace?host=desk-1.tail.ts.net&workspace=A:1_v.2-x&target=linux";
    NSDictionary *expected=@{@"host":@"desk-1.tail.ts.net",@"workspace":@"A:1_v.2-x",@"target":@"linux"};
    assert([SFWorkspaceLink([NSURL URLWithString:link]) isEqual:expected]);
    NSString *windows=@"screenferry://workspace?host=b.c.ts.net&workspace=d%3Ax&target=windows";
    NSDictionary *destination=SFWorkspaceLink([NSURL URLWithString:windows]);
    assert([destination[@"workspace"] isEqual:@"d:x"] && [destination[@"target"] isEqual:@"windows"]);
    NSDictionary *invalid=@{
        @"screenferry://workspace?":@[@"https://workspace?",@"screenferry://user@workspace?",
            @"screenferry://workspace:47834?",@"screenferry://workspace/?",@"screenferry://workspace/path?"],
        @"desk-1.tail.ts.net":@[@"",@"DESK.tail.ts.net",@"desk.ts.net",@"desk.tail.ts.net.",
            @"desk.tail.ts.net:47834",@"100.64.0.1",@"desk.tail.ts.net%00",@"a.-b.ts.net"],
        @"A:1_v.2-x":@[@"",@".a",@"a%00",@"a%253Ab",@"a%26target%3Dlinux",@"a+b",
            [@"" stringByPaddingToLength:129 withString:@"a" startingAtIndex:0]],
        @"&target=linux":@[@"",@"&target=",@"&target=macos",@"&target=linux#",@"&target=linux#x",
            @"&target=linux&",@"&target=linux&roles=keyboard",@"&target=linux&target=windows",
            @"&host=b.c.ts.net",@"&workspace=other",@"&target=linux&token=x"]
    };
    for (NSString *field in invalid) for (NSString *value in invalid[field]) {
        NSString *raw=[link stringByReplacingOccurrencesOfString:field withString:value];
        assert(!SFWorkspaceLink([NSURL URLWithString:raw]));
    }
    puts("Workspace links: Linux, Windows, escaped colon and rejected unsafe destinations passed");
    return 0;
} }

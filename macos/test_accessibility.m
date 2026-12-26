#import "MacAccessibility.h"
#include <assert.h>
#include <sys/socket.h>
#include <unistd.h>

// Exercise the session's identity table without querying an application.
@interface SFAXSession : NSObject
@property(strong) NSMutableArray<NSMapTable *> *pages;
- (NSString *)record:(id)node windowID:(NSString *)key role:(NSString *)role actions:(NSArray *)actions
                page:(NSMapTable *)page;
@end

static NSString *record(SFAXSession *session, id node, NSString *window, NSArray *actions) {
    NSMapTable *page = [NSMapTable strongToStrongObjectsMapTable];
    NSString *handle = [session record:node windowID:window role:@"AXButton" actions:actions page:page];
    [session.pages addObject:page];
    return handle;
}

static void handles(void) {
    SFAXSession *first = [SFAXSession new], *second = [SFAXSession new];
    first.pages = [NSMutableArray array];
    second.pages = [NSMutableArray array];
    NSObject *button = [NSObject new];
    NSString *key = record(first, button, @"one", @[@"press"]);
    assert(![key isEqual:record(second, button, @"one", @[@"press"])]);
    assert(![key isEqual:record(first, [NSObject new], @"one", @[@"press"])]);
    assert([key isEqual:record(first, button, @"one", @[@"press"])]);
    NSString *moved = record(first, button, @"two", @[@"press"]);
    assert(![key isEqual:moved]);
    record(first, button, @"two", @[]);
    for (NSMapTable *old in first.pages) assert(![old objectForKey:button]);
    assert(![moved isEqual:record(first, button, @"two", @[@"press"])]);
}

// Requests here either lack a grant or have no issued handles. None may
// enumerate apps, create a system-wide AX object, ask for TCC, or send input.
static NSArray *exchange(NSString *requests, BOOL allowed) {
    int pair[2];
    assert(!socketpair(AF_UNIX, SOCK_STREAM, 0, pair));
    NSData *wire = [requests dataUsingEncoding:NSUTF8StringEncoding];
    assert(write(pair[0], wire.bytes, wire.length) == (ssize_t)wire.length);
    assert(!shutdown(pair[0], SHUT_WR));
    SFServeAccessibility(pair[1], ^BOOL { return allowed; });
    FILE *output = fdopen(pair[0], "r");
    assert(output);
    NSMutableArray *replies = [NSMutableArray array];
    char line[1024];
    while (fgets(line, sizeof line, output)) {
        NSData *data = [NSData dataWithBytes:line length:strlen(line)];
        NSDictionary *reply = [NSJSONSerialization JSONObjectWithData:data options:0 error:NULL];
        assert([reply[@"error"] isKindOfClass:NSString.class] && reply.count == 1);
        [replies addObject:reply[@"error"]];
    }
    assert(feof(output));
    fclose(output);
    return replies;
}

int main(void) {
    @autoreleasepool {
        handles();
        NSArray *locked = exchange(@"{\"op\":\"list_windows\"}\n{\"op\":\"list_windows\"}\n", NO);
        assert(locked.count == 1 && [locked.firstObject containsString:@"Unlock"]);
        NSArray *errors = exchange(@"[]\n{\"op\":\"press\",\"element_id\":\"old\"}\n"
                                   @"{\"op\":\"screenshot\",\"window_id\":\"old\"}\n{\"op\":\"eval\"}\n", YES);
        assert(errors.count == 4);
        assert([errors[1] containsString:@"Stale"] && [errors[2] containsString:@"Stale"]);
        assert([errors[3] containsString:@"Unknown"]);
    }
    return 0;
}

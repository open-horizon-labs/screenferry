#pragma once
#import <Foundation/Foundation.h>
#import <Network/Network.h>

#import <arpa/inet.h>
#import "Tailnet.h"

static inline BOOL SFFleetTailnet(NSDictionary *profile) {
    return [profile[@"tailnet"] isEqual:@YES];
}

static inline BOOL SFFleetHost(NSString *name) {
    return SFTailnetHost(name.UTF8String) && name.length==strlen(name.UTF8String);
}

static inline BOOL SFFleetWorkspace(NSString *name) {
    return SFTailnetWorkspace(name.UTF8String) && name.length==strlen(name.UTF8String);
}

// Only a destination, never a profile. Match the wire spelling before decoding:
// no alternate authority, extra/duplicate keys, fragments or escaped delimiters.
static inline NSDictionary *SFWorkspaceLink(NSURL *url) {
    NSString *raw=url.absoluteString, *prefix=@"screenferry://workspace?";
    if (raw.length>600 || ![raw hasPrefix:prefix]) return nil;
    NSArray<NSString *> *parts=[[raw substringFromIndex:prefix.length] componentsSeparatedByString:@"&"];
    if (parts.count!=3 || ![parts[0] hasPrefix:@"host="] || ![parts[1] hasPrefix:@"workspace="] ||
        ![parts[2] hasPrefix:@"target="]) return nil;
    NSString *host=[parts[0] substringFromIndex:@"host=".length];
    NSString *workspace=[[parts[1] substringFromIndex:@"workspace=".length]
        stringByReplacingOccurrencesOfString:@"%3A" withString:@":"];
    NSString *target=[parts[2] substringFromIndex:@"target=".length];
    if (!SFFleetHost(host) || !SFFleetWorkspace(workspace) ||
        (![target isEqual:@"linux"] && ![target isEqual:@"windows"])) return nil;
    return @{@"host":host,@"workspace":workspace,@"target":target};
}

// Check the connected address, not a second DNS lookup. Tailscale's IPv4
// service uses 100.64.0.0/10. The host separately verifies our peer identity.
static inline BOOL SFFleetPeer(nw_connection_t connection, NSDictionary *profile) {
    if (!SFFleetTailnet(profile)) return YES;
    nw_path_t path=nw_connection_copy_current_path(connection);
    nw_endpoint_t peer=path ? nw_path_copy_effective_remote_endpoint(path) : nil;
    if (!peer || nw_endpoint_get_type(peer)!=nw_endpoint_type_address) return NO;
    const struct sockaddr_in *v4=(const struct sockaddr_in *)nw_endpoint_get_address(peer);
    return v4 && v4->sin_family==AF_INET && (ntohl(v4->sin_addr.s_addr)>>22)==0x191;
}

// Unstarted TLS on the main queue: system trust for the exact MagicDNS
// hostname, or the paired certificate pin for an imported private address.
nw_connection_t SFFleetConnection(NSDictionary *profile);

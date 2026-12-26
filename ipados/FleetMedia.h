#pragma once
#import <UIKit/UIKit.h>

// Main queue only. Checks available tailnet media roles without joining.
// Completion is asynchronous: nil on failure, an empty array if none are available.
// Invoke the returned block on the main queue to cancel without completion.
dispatch_block_t SFCheckTailnetMedia(NSDictionary *profile, void (^completion)(NSArray<NSString *> *roles));

// A selected fleet route, not a display session. Starts with all roles off.
UIViewController *SFFleetMediaController(NSDictionary *profile);

// Main queue: display and foreground media hold independent idle-timer votes.
void SFSetDisplayAwake(BOOL awake);

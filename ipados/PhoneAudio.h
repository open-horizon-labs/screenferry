#pragma once
#import <UIKit/UIKit.h>
#import "PhoneAudioState.h"

// Main queue only. A single join covers exactly the selected roles. Report
// transitions and failures to the initiating controller, never auto-rejoin.
@protocol SFPhoneSession <NSObject>
@property(nonatomic,readonly) SFPhoneState state;
- (void)joinRoles:(unsigned)roles changed:(void (^)(NSString *failure))changed;
- (void)toggleMute;
- (void)leave;
@end

@interface SFPhoneAudio : UIViewController
@property(nonatomic,copy) NSDictionary *inputDestination;
- (instancetype)initWithDestination:(NSString *)destination availableRoles:(unsigned)roles
                            session:(id<SFPhoneSession>)session;
- (void)leave;
@end

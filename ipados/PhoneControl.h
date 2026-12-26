#pragma once
#import <UIKit/UIKit.h>

// Foreground input only. A media presenter retains its own session and
// supplies the visible call status and mute action while this view is up.
@interface SFPhoneControl : UIViewController
+ (instancetype)presentFrom:(UIViewController *)parent destination:(NSDictionary *)profile;
@property(nonatomic,copy) dispatch_block_t toggleMute;
- (void)showCall:(NSString *)status muteTitle:(NSString *)title;
@end

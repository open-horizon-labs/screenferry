#pragma once
#import <Foundation/Foundation.h>

NS_ASSUME_NONNULL_BEGIN

@interface SFInputScreen : NSObject
@property(nonatomic,readonly,copy) NSString *device, *attachment;
@property(nonatomic,readonly) NSInteger head; // -1 on Linux; 0 or 1 on Windows
@end

// Main queue only. One search, then one explicit choice from that result.
// Keep the wire until done; cancelling closes just this input and drops callbacks.
@interface SFPhoneInputWire : NSObject
- (instancetype)initWithDestination:(NSDictionary *)destination keyboard:(BOOL)keyboard;
- (void)discover:(void (^)(NSArray<SFInputScreen *> * _Nullable screens))completion;
- (void)connect:(SFInputScreen *)screen ready:(dispatch_block_t)ready ended:(dispatch_block_t)ended;
- (BOOL)send:(NSData *)record;
- (void)cancel;
@end

NS_ASSUME_NONNULL_END

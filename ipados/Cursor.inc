// One state per connection. The reader replaces the latest position and shape;
// the display link consumes them even while there are no new video frames.
@interface RemoteCursor : NSObject
- (BOOL)readFrom:(Stream *)stream length:(uint32_t)length;
- (BOOL)displayIn:(UIImageView *)view video:(CGSize)video relayout:(BOOL)relayout;
@end

@implementation RemoteCursor {
    UIImage *_shape;
    CGPoint _position, _hotspot;
    BOOL _visible, _changed;
}
static uint16_t cursorField(const uint8_t *p) { return p[0]*256+p[1]; }

- (BOOL)readFrom:(Stream *)stream length:(uint32_t)length {
    uint8_t header[9];
    if (!readAll(stream.fd,header,MIN(length,sizeof header))) return NO;
    if (length==1 && header[0]==0) {
        @synchronized(self) { _visible=NO; _changed=YES; }
        return YES;
    }
    if (length==5 && header[0]==1) {
        @synchronized(self) {
            _position=CGPointMake(cursorField(header+1)/65535.0,cursorField(header+3)/65535.0);
            _visible=_changed=YES;
        }
        return YES;
    }
    if (length<sizeof header || header[0]!=2) { stream.failure=@"Invalid cursor packet."; return NO; }
    unsigned w=cursorField(header+1), h=cursorField(header+3);
    unsigned x=cursorField(header+5), y=cursorField(header+7);
    if (!w || !h || w>256 || h>256 || x>=w || y>=h || length!=sizeof header+4*w*h) {
        stream.failure=@"Invalid cursor image.";
        return NO;
    }
    NSMutableData *pixels=[NSMutableData dataWithLength:4*w*h];
    if (!readAll(stream.fd,pixels.mutableBytes,pixels.length)) return NO;
    CGDataProviderRef provider=CGDataProviderCreateWithCFData((__bridge CFDataRef)pixels);
    CGColorSpaceRef color=CGColorSpaceCreateWithName(kCGColorSpaceSRGB);
    CGImageRef image=CGImageCreate(w,h,8,32,4*w,color,kCGBitmapByteOrder32Little|kCGImageAlphaPremultipliedFirst,
                                   provider,NULL,true,kCGRenderingIntentDefault);
    CGColorSpaceRelease(color);
    CGDataProviderRelease(provider);
    if (!image) { stream.failure=@"Couldn’t read the cursor image."; return NO; }
    UIImage *shape=[UIImage imageWithCGImage:image];
    CGImageRelease(image);
    @synchronized(self) {
        _shape=shape;
        _hotspot=CGPointMake(x,y);
        _changed=YES;
    }
    return YES;
}
- (BOOL)displayIn:(UIImageView *)view video:(CGSize)video relayout:(BOOL)relayout {
    UIImage *image;
    CGPoint point, hot;
    @synchronized(self) {
        if (!_changed && !relayout) return NO;
        _changed=NO;
        image=_visible ? _shape : nil;
        point=_position; hot=_hotspot;
    }
    if (view.image!=image) view.image=image;
    if (!image || !video.width || !video.height) return YES;
    CGSize bounds=view.superview.bounds.size;
    CGFloat sx=bounds.width/video.width, sy=bounds.height/video.height;
    view.frame=CGRectMake((point.x*(video.width-1)-hot.x)*sx,(point.y*(video.height-1)-hot.y)*sy,
                          image.size.width*sx,image.size.height*sy);
    return YES;
}
@end

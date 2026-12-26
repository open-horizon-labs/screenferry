#import "PhoneControl.h"
#import "PhoneInputWire.h"
#import "PhoneInputPad.h"
#import "FleetConnection.h"
#import <GameController/GameController.h>

@interface SFPhoneControl () <UITableViewDelegate,UITableViewDataSource>
@end

@implementation SFPhoneControl {
    NSDictionary *_destination;
    SFPhoneInputWire *_wire;
    NSArray<SFInputScreen *> *_screens;
    BOOL _keyboard;
    UIStackView *_content, *_call;
    UILabel *_status, *_detail;
    UIButton *_mute;
    UITableView *_choices;
    SFPhoneInputPad *_pad;
}

+ (instancetype)presentFrom:(UIViewController *)parent destination:(NSDictionary *)profile {
    NSString *host=profile[@"host"], *workspace=profile[@"workspace"], *target=profile[@"target"];
    if (UIDevice.currentDevice.userInterfaceIdiom!=UIUserInterfaceIdiomPhone || parent.presentedViewController ||
        !SFFleetTailnet(profile) || ![host isEqual:profile[@"address"]] || !SFFleetHost(host) ||
        !SFFleetWorkspace(workspace) || (![target isEqual:@"linux"] && ![target isEqual:@"windows"])) return nil;
    SFPhoneControl *control=[SFPhoneControl new];
    control->_destination=@{@"tailnet":@YES,@"host":host,@"address":host,@"workspace":workspace,@"target":target};
    UINavigationController *nav=[[UINavigationController alloc] initWithRootViewController:control];
    // The underlying phone media view must stay on screen and receive scene
    // notifications. A push or ordinary full-screen presentation ends its call.
    nav.modalPresentationStyle=UIModalPresentationOverFullScreen;
    [parent presentViewController:nav animated:YES completion:nil];
    return control;
}

- (UILabel *)label:(UIFontTextStyle)style {
    UILabel *label=[UILabel new];
    label.font=[UIFont preferredFontForTextStyle:style];
    label.adjustsFontForContentSizeCategory=YES;
    label.numberOfLines=0;
    return label;
}

- (void)viewDidLoad {
    [super viewDidLoad];
    self.title=@"Control a screen";
    self.view.backgroundColor=UIColor.systemBackgroundColor;
    self.navigationItem.leftBarButtonItem=[[UIBarButtonItem alloc] initWithBarButtonSystemItem:UIBarButtonSystemItemDone
        target:self action:@selector(done)];
    UILabel *destination=[self label:UIFontTextStyleSubheadline];
    destination.numberOfLines=2;
    destination.lineBreakMode=NSLineBreakByTruncatingMiddle;
    destination.text=[NSString stringWithFormat:@"%@ · %@ · %@",[_destination[@"target"] isEqual:@"windows"] ? @"Windows" : @"Linux",
                      _destination[@"workspace"],_destination[@"host"]];
    destination.textColor=UIColor.secondaryLabelColor;
    _status=[self label:UIFontTextStyleSubheadline];
    _mute=[UIButton buttonWithConfiguration:UIButtonConfiguration.tintedButtonConfiguration primaryAction:nil];
    [_mute addTarget:self action:@selector(mute) forControlEvents:UIControlEventTouchUpInside];
    _call=[[UIStackView alloc] initWithArrangedSubviews:@[_status,_mute]];
    _call.spacing=8;
    _call.alignment=UIStackViewAlignmentCenter;
    _call.hidden=YES;
    _detail=[self label:UIFontTextStyleBody];
    _choices=[[UITableView alloc] initWithFrame:CGRectZero style:UITableViewStylePlain];
    _choices.dataSource=self;
    _choices.delegate=self;
    _choices.rowHeight=UITableViewAutomaticDimension;
    _choices.estimatedRowHeight=60;
    _content=[[UIStackView alloc] initWithArrangedSubviews:@[destination,_call,_detail,_choices]];
    _content.axis=UILayoutConstraintAxisVertical;
    _content.spacing=12;
    _content.translatesAutoresizingMaskIntoConstraints=NO;
    [self.view addSubview:_content];
    UILayoutGuide *safe=self.view.safeAreaLayoutGuide;
    [NSLayoutConstraint activateConstraints:@[
        [_content.topAnchor constraintEqualToAnchor:safe.topAnchor constant:8],
        [_content.bottomAnchor constraintEqualToAnchor:safe.bottomAnchor constant:-12],
        [_content.leadingAnchor constraintEqualToAnchor:safe.leadingAnchor constant:20],
        [_content.trailingAnchor constraintEqualToAnchor:safe.trailingAnchor constant:-20]
    ]];
    NSNotificationCenter *center=NSNotificationCenter.defaultCenter;
    [center addObserver:self selector:@selector(lostFocus:) name:UIWindowDidResignKeyNotification object:nil];
    [center addObserver:self selector:@selector(lostFocus:) name:UISceneWillDeactivateNotification object:nil];
    [center addObserver:self selector:@selector(lostFocus:) name:UISceneDidDisconnectNotification object:nil];
    [center addObserver:self selector:@selector(keyboardsChanged:) name:GCKeyboardDidConnectNotification object:nil];
    [center addObserver:self selector:@selector(keyboardsChanged:) name:GCKeyboardDidDisconnectNotification object:nil];
    [self reset:nil];
}

- (void)showCall:(NSString *)status muteTitle:(NSString *)title {
    [self loadViewIfNeeded];
    _call.hidden=!status.length;
    _status.text=status;
    _mute.hidden=!title.length;
    [_mute setTitle:title forState:UIControlStateNormal];
}
- (void)mute { if (_toggleMute) _toggleMute(); }

- (BOOL)focused {
    UIWindow *window=self.view.window;
    return window.isKeyWindow && window.windowScene.activationState==UISceneActivationStateForegroundActive &&
           !self.navigationController.isBeingDismissed;
}
- (void)lostFocus:(NSNotification *)note {
    if (_wire && (note.object==self.view.window || note.object==self.view.window.windowScene))
        [self reset:@"Control stopped. Choose an input to start again."];
}
- (void)keyboardsChanged:(NSNotification *)note {
    if (_keyboard && _wire && [note.name isEqual:GCKeyboardDidDisconnectNotification])
        [self reset:@"Keyboard disconnected."];
    if (!_wire) [_choices reloadData];
}
- (void)viewWillDisappear:(BOOL)animated {
    [self reset:nil];
    [super viewWillDisappear:animated];
}
- (void)done {
    [self reset:nil];
    [self dismissViewControllerAnimated:YES completion:nil];
}
- (void)stop { [self reset:@"Control stopped."]; }
- (void)reset:(NSString *)message {
    SFPhoneInputWire *wire=_wire;
    _wire=nil;
    [wire cancel];
    [_pad stop];
    [_pad removeFromSuperview];
    _pad=nil;
    _screens=nil;
    _choices.hidden=NO;
    self.navigationItem.rightBarButtonItem=nil;
    _detail.text=message ?: @"Choose an input. Nothing is sent until you select a connected screen.";
    [_choices reloadData];
}

- (NSInteger)tableView:(UITableView *)table numberOfRowsInSection:(NSInteger)section {
    return _wire ? _screens.count : 2;
}
- (NSString *)screenLabel:(SFInputScreen *)screen {
    return screen.head<0 ? screen.device : [NSString stringWithFormat:@"%@ · Head %ld",screen.device,(long)screen.head];
}
- (UITableViewCell *)tableView:(UITableView *)table cellForRowAtIndexPath:(NSIndexPath *)path {
    UITableViewCell *cell=[table dequeueReusableCellWithIdentifier:@"source"];
    if (!cell) cell=[[UITableViewCell alloc] initWithStyle:UITableViewCellStyleSubtitle reuseIdentifier:@"source"];
    UIListContentConfiguration *row=[cell defaultContentConfiguration];
    BOOL enabled=YES;
    if (_screens) {
        row.text=[self screenLabel:_screens[path.row]];
        row.image=[UIImage systemImageNamed:@"display"];
    } else if (path.row==0) {
        row.text=@"Use as touchpad";
        row.image=[UIImage systemImageNamed:@"hand.point.up.left"];
    } else {
        enabled=GCKeyboard.coalescedKeyboard!=nil;
        row.text=@"Use a keyboard";
        if (!enabled) row.secondaryText=@"Connect a hardware keyboard to this iPhone.";
        row.image=[UIImage systemImageNamed:@"keyboard"];
    }
    row.textProperties.numberOfLines=row.secondaryTextProperties.numberOfLines=0;
    if (!enabled) row.textProperties.color=UIColor.secondaryLabelColor;
    cell.contentConfiguration=row;
    cell.userInteractionEnabled=enabled;
    cell.accessibilityTraits=UIAccessibilityTraitButton | (enabled ? 0 : UIAccessibilityTraitNotEnabled);
    cell.accessoryType=enabled ? UITableViewCellAccessoryDisclosureIndicator : UITableViewCellAccessoryNone;
    return cell;
}
- (void)tableView:(UITableView *)table didSelectRowAtIndexPath:(NSIndexPath *)path {
    [table deselectRowAtIndexPath:path animated:YES];
    if (!self.focused) return;
    if (!_wire) [self discoverKeyboard:path.row!=0];
    else if (path.row<_screens.count) [self connect:_screens[path.row]];
}

- (void)discoverKeyboard:(BOOL)keyboard {
    if (keyboard && !GCKeyboard.coalescedKeyboard) return;
    _keyboard=keyboard;
    _wire=[[SFPhoneInputWire alloc] initWithDestination:_destination keyboard:keyboard];
    self.navigationItem.rightBarButtonItem=[[UIBarButtonItem alloc] initWithBarButtonSystemItem:UIBarButtonSystemItemCancel
        target:self action:@selector(stop)];
    _detail.text=@"Looking for connected screens…";
    [_choices reloadData];
    __weak SFPhoneControl *weak=self;
    __weak SFPhoneInputWire *request=_wire;
    [_wire discover:^(NSArray<SFInputScreen *> *screens) {
        SFPhoneControl *s=weak;
        if (!s || !s->_wire || request!=s->_wire) return;
        if (!s.focused) { [s stop]; return; }
        if (!screens.count) {
            [s reset:screens ? @"No connected screens are accepting this input. Connect a display and try again." :
                               @"Couldn’t list screens. Check the workspace and try again."];
            return;
        }
        s->_screens=screens;
        s->_detail.text=keyboard ? @"Select a screen to start typing. Switching away stops control." :
                                   @"Select a screen to start pointing. Switching away stops control.";
        [s->_choices reloadData];
    }];
}

- (void)connect:(SFInputScreen *)screen {
    NSString *label=[self screenLabel:screen];
    _screens=nil;
    [_choices reloadData];
    _detail.text=[NSString stringWithFormat:@"Connecting to %@…",label];
    __weak SFPhoneControl *weak=self;
    __weak SFPhoneInputWire *request=_wire;
    [_wire connect:screen ready:^{
        SFPhoneControl *s=weak;
        if (!s || !s->_wire || request!=s->_wire) return;
        if (!s.focused || (s->_keyboard && !GCKeyboard.coalescedKeyboard)) { [s stop]; return; }
        [s activate:label];
    } ended:^{
        SFPhoneControl *s=weak;
        if (s && s->_wire && request==s->_wire) [s reset:@"Control ended. Choose the screen again to reconnect."];
    }];
}
- (void)activate:(NSString *)label {
    self.navigationItem.rightBarButtonItem=[[UIBarButtonItem alloc] initWithTitle:@"Stop" style:UIBarButtonItemStyleDone
        target:self action:@selector(stop)];
    NSString *hint=_keyboard ? @"Press Esc to stop typing." :
        @"Slide to move. Tap to click or hold to drag. Use two fingers to scroll or tap for a right-click.";
    _detail.text=[NSString stringWithFormat:@"%@ · %@\n%@",_keyboard ? @"Typing" : @"Touchpad",label,hint];
    _choices.hidden=YES;
    __weak SFPhoneControl *weak=self;
    __weak SFPhoneInputWire *request=_wire;
    _pad=[[SFPhoneInputPad alloc] initWithKeyboard:_keyboard send:^BOOL(NSData *record) {
        SFPhoneControl *s=weak;
        return s.focused && s->_wire==request && [request send:record];
    } stopped:^{
        SFPhoneControl *s=weak;
        if (s && s->_wire && s->_wire==request) [s stop];
    }];
    [_content addArrangedSubview:_pad];
    [self.view layoutIfNeeded];
    if (![_pad arm]) [self reset:@"Couldn’t focus this input. Choose the screen again."];
}
@end

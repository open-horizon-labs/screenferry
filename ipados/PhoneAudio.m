#import "PhoneAudio.h"
#import "PhoneControl.h"
#import <AVFoundation/AVFoundation.h>

@implementation SFPhoneAudio {
    NSString *_destination;
    unsigned _available;
    id<SFPhoneSession> _session;
    UILabel *_status;
    UISwitch *_mic, *_speaker, *_camera;
    UIButton *_join, *_mute;
    __weak SFPhoneControl *_control;
}

- (instancetype)initWithDestination:(NSString *)destination availableRoles:(unsigned)roles
                            session:(id<SFPhoneSession>)session {
    if ((self = [super initWithNibName:nil bundle:nil])) {
        _destination = [destination copy];
        _available = roles;
        _session = session;
    }
    return self;
}

- (UILabel *)label:(NSString *)text style:(UIFontTextStyle)style {
    UILabel *label=[UILabel new];
    label.text=text;
    label.font=[UIFont preferredFontForTextStyle:style];
    label.adjustsFontForContentSizeCategory=YES;
    label.numberOfLines=0;
    return label;
}

- (UIStackView *)row:(NSString *)name control:(UISwitch *)control {
    UILabel *label=[self label:name style:UIFontTextStyleBody];
    label.isAccessibilityElement=NO;
    control.accessibilityLabel=name;
    [control addTarget:self action:@selector(selectionChanged) forControlEvents:UIControlEventValueChanged];
    UIStackView *row=[[UIStackView alloc] initWithArrangedSubviews:@[label,control]];
    row.alignment=UIStackViewAlignmentCenter;
    row.spacing=12;
    [row.heightAnchor constraintGreaterThanOrEqualToConstant:44].active=YES;
    return row;
}

- (void)viewDidLoad {
    [super viewDidLoad];
    self.view.backgroundColor=UIColor.systemBackgroundColor;
    UIScrollView *scroll=[UIScrollView new];
    scroll.translatesAutoresizingMaskIntoConstraints=NO;
    [self.view addSubview:scroll];
    UILabel *title=[self label:_destination style:UIFontTextStyleTitle2];
    _mic=[UISwitch new];
    _speaker=[UISwitch new];
    _camera=[UISwitch new];
    _status=[self label:nil style:UIFontTextStyleHeadline];
    _join=[UIButton buttonWithConfiguration:UIButtonConfiguration.filledButtonConfiguration primaryAction:nil];
    _mute=[UIButton buttonWithConfiguration:UIButtonConfiguration.tintedButtonConfiguration primaryAction:nil];
    [_join addTarget:self action:@selector(toggleJoin) forControlEvents:UIControlEventTouchUpInside];
    [_mute addTarget:self action:@selector(toggleMute) forControlEvents:UIControlEventTouchUpInside];
    for (UIButton *button in @[_join,_mute]) {
        NSLayoutConstraint *height=[button.heightAnchor constraintGreaterThanOrEqualToConstant:48];
        height.priority=999;
        height.active=YES;
    }
    UILabel *hint=[self label:@"Keep Screenferry open. Leaving the app stops sharing. Leave and rejoin to change devices." style:UIFontTextStyleFootnote];
    hint.textColor=UIColor.secondaryLabelColor;
    UIStackView *stack=[[UIStackView alloc] initWithArrangedSubviews:@[title]];
    if (_available & SFPhoneMic) [stack addArrangedSubview:[self row:@"Built-in microphone" control:_mic]];
    if (_available & SFPhoneSpeaker) [stack addArrangedSubview:[self row:@"Built-in speaker" control:_speaker]];
    if (_available & SFPhoneCamera) [stack addArrangedSubview:[self row:@"Front camera" control:_camera]];
    for (UIView *item in @[_status,_mute,_join,hint]) [stack addArrangedSubview:item];
    if (_inputDestination) {
        UIButton *input=[UIButton buttonWithConfiguration:UIButtonConfiguration.tintedButtonConfiguration primaryAction:nil];
        [input setTitle:@"Control a screen" forState:UIControlStateNormal];
        [input.heightAnchor constraintGreaterThanOrEqualToConstant:48].active=YES;
        [input addTarget:self action:@selector(controlScreen) forControlEvents:UIControlEventTouchUpInside];
        [stack addArrangedSubview:input];
    }
    stack.axis=UILayoutConstraintAxisVertical;
    stack.spacing=16;
    stack.translatesAutoresizingMaskIntoConstraints=NO;
    [scroll addSubview:stack];
    UILayoutGuide *safe=self.view.safeAreaLayoutGuide, *content=scroll.contentLayoutGuide;
    [NSLayoutConstraint activateConstraints:@[
        [scroll.topAnchor constraintEqualToAnchor:safe.topAnchor], [scroll.bottomAnchor constraintEqualToAnchor:safe.bottomAnchor],
        [scroll.leadingAnchor constraintEqualToAnchor:safe.leadingAnchor], [scroll.trailingAnchor constraintEqualToAnchor:safe.trailingAnchor],
        [stack.topAnchor constraintEqualToAnchor:content.topAnchor constant:24], [stack.bottomAnchor constraintEqualToAnchor:content.bottomAnchor constant:-24],
        [stack.leadingAnchor constraintEqualToAnchor:content.leadingAnchor constant:20], [stack.trailingAnchor constraintEqualToAnchor:content.trailingAnchor constant:-20],
        [stack.widthAnchor constraintEqualToAnchor:scroll.frameLayoutGuide.widthAnchor constant:-40]
    ]];
    NSNotificationCenter *center=NSNotificationCenter.defaultCenter;
    [center addObserver:self selector:@selector(deactivate:) name:UISceneWillDeactivateNotification object:nil];
    [center addObserver:self selector:@selector(activate:) name:UISceneDidActivateNotification object:nil];
    [self selectionChanged];
}

- (void)viewWillDisappear:(BOOL)animated {
    [self leave];
    [super viewWillDisappear:animated];
}

- (void)deactivate:(NSNotification *)note {
    if (note.object==self.view.window.windowScene) [self leave];
}

- (void)activate:(NSNotification *)note {
    if (note.object==self.view.window.windowScene) [self selectionChanged];
}

- (unsigned)roles {
    return (_mic.on ? SFPhoneMic : 0) | (_speaker.on ? SFPhoneSpeaker : 0) | (_camera.on ? SFPhoneCamera : 0);
}

// Permission prompts deactivate the scene. They never imply consent to start:
// the user presses Join after granting the selected permissions.
- (unsigned)permissionNeeded {
    if (_mic.on && AVAudioApplication.sharedInstance.recordPermission!=AVAudioApplicationRecordPermissionGranted)
        return SFPhoneMic;
    if (_camera.on && [AVCaptureDevice authorizationStatusForMediaType:AVMediaTypeVideo]!=AVAuthorizationStatusAuthorized)
        return SFPhoneCamera;
    return 0;
}

- (void)showStatus:(NSString *)failure {
    SFPhoneState state=_session.state;
    BOOL idle=state.phase==SFPhoneIdle, live=state.phase==SFPhoneLive;
    _mic.enabled=_speaker.enabled=_camera.enabled=idle;
    _mute.hidden=!live || !(state.roles & SFPhoneMic);
    [_mute setTitle:state.micMuted ? @"Unmute microphone" : @"Mute microphone" forState:UIControlStateNormal];
    NSString *action=live ? @"Leave" : @"Cancel";
    NSString *status=state.phase==SFPhoneJoining ? @"Requesting access…" : @"Starting devices…";
    _join.enabled=YES;
    if (idle) {
        unsigned permission=[self permissionNeeded];
        action=@"Join";
        status=self.roles ? @"Not connected" : @"Choose what to share.";
        if (!_available) status=@"This profile has no microphone, speaker or camera access.";
        _join.enabled=self.roles!=0;
        if (permission==SFPhoneMic) {
            action=@"Allow microphone";
            _join.enabled=AVAudioApplication.sharedInstance.recordPermission==AVAudioApplicationRecordPermissionUndetermined;
            status=_join.enabled ? @"Allow microphone access before joining." : @"Enable microphone access in Settings or turn it off here.";
        } else if (permission==SFPhoneCamera) {
            action=@"Allow camera";
            _join.enabled=[AVCaptureDevice authorizationStatusForMediaType:AVMediaTypeVideo]==AVAuthorizationStatusNotDetermined;
            status=_join.enabled ? @"Allow camera access before joining." : @"Enable camera access in Settings or turn it off here.";
        }
    } else if (live) {
        NSMutableArray *items=[NSMutableArray array];
        if (state.roles & SFPhoneMic) [items addObject:state.micMuted ? @"Microphone muted" : @"Microphone live"];
        if (state.roles & SFPhoneSpeaker) [items addObject:@"Speaker on"];
        if (state.roles & SFPhoneCamera) [items addObject:@"Camera live"];
        status=[items componentsJoinedByString:@" · "];
    }
    [_join setTitle:action forState:UIControlStateNormal];
    _status.text=failure ?: status;
    [self refreshControl];
}

- (void)refreshControl {
    NSString *status=_session.state.phase==SFPhoneIdle ? nil : _status.text;
    [_control showCall:status muteTitle:_mute.hidden ? nil : _mute.currentTitle];
}

- (void)controlScreen {
    _control=[SFPhoneControl presentFrom:self destination:_inputDestination];
    __weak SFPhoneAudio *weak=self;
    _control.toggleMute=^{ [weak toggleMute]; };
    [self refreshControl];
}

- (void)selectionChanged {
    [self showStatus:nil];
}

- (void)leave {
    [_session leave];
}

- (void)dealloc {
    [_session leave];
}

- (void)toggleMute {
    [_session toggleMute];
}

- (void)toggleJoin {
    if (_session.state.phase!=SFPhoneIdle) { [self leave]; return; }
    UIWindowScene *scene=self.view.window.windowScene;
    if (!scene || scene.activationState!=UISceneActivationStateForegroundActive) return;
    __weak SFPhoneAudio *weakSelf=self;
    unsigned permission=[self permissionNeeded];
    if (permission) {
        _join.enabled=NO;
        void (^done)(BOOL)=^(BOOL allowed) {
            dispatch_async(dispatch_get_main_queue(), ^{ [weakSelf selectionChanged]; });
        };
        if (permission==SFPhoneMic) [AVAudioApplication requestRecordPermissionWithCompletionHandler:done];
        else [AVCaptureDevice requestAccessForMediaType:AVMediaTypeVideo completionHandler:done];
        return;
    }
    [_session joinRoles:self.roles changed:^(NSString *failure) {
        [weakSelf showStatus:failure];
    }];
}
@end

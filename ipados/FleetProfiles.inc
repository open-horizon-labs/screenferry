#import <UniformTypeIdentifiers/UniformTypeIdentifiers.h>
#import <sys/stat.h>
#import "FleetMedia.h"
#import "PhoneAudio.h"
#import "PhoneControl.h"

static NSArray<NSString *> *fleetTargets(void) {
    return @[@"linux",@"windows",@"macos"];
}

static NSString *fleetTargetName(NSDictionary *profile) {
    NSString *target=profile[@"target"];
    if ([target isEqual:@"macos"]) return @"macOS";
    return [target isEqual:@"windows"] ? @"Windows" : @"Linux";
}

static NSString *fleetTitle(NSDictionary *profile) {
    return [NSString stringWithFormat:@"%@ · %@",fleetTargetName(profile),profile[@"host"]];
}

static BOOL mediaProfile(NSDictionary *profile) {
    NSArray *roles=profile[@"roles"];
    return [roles containsObject:@"mic"] || [roles containsObject:@"speaker"] || [roles containsObject:@"camera"];
}

static BOOL validProfile(NSDictionary *p) {
    if (![p isKindOfClass:NSDictionary.class] || p.count!=8) return NO;
    for (NSString *key in @[@"host",@"address",@"key",@"pin",@"token",@"target",@"workspace"])
        if (![p[key] isKindOfClass:NSString.class]) return NO;
    NSString *host=p[@"host"], *workspace=p[@"workspace"];
    if (!host.length || host.length>128 || [host rangeOfCharacterFromSet:NSCharacterSet.controlCharacterSet].location!=NSNotFound ||
        ![host isEqual:[host stringByTrimmingCharactersInSet:NSCharacterSet.whitespaceAndNewlineCharacterSet]] ||
        !fleetAddress(p[@"address"]) || !validWorkspace(workspace.UTF8String,workspace.length) ||
        ![fleetTargets() containsObject:p[@"target"]]) return NO;
    for (NSString *field in @[@"key",@"pin",@"token"]) {
        NSString *value=p[field];
        if (!validFleetHex(value.UTF8String,value.length,[field isEqual:@"key"] ? 16 : 64)) return NO;
    }
    NSArray *roles=p[@"roles"];
    if (![roles isKindOfClass:NSArray.class] || !roles.count || roles.count>7) return NO;
    NSArray *allowed=@[@"display",@"keyboard",@"mouse",@"trackpad",@"mic",@"speaker",@"camera"];
    for (id role in roles) if (![allowed containsObject:role]) return NO;
    return [NSSet setWithArray:roles].count==roles.count;
}

// Read the original in place. A provider may deliver a larger file than advertised.
static NSDictionary *readProfile(NSURL *url) {
    if (!url.isFileURL) return nil;
    BOOL scoped=[url startAccessingSecurityScopedResource];
    __block NSDictionary *profile=nil;
    NSFileCoordinator *coordinator=[[NSFileCoordinator alloc] initWithFilePresenter:nil];
    [coordinator coordinateReadingItemAtURL:url options:0 error:NULL byAccessor:^(NSURL *file){
        int fd=open(file.fileSystemRepresentation,O_RDONLY|O_NONBLOCK|O_NOFOLLOW|O_CLOEXEC);
        if (fd<0) return;
        struct stat info;
        uint8_t bytes[4097]; size_t n=0;
        if (!fstat(fd,&info) && S_ISREG(info.st_mode) && info.st_size>0 && info.st_size<sizeof bytes) {
            while (n<sizeof bytes) {
                ssize_t count=read(fd,bytes+n,sizeof bytes-n);
                if (count<0 && errno==EINTR) continue;
                if (count<=0) {
                    if (!count && n==info.st_size) {
                        NSData *json=[NSData dataWithBytesNoCopy:bytes length:n freeWhenDone:NO];
                        NSDictionary *candidate=[NSJSONSerialization JSONObjectWithData:json options:0 error:NULL];
                        if (validProfile(candidate)) profile=candidate;
                    }
                    break;
                }
                n+=count;
            }
        }
        close(fd);
    }];
    if (scoped) [url stopAccessingSecurityScopedResource];
    return profile;
}

// Unlike local USB pairings, imported secrets must never enter defaults, backups
// or the synchronizable keychain. Store the complete set as one atomic item.
static NSMutableDictionary *profileQuery(void) {
    return [@{(__bridge id)kSecClass:(__bridge id)kSecClassGenericPassword,
              (__bridge id)kSecAttrService:@"Screenferry.PrivateWorkspaces",
              (__bridge id)kSecAttrAccount:@"profiles",
              (__bridge id)kSecAttrSynchronizable:@NO} mutableCopy];
}

static NSArray *loadProfiles(void) {
    NSMutableDictionary *query=profileQuery();
    query[(__bridge id)kSecReturnData]=@YES;
    CFTypeRef result=NULL;
    OSStatus status=SecItemCopyMatching((__bridge CFDictionaryRef)query,&result);
    if (status==errSecItemNotFound) return @[];
    if (status!=errSecSuccess) return nil;
    NSArray *profiles=[NSJSONSerialization JSONObjectWithData:CFBridgingRelease(result) options:0 error:NULL];
    if (![profiles isKindOfClass:NSArray.class]) return nil;
    for (NSDictionary *profile in profiles) if (!validProfile(profile)) return nil;
    return profiles;
}

static BOOL saveProfiles(NSArray *profiles) {
    NSMutableDictionary *query=profileQuery();
    if (!profiles.count) return SecItemDelete((__bridge CFDictionaryRef)query)==errSecSuccess;
    NSData *data=[NSJSONSerialization dataWithJSONObject:profiles options:0 error:NULL];
    NSDictionary *changes=@{(__bridge id)kSecValueData:data,
                            (__bridge id)kSecAttrAccessible:(__bridge id)kSecAttrAccessibleWhenPasscodeSetThisDeviceOnly};
    OSStatus status=SecItemUpdate((__bridge CFDictionaryRef)query,(__bridge CFDictionaryRef)changes);
    if (status!=errSecItemNotFound) return status==errSecSuccess;
    [query addEntriesFromDictionary:changes];
    return SecItemAdd((__bridge CFDictionaryRef)query,NULL)==errSecSuccess;
}

// Only the last confirmed destination is remembered. Manual entry starts on
// Linux. Neither a link nor a previous choice can preselect input.
@interface SFTailnetDestination : UITableViewController <UITextFieldDelegate>
@property(nonatomic) BOOL media;
@property(nonatomic,copy) NSDictionary *prefill;
@property(nonatomic,copy) void (^choose)(NSDictionary *route);
- (BOOL)canReplaceLink;
@end

@implementation SFTailnetDestination {
    UITextField *_host, *_workspace;
    __weak UITableViewCell *_controlCell;
    NSInteger _target;
    unsigned _input;
    BOOL _interacted;
    dispatch_block_t _cancelMediaCheck;
}

- (UITextField *)field:(NSString *)name placeholder:(NSString *)example value:(NSString *)value {
    UITextField *field=[UITextField new];
    field.accessibilityLabel=name;
    field.placeholder=example;
    field.text=value;
    field.font=[UIFont preferredFontForTextStyle:UIFontTextStyleBody];
    field.adjustsFontForContentSizeCategory=YES;
    field.autocorrectionType=UITextAutocorrectionTypeNo;
    field.autocapitalizationType=UITextAutocapitalizationTypeNone;
    field.smartDashesType=UITextSmartDashesTypeNo;
    field.spellCheckingType=UITextSpellCheckingTypeNo;
    field.clearButtonMode=UITextFieldViewModeWhileEditing;
    field.delegate=self;
    [field addTarget:self action:@selector(validate) forControlEvents:UIControlEventEditingChanged];
    return field;
}

- (void)viewDidLoad {
    [super viewDidLoad];
    self.title=@"Tailscale";
    self.navigationItem.largeTitleDisplayMode=UINavigationItemLargeTitleDisplayModeNever;
    self.navigationItem.rightBarButtonItem=[[UIBarButtonItem alloc] initWithTitle:_media ? @"Next" : @"Check"
        style:UIBarButtonItemStyleDone target:self action:@selector(proceed)];
    if (_prefill) {
        _target=[fleetTargets() indexOfObject:_prefill[@"target"]];
        self.navigationItem.leftBarButtonItem=[[UIBarButtonItem alloc] initWithBarButtonSystemItem:UIBarButtonSystemItemCancel target:self action:@selector(cancel)];
    }
    NSDictionary *saved=_prefill ?: [NSUserDefaults.standardUserDefaults dictionaryForKey:@"tailnetDestination"];
    _host=[self field:@"Host" placeholder:@"machine.tailnet.ts.net" value:saved[@"host"]];
    _host.keyboardType=UIKeyboardTypeURL;
    _host.returnKeyType=UIReturnKeyNext;
    _workspace=[self field:@"Workspace" placeholder:@"Workspace ID" value:saved[@"workspace"] ?: @"desk"];
    _workspace.keyboardType=UIKeyboardTypeASCIICapable;
    _workspace.returnKeyType=UIReturnKeyDone;
    self.tableView.keyboardDismissMode=UIScrollViewKeyboardDismissModeOnDrag;
    if (self.phoneMedia)
        [NSNotificationCenter.defaultCenter addObserver:self selector:@selector(sceneDeactivating:)
            name:UISceneWillDeactivateNotification object:nil];
    [self validate];
}

- (BOOL)phoneMedia { return _media && UIDevice.currentDevice.userInterfaceIdiom==UIUserInterfaceIdiomPhone; }
- (BOOL)windowsAudio { return self.phoneMedia && [fleetTargets()[_target] isEqual:@"windows"]; }

- (void)endCheck {
    if (!_cancelMediaCheck) return;
    _cancelMediaCheck();
    _cancelMediaCheck=nil;
    self.tableView.userInteractionEnabled=YES;
    [self validate];
}

- (void)sceneDeactivating:(NSNotification *)note {
    if (note.object==self.view.window.windowScene) [self endCheck];
}

- (void)viewWillDisappear:(BOOL)animated {
    [self endCheck];
    [super viewWillDisappear:animated];
}

- (void)cancel { [self endCheck]; self.choose(nil); }

// A second phone link may replace an untouched handoff, never a manual
// destination or one the user has edited or already taken to the chooser.
- (BOOL)canReplaceLink { return _prefill && !_interacted; }
- (void)textFieldDidBeginEditing:(UITextField *)field { _interacted=YES; }

- (void)validate {
    UIBarButtonItem *button=self.navigationItem.rightBarButtonItem;
    if (self.phoneMedia)
        button.title=_cancelMediaCheck ? @"Checking…" : self.windowsAudio ? @"Check audio" : @"Check media";
    button.enabled=!_cancelMediaCheck && SFFleetHost(_host.text) && SFFleetWorkspace(_workspace.text);
    [self updateControlCell];
}

- (void)updateControlCell {
    BOOL enabled=self.navigationItem.rightBarButtonItem.enabled;
    _controlCell.userInteractionEnabled=enabled;
    _controlCell.accessibilityTraits=UIAccessibilityTraitButton | (enabled ? 0 : UIAccessibilityTraitNotEnabled);
    _controlCell.tintAdjustmentMode=enabled ? UIViewTintAdjustmentModeNormal : UIViewTintAdjustmentModeDimmed;
    _controlCell.textLabel.enabled=enabled;
}

- (NSDictionary *)phoneDestination {
    return @{@"tailnet":@YES,@"host":_host.text,@"address":_host.text,@"workspace":_workspace.text,@"target":fleetTargets()[_target]};
}

- (BOOL)textFieldShouldReturn:(UITextField *)field {
    if (field==_host) [_workspace becomeFirstResponder];
    else [field resignFirstResponder];
    return NO;
}

- (void)checkMedia:(NSDictionary *)destination {
    __weak SFTailnetDestination *weak=self;
    self.tableView.userInteractionEnabled=NO;
    _cancelMediaCheck=SFCheckTailnetMedia(destination, ^(NSArray<NSString *> *roles) {
        SFTailnetDestination *sheet=weak;
        if (!sheet || !sheet->_cancelMediaCheck) return;
        [sheet endCheck];
        UIWindowScene *scene=sheet.view.window.windowScene;
        if (!scene || scene.activationState!=UISceneActivationStateForegroundActive ||
            sheet.navigationController.topViewController!=sheet) return;
        BOOL windows=[destination[@"target"] isEqual:@"windows"];
        if (!roles.count) {
            NSString *message=roles ? (windows ? @"No microphone or speaker is available for this Windows workspace." :
                @"No microphone, speaker or camera is available for this Linux workspace.") :
                (windows ? @"Check the computer, workspace and Windows audio service, then try again." :
                @"Check the computer, workspace and Linux media service, then try again.");
            UIAlertController *alert=[UIAlertController alertControllerWithTitle:windows ? @"Windows audio unavailable" : @"Linux media unavailable"
                message:message preferredStyle:UIAlertControllerStyleAlert];
            [alert addAction:[UIAlertAction actionWithTitle:@"OK" style:UIAlertActionStyleDefault handler:nil]];
            [sheet presentViewController:alert animated:YES completion:nil];
            return;
        }
        if (!windows) [NSUserDefaults.standardUserDefaults setObject:@{@"host":destination[@"host"],@"workspace":destination[@"workspace"]}
            forKey:@"tailnetDestination"];
        NSMutableDictionary *profile=destination.mutableCopy;
        profile[@"roles"]=roles;
        sheet.choose(profile.copy);
    });
    [self validate];
}

- (void)proceed {
    if (_cancelMediaCheck || !SFFleetHost(_host.text) || !SFFleetWorkspace(_workspace.text)) return;
    _interacted=YES;
    [self.view endEditing:YES];
    NSString *host=_host.text, *workspace=_workspace.text;
    if (self.phoneMedia) {
        [self checkMedia:self.phoneDestination];
        return;
    }
    [NSUserDefaults.standardUserDefaults setObject:@{@"host":host,@"workspace":workspace} forKey:@"tailnetDestination"];
    NSMutableArray *roles=[NSMutableArray arrayWithObject:@"display"];
    if (_input & SFKeyboard) [roles addObject:@"keyboard"];
    if (_input & SFTrackpad) [roles addObject:@"trackpad"];
    if (_input & SFMouse) [roles addObject:@"mouse"];
    self.choose(@{@"tailnet":@YES,@"host":host,@"address":host,@"workspace":workspace,
                  @"target":fleetTargets()[_target],@"roles":_media ? @[@"mic",@"speaker",@"camera"] : roles.copy});
}

- (NSInteger)numberOfSectionsInTableView:(UITableView *)table { return _media && !self.phoneMedia ? 2 : 4; }
- (NSInteger)tableView:(UITableView *)table numberOfRowsInSection:(NSInteger)section {
    if (self.phoneMedia && section>=2) return section==2 ? 2 : 1;
    return section<2 ? 1 : section==2 ? fleetTargets().count : 3;
}
- (NSString *)tableView:(UITableView *)table titleForHeaderInSection:(NSInteger)section {
    if (self.phoneMedia && section>=2) return section==2 ? @"Share with" : @"Keyboard or touchpad";
    return @[@"Host",@"Workspace",@"Desktop",@"Input (optional)"][section];
}
- (NSString *)tableView:(UITableView *)table titleForFooterInSection:(NSInteger)section {
    if (!section) return @"Use the full Tailscale name, such as machine.tailnet.ts.net.";
    if (self.phoneMedia) {
        if (section==3) return @"Control a connected screen without joining audio or video.";
        if (section!=2) return nil;
        return self.windowsAudio ? @"Check which audio devices Windows can use. Nothing is shared until you join." :
            @"Check which devices Linux can use. Nothing is shared until you join.";
    }
    if (section==1) return _media ? @"Next, choose what to share with Linux. Nothing starts until you join." :
        @"Check verifies the connection before you start a display.";
    if (section==3) return @"Choose a keyboard, one pointer or both. Leave all unchecked for view only.";
    return nil;
}
- (UITableViewCell *)tableView:(UITableView *)table cellForRowAtIndexPath:(NSIndexPath *)index {
    UITableViewCell *cell=[[UITableViewCell alloc] initWithStyle:UITableViewCellStyleDefault reuseIdentifier:nil];
    if (index.section<2) {
        UITextField *field=index.section ? _workspace : _host;
        field.translatesAutoresizingMaskIntoConstraints=NO;
        [cell.contentView addSubview:field];
        UILayoutGuide *margins=cell.contentView.layoutMarginsGuide;
        [NSLayoutConstraint activateConstraints:@[
            [field.leadingAnchor constraintEqualToAnchor:margins.leadingAnchor],
            [field.trailingAnchor constraintEqualToAnchor:margins.trailingAnchor],
            [field.topAnchor constraintEqualToAnchor:cell.contentView.topAnchor constant:8],
            [field.bottomAnchor constraintEqualToAnchor:cell.contentView.bottomAnchor constant:-8],
            [field.heightAnchor constraintGreaterThanOrEqualToConstant:32]
        ]];
        cell.selectionStyle=UITableViewCellSelectionStyleNone;
    } else if (self.phoneMedia && index.section==3) {
        _controlCell=cell;
        cell.textLabel.text=@"Control a screen";
        cell.accessoryType=UITableViewCellAccessoryDisclosureIndicator;
        [self updateControlCell];
    } else {
        BOOL target=index.section==2;
        UIListContentConfiguration *config=[cell defaultContentConfiguration];
        config.text=target ? fleetTargetName(@{@"target":fleetTargets()[index.row]}) :
            @[@"Keyboard",@"Mouse",@"Trackpad and touch"][index.row];
        if (self.phoneMedia) config.text=@[@"Linux media",@"Windows audio"][index.row];
        config.textProperties.numberOfLines=0;
        cell.contentConfiguration=config;
        BOOL selected=target ? _target==index.row : (_input & (1u<<index.row))!=0;
        cell.accessoryType=selected ? UITableViewCellAccessoryCheckmark : UITableViewCellAccessoryNone;
        cell.accessibilityTraits=UIAccessibilityTraitButton | (selected ? UIAccessibilityTraitSelected : 0);
    }
    return cell;
}
- (void)tableView:(UITableView *)table didSelectRowAtIndexPath:(NSIndexPath *)index {
    [table deselectRowAtIndexPath:index animated:NO];
    if (index.section<2) { [(index.section ? _workspace : _host) becomeFirstResponder]; return; }
    [self.view endEditing:YES];
    if (self.phoneMedia && index.section==3) {
        if (!self.navigationItem.rightBarButtonItem.enabled) return;
        _interacted=YES;
        [SFPhoneControl presentFrom:self destination:self.phoneDestination];
        return;
    }
    if (index.section==2) {
        _target=index.row;
        _interacted=YES;
        [self validate];
    } else {
        unsigned role=1u<<index.row;
        if (role!=SFKeyboard && !(_input & role)) _input&=SFKeyboard;
        _input^=role;
    }
    [table reloadSections:[NSIndexSet indexSetWithIndex:index.section] withRowAnimation:UITableViewRowAnimationNone];
}
@end

@interface SFFleetProfiles : UITableViewController <UIDocumentPickerDelegate>
@property(nonatomic) BOOL media;
@property(nonatomic,copy) NSArray<NSDictionary *> *inUse;
@property(nonatomic,copy) void (^choose)(NSDictionary *profile);
- (void)showTailnet:(NSDictionary *)link;
@end

@implementation SFFleetProfiles {
    NSArray<NSDictionary *> *_profiles, *_visible;
    // Files can take time to prepare its sheet before UIKit reports it as presented.
    __weak UIDocumentPickerViewController *_picker;
}
- (void)viewDidLoad {
    [super viewDidLoad];
    self.title=_media ? @"Media" : @"Private displays";
    self.tableView.rowHeight=UITableViewAutomaticDimension;
    self.tableView.estimatedRowHeight=68;
    self.navigationItem.rightBarButtonItem=self.editButtonItem;
    if (_choose) self.navigationItem.leftBarButtonItem=[[UIBarButtonItem alloc] initWithBarButtonSystemItem:UIBarButtonSystemItemCancel target:self action:@selector(cancel)];
    [self reload];
}
- (void)cancel { [self dismissViewControllerAnimated:YES completion:^{ self.choose(nil); }]; }
- (void)reload {
    _profiles=loadProfiles();
    NSMutableArray *rows=[NSMutableArray new];
    for (NSString *target in fleetTargets()) for (NSDictionary *p in _profiles)
        if ([p[@"target"] isEqual:target] && (_media ? mediaProfile(p) : [p[@"roles"] containsObject:@"display"]))
            [rows addObject:p];
    _visible=rows;
    self.editButtonItem.enabled=rows.count>0;
    [self.tableView reloadData];
}
- (void)notice:(NSString *)message {
    UIAlertController *alert=[UIAlertController alertControllerWithTitle:@"Private pairing" message:message preferredStyle:UIAlertControllerStyleAlert];
    [alert addAction:[UIAlertAction actionWithTitle:@"OK" style:UIAlertActionStyleDefault handler:nil]];
    [self presentViewController:alert animated:YES completion:nil];
}
- (void)change:(NSDictionary *)old to:(NSDictionary *)profile {
    if (old && [_inUse containsObject:old]) {
        [self notice:@"Disconnect this display and close its media controls before changing the pairing."];
        return;
    }
    NSDictionary *item=profile ?: old;
    NSString *action=!profile ? @"Forget" : old ? @"Replace" : @"Save";
    NSString *details=[NSString stringWithFormat:@"%@\n%@\n%@",item[@"workspace"],item[@"address"],[item[@"roles"] componentsJoinedByString:@", "]];
    NSString *warning=profile ? @"Save only a file you trust. Delete the original from Files after saving. Nothing connects automatically." : @"This removes the pairing from this device only.";
    UIAlertController *alert=[UIAlertController alertControllerWithTitle:fleetTitle(item) message:[NSString stringWithFormat:@"%@\n\n%@",details,warning] preferredStyle:UIAlertControllerStyleAlert];
    [alert addAction:[UIAlertAction actionWithTitle:@"Cancel" style:UIAlertActionStyleCancel handler:nil]];
    [alert addAction:[UIAlertAction actionWithTitle:action style:old ? UIAlertActionStyleDestructive : UIAlertActionStyleDefault handler:^(UIAlertAction *a){
        NSMutableArray *updated=[self->_profiles mutableCopy];
        if (old) [updated removeObject:old];
        if (profile) [updated addObject:profile];
        if (!saveProfiles(updated)) {
            [self notice:@"Couldn’t change the pairing. Set a device passcode and try again."];
            return;
        }
        [self setEditing:NO animated:NO];
        [self reload];
    }]];
    [self presentViewController:alert animated:YES completion:nil];
}
- (void)documentPicker:(UIDocumentPickerViewController *)picker didPickDocumentsAtURLs:(NSArray<NSURL *> *)urls {
    NSURL *url=urls.firstObject;
    self.tableView.userInteractionEnabled=NO;
    dispatch_async(dispatch_get_global_queue(QOS_CLASS_USER_INITIATED,0),^{
        NSDictionary *profile=readProfile(url);
        dispatch_async(dispatch_get_main_queue(),^{
            self.tableView.userInteractionEnabled=YES;
            if (!self.view.window) return;
            if (!profile) { [self notice:@"Choose a Screenferry JSON pairing file with a private IPv4 address."]; return; }
            if (self.media ? !mediaProfile(profile) : ![profile[@"roles"] containsObject:@"display"]) {
                [self notice:self.media ? @"Choose a pairing with microphone, speaker or camera access." : @"Choose a pairing with display access."];
                return;
            }
            NSDictionary *old=nil;
            for (NSDictionary *p in self->_profiles)
                if ([p[@"host"] isEqual:profile[@"host"]] && [p[@"workspace"] isEqual:profile[@"workspace"]] && [p[@"target"] isEqual:profile[@"target"]]) { old=p; break; }
            [self change:old to:profile];
        });
    });
}
- (NSInteger)numberOfSectionsInTableView:(UITableView *)table { return _visible.count ? 2 : 1; }
- (NSInteger)tableView:(UITableView *)table numberOfRowsInSection:(NSInteger)section { return section ? _visible.count : 2; }
- (NSString *)tableView:(UITableView *)table titleForHeaderInSection:(NSInteger)section { return section ? @"Choose a workspace" : nil; }
- (NSString *)tableView:(UITableView *)table titleForFooterInSection:(NSInteger)section {
    if (section) return nil;
    if (!_profiles) return @"Unlock this device to read imported pairings. Tailscale doesn’t need a pairing file.";
    return _media ? @"Choose a microphone, speaker or camera without connecting a display." :
        @"Use your Tailscale host name or import a private pairing file.";
}
- (UITableViewCell *)tableView:(UITableView *)table cellForRowAtIndexPath:(NSIndexPath *)index {
    UITableViewCell *cell=[table dequeueReusableCellWithIdentifier:@"pairing"] ?: [[UITableViewCell alloc] initWithStyle:UITableViewCellStyleDefault reuseIdentifier:@"pairing"];
    UIListContentConfiguration *config=[UIListContentConfiguration subtitleCellConfiguration];
    if (!index.section && !index.row) {
        config.text=@"Connect via Tailscale";
        config.secondaryText=[NSUserDefaults.standardUserDefaults dictionaryForKey:@"tailnetDestination"][@"host"];
        config.image=[UIImage systemImageNamed:@"network"];
        cell.accessoryType=UITableViewCellAccessoryDisclosureIndicator;
    } else if (!index.section) {
        config.text=_profiles ? @"Import from Files" : @"Retry";
        config.image=[UIImage systemImageNamed:_profiles ? @"square.and.arrow.down" : @"arrow.clockwise"];
        config.textProperties.color=cell.tintColor;
        cell.accessoryType=UITableViewCellAccessoryNone;
    } else {
        NSDictionary *profile=_visible[index.row];
        config.text=_media ? profile[@"host"] : fleetTitle(profile);
        config.secondaryText=[NSString stringWithFormat:@"%@ · %@",profile[@"workspace"],profile[@"address"]];
        config.image=[UIImage systemImageNamed:_media ? @"waveform" : @"display"];
        cell.accessoryType=UITableViewCellAccessoryDisclosureIndicator;
    }
    config.textProperties.numberOfLines=config.secondaryTextProperties.numberOfLines=0;
    cell.contentConfiguration=config;
    cell.accessibilityIdentifier=index.section ? @"fleet.profile" : index.row ? @"fleet.import" : @"fleet.tailnet";
    cell.accessibilityTraits|=UIAccessibilityTraitButton;
    return cell;
}
- (void)showTailnet:(NSDictionary *)link {
    UINavigationController *nav=self.navigationController;
    if (link) {
        UIViewController *top=nav.topViewController;
        if (_picker || top.presentedViewController || nav.transitionCoordinator ||
            self.tableView.editing || !self.tableView.userInteractionEnabled) return;
        if (top!=self && !([top isKindOfClass:SFTailnetDestination.class] &&
                           [(SFTailnetDestination *)top canReplaceLink])) return;
        if (![link[@"target"] isEqual:@"linux"] &&
            !(_media && UIDevice.currentDevice.userInterfaceIdiom==UIUserInterfaceIdiomPhone &&
              [link[@"target"] isEqual:@"windows"])) return;
    }
    SFTailnetDestination *destination=[[SFTailnetDestination alloc] initWithStyle:UITableViewStyleInsetGrouped];
    destination.media=_media;
    destination.prefill=link;
    __weak SFFleetProfiles *weak=self;
    destination.choose=^(NSDictionary *profile) {
        if (!profile) { [weak.navigationController popViewControllerAnimated:YES]; return; }
        [weak.tableView reloadData];
        [weak selectProfile:profile];
    };
    if (link) [nav setViewControllers:@[self,destination] animated:NO];
    else [nav pushViewController:destination animated:YES];
}
- (void)tableView:(UITableView *)table didSelectRowAtIndexPath:(NSIndexPath *)index {
    [table deselectRowAtIndexPath:index animated:YES];
    if (!index.section && !index.row) {
        [self showTailnet:nil];
        return;
    }
    if (!index.section) {
        if (!_profiles) { [self reload]; return; }
        UIDocumentPickerViewController *picker=[[UIDocumentPickerViewController alloc] initForOpeningContentTypes:@[UTTypeJSON] asCopy:NO];
        picker.delegate=self;
        _picker=picker;
        [self presentViewController:picker animated:YES completion:nil];
        return;
    }
    [self selectProfile:_visible[index.row]];
}
- (void)selectProfile:(NSDictionary *)profile {
    if (_choose) [self dismissViewControllerAnimated:YES completion:^{ self.choose(profile); }];
    else [self.navigationController pushViewController:SFFleetMediaController(profile) animated:YES];
}
- (BOOL)tableView:(UITableView *)table canEditRowAtIndexPath:(NSIndexPath *)index { return index.section!=0; }
- (void)tableView:(UITableView *)table commitEditingStyle:(UITableViewCellEditingStyle)style forRowAtIndexPath:(NSIndexPath *)index {
    if (style==UITableViewCellEditingStyleDelete) [self change:_visible[index.row] to:nil];
}
@end

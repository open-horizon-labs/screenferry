@interface SFTabletPicker : UITableViewController <UISearchResultsUpdating>
- (instancetype)initWithSend:(BOOL (^)(NSDictionary *))send;
- (void)applyState:(NSDictionary *)state;
+ (BOOL)validState:(NSDictionary *)state;
@end

@implementation SFTabletPicker {
    BOOL (^_send)(NSDictionary *);
    NSDictionary *_catalog;
    BOOL _pending;
    NSString *_error;
    NSMutableArray<NSDictionary *> *_sections;
    NSCache<NSString *, UIImage *> *_icons;
    UIBarButtonItem *_refresh;
}
+ (BOOL)validState:(NSDictionary *)state {
    if (![state isKindOfClass:NSDictionary.class]) return NO;
    if (state[@"error"] && ![state[@"error"] isKindOfClass:NSString.class]) return NO;
    if (!state[@"here"]) return [state[@"error"] length]>0;
    for (NSString *key in @[@"here",@"windows",@"apps"]) {
        if (![state[key] isKindOfClass:NSArray.class]) return NO;
        for (NSDictionary *row in state[key]) {
            if (![row isKindOfClass:NSDictionary.class]) return NO;
            for (NSString *field in @[@"id",@"name",@"detail"])
                if (![row[field] isKindOfClass:NSString.class]) return NO;
            if (row[@"icon"] && ![row[@"icon"] isKindOfClass:NSString.class]) return NO;
        }
    }
    return YES;
}
- (instancetype)initWithSend:(BOOL (^)(NSDictionary *))send {
    if ((self=[super initWithStyle:UITableViewStyleInsetGrouped])) {
        _send=[send copy];
        _sections=[NSMutableArray array];
        _icons=[NSCache new];
        _icons.countLimit=128;
    }
    return self;
}
- (void)viewDidLoad {
    [super viewDidLoad];
    self.title=@"Send Apps";
    self.tableView.keyboardDismissMode=UIScrollViewKeyboardDismissModeInteractive;
    self.tableView.allowsSelection=NO;
    _refresh=[[UIBarButtonItem alloc] initWithBarButtonSystemItem:UIBarButtonSystemItemRefresh target:self action:@selector(refresh)];
    _refresh.accessibilityIdentifier=@"picker.refresh";
    self.navigationItem.rightBarButtonItem=[[UIBarButtonItem alloc] initWithBarButtonSystemItem:UIBarButtonSystemItemDone target:self action:@selector(done)];
    self.navigationItem.rightBarButtonItem.accessibilityIdentifier=@"picker.done";

    UISearchController *search=[[UISearchController alloc] initWithSearchResultsController:nil];
    search.searchBar.placeholder=@"Search windows and apps";
    search.searchBar.searchTextField.accessibilityIdentifier=@"picker.search";
    search.obscuresBackgroundDuringPresentation=NO;
    search.hidesNavigationBarDuringPresentation=NO;
    search.searchResultsUpdater=self;
    self.definesPresentationContext=YES;
    self.navigationItem.searchController=search;
    self.navigationItem.hidesSearchBarWhenScrolling=NO;
    [self refresh];
}
- (void)done {
    [self.navigationController.presentingViewController dismissViewControllerAnimated:YES completion:nil];
}
- (void)refresh { [self request:@{@"op":@"list"}]; }
- (void)request:(NSDictionary *)request {
    if (_pending) return;
    _pending=YES;
    UIActivityIndicatorView *spinner=[[UIActivityIndicatorView alloc] initWithActivityIndicatorStyle:UIActivityIndicatorViewStyleMedium];
    spinner.isAccessibilityElement=YES;
    spinner.accessibilityLabel=@"Updating windows and apps";
    [spinner startAnimating];
    self.navigationItem.leftBarButtonItem=[[UIBarButtonItem alloc] initWithCustomView:spinner];
    if (!_catalog || _error.length) {
        _error=nil;
        [self reloadRows];
    } else {
        for (UITableViewCell *cell in self.tableView.visibleCells)
            ((UIButton *)cell.accessoryView).enabled=NO;
    }
    if (!_send(request)) [self applyState:@{@"error":@"Couldn’t reach the computer. Refresh to try again."}];
}
- (void)applyState:(NSDictionary *)state {
    _pending=NO;
    _error=state[@"error"];
    if (state[@"here"]) _catalog=state;
    self.navigationItem.leftBarButtonItem=_refresh;
    [self reloadRows];
    if (_error.length) {
        [self.tableView scrollToRowAtIndexPath:[NSIndexPath indexPathForRow:0 inSection:0] atScrollPosition:UITableViewScrollPositionTop animated:NO];
        UIAccessibilityPostNotification(UIAccessibilityAnnouncementNotification,_error);
    }
}
- (void)updateSearchResultsForSearchController:(UISearchController *)searchController { [self reloadRows]; }
- (void)reloadRows {
    NSString *query=[self.navigationItem.searchController.searchBar.text stringByTrimmingCharactersInSet:NSCharacterSet.whitespaceAndNewlineCharacterSet];
    NSPredicate *match=query.length ? [NSPredicate predicateWithBlock:^BOOL(NSDictionary *row, NSDictionary *bindings) {
        return [row[@"name"] localizedStandardContainsString:query] || [row[@"detail"] localizedStandardContainsString:query];
    }] : nil;
    [_sections removeAllObjects];
    if (_error.length) [_sections addObject:@{@"message":_error,@"action":@"Refresh",@"op":@"list"}];
    [self addRows:_catalog[@"here"] matching:match title:@"On This iPad" action:@"Put Away" op:@"put"];
    [self addRows:_catalog[@"windows"] matching:match title:@"Available Windows" action:@"Bring Here" op:@"bring"];
    [self addRows:_catalog[@"apps"] matching:match title:@"New Window" action:@"Open" op:@"launch"];
    if (!_sections.count) {
        NSString *message=!_catalog ? @"Loading windows and apps…" : match ? @"No matches. Try another name or window title." : @"No windows or apps available. Refresh to check again.";
        [_sections addObject:@{@"message":message}];
    }
    [self.tableView reloadData];
}
- (void)addRows:(NSArray *)rows matching:(NSPredicate *)match title:(NSString *)title action:(NSString *)action op:(NSString *)op {
    if (match) rows=[rows filteredArrayUsingPredicate:match];
    if (rows.count) [_sections addObject:@{@"rows":rows,@"title":title,@"action":action,@"op":op}];
}
- (NSInteger)numberOfSectionsInTableView:(UITableView *)tableView { return _sections.count; }
- (NSInteger)tableView:(UITableView *)tableView numberOfRowsInSection:(NSInteger)section {
    return _sections[section][@"message"] ? 1 : [_sections[section][@"rows"] count];
}
- (NSString *)tableView:(UITableView *)tableView titleForHeaderInSection:(NSInteger)section { return _sections[section][@"title"]; }
- (UIImage *)icon:(NSString *)encoded {
    if (encoded.length) {
        UIImage *icon=[_icons objectForKey:encoded];
        if (!icon) {
            NSData *data=[[NSData alloc] initWithBase64EncodedString:encoded options:0];
            if (data) icon=[UIImage imageWithData:data];
            if (icon) [_icons setObject:icon forKey:encoded];
        }
        if (icon) return icon;
    }
    return [UIImage systemImageNamed:@"app"];
}
- (UITableViewCell *)tableView:(UITableView *)tableView cellForRowAtIndexPath:(NSIndexPath *)path {
    UITableViewCell *cell=[tableView dequeueReusableCellWithIdentifier:@"app"];
    if (!cell) cell=[[UITableViewCell alloc] initWithStyle:UITableViewCellStyleDefault reuseIdentifier:@"app"];
    NSDictionary *group=_sections[path.section], *row=group[@"rows"][path.row];
    UIListContentConfiguration *content=[UIListContentConfiguration subtitleCellConfiguration];
    content.text=row[@"name"] ?: group[@"message"];
    content.secondaryText=row[@"detail"];
    content.textProperties.numberOfLines=0;
    content.secondaryTextProperties.numberOfLines=0;
    if (row) {
        content.image=[self icon:row[@"icon"]];
        content.imageProperties.maximumSize=CGSizeMake(32,32);
        content.imageProperties.reservedLayoutSize=CGSizeMake(32,32);
    }
    cell.contentConfiguration=content;
    cell.isAccessibilityElement=NO;
    cell.contentView.isAccessibilityElement=YES;
    cell.contentView.accessibilityTraits=UIAccessibilityTraitStaticText;
    cell.contentView.accessibilityLabel=content.text;
    cell.contentView.accessibilityValue=content.secondaryText;
    cell.accessoryView=nil;
    if (group[@"action"]) {
        // Bind to the displayed ID, never to a title or a position in filtered results.
        NSString *op=group[@"op"], *key=row[@"id"];
        NSDictionary *request=row ? @{@"op":op,@"id":key} : @{@"op":op};
        __weak SFTabletPicker *picker=self;
        UIAction *action=[UIAction actionWithTitle:group[@"action"] image:nil identifier:nil handler:^(UIAction *unused){
            [picker request:request];
        }];
        UIButton *button=[UIButton buttonWithType:UIButtonTypeSystem primaryAction:action];
        button.accessibilityIdentifier=row ? [NSString stringWithFormat:@"picker.%@.%@",op,key] : @"picker.retry";
        if (row) button.accessibilityValue=content.secondaryText.length ?
            [NSString stringWithFormat:@"%@, %@",content.text,content.secondaryText] : content.text;
        button.enabled=!_pending;
        button.pointerInteractionEnabled=YES;
        [button sizeToFit];
        button.frame=CGRectMake(0,0,MAX(44,button.bounds.size.width),MAX(44,button.bounds.size.height));
        cell.accessoryView=button;
    }
    return cell;
}
@end

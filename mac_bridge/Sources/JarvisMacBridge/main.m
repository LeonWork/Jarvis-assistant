#import <Cocoa/Cocoa.h>
#import <ApplicationServices/ApplicationServices.h>
#import <CoreGraphics/CoreGraphics.h>
#import <Carbon/Carbon.h>
#import <Security/Security.h>
#import <arpa/inet.h>
#import <netinet/in.h>
#import <sys/socket.h>
#import <sys/stat.h>
#import <unistd.h>

static const uint16_t kBridgePort = 18790;
static NSString *const kBridgeVersion = @"0.2.0";

// Context-drop hotkeys (Item 21). Carbon RegisterEventHotKey needs no TCC grant,
// unlike a CGEventTap or an NSEvent global monitor. Plain ⌃C is SIGINT in every
// terminal, so the context gesture is ⌃⇧C; ⌃⇧S mirrors it for screenshots.
// Verified against com.apple.symbolichotkeys: no enabled system hotkey uses
// keycode 8 (C) or 1 (S), and no Ctrl+Shift combination is bound at all.
static const OSType kHotKeySignature = 'jrvs';
enum { kHotKeyContextID = 1, kHotKeyScreenshotID = 2 };

@interface JarvisBridge : NSObject <NSApplicationDelegate>
@property(nonatomic) NSString *token;
@property(nonatomic) NSMutableDictionary<NSString *, id> *handles;
@property(nonatomic) NSLock *handleLock;
@property(nonatomic) NSStatusItem *statusItem;
@property(nonatomic) int serverFD;
@property(nonatomic) EventHotKeyRef contextHotKey;
@property(nonatomic) EventHotKeyRef screenshotHotKey;
- (NSDictionary *)dropContext;
- (NSDictionary *)dropScreenshot;
@end

@implementation JarvisBridge

- (BOOL)applicationShouldTerminateAfterLastWindowClosed:(NSApplication *)sender { return NO; }

- (void)applicationDidFinishLaunching:(NSNotification *)notification {
    self.handles = [NSMutableDictionary dictionary];
    self.handleLock = [[NSLock alloc] init];
    NSError *error = nil;
    self.token = [self loadOrCreateToken:&error];
    if (!self.token) {
        [NSApp presentError:error];
        [NSApp terminate:nil];
        return;
    }
    [self configureMenu];
    [self registerHotKeys];
    dispatch_async(dispatch_get_global_queue(QOS_CLASS_USER_INITIATED, 0), ^{
        [self runServer];
    });
}

- (void)applicationWillTerminate:(NSNotification *)notification {
    if (self.serverFD > 0) close(self.serverFD);
    if (self.contextHotKey) UnregisterEventHotKey(self.contextHotKey);
    if (self.screenshotHotKey) UnregisterEventHotKey(self.screenshotHotKey);
}

- (void)configureMenu {
    self.statusItem = [[NSStatusBar systemStatusBar] statusItemWithLength:NSSquareStatusItemLength];
    self.statusItem.button.title = @"J";
    NSMenu *menu = [[NSMenu alloc] init];
    [menu addItemWithTitle:[NSString stringWithFormat:@"Jarvis Mac Bridge %@", kBridgeVersion]
                    action:nil keyEquivalent:@""];
    [menu addItem:[NSMenuItem separatorItem]];
    NSMenuItem *drop = [menu addItemWithTitle:@"Drop Context  (⌃⇧C)"
                                       action:@selector(dropContextFromMenu:) keyEquivalent:@""];
    drop.target = self;
    NSMenuItem *shot = [menu addItemWithTitle:@"Drop Screenshot  (⌃⇧S)"
                                       action:@selector(dropScreenshotFromMenu:) keyEquivalent:@""];
    shot.target = self;
    [menu addItem:[NSMenuItem separatorItem]];
    [menu addItemWithTitle:@"Request Mac Permissions" action:@selector(requestPermissions:)
             keyEquivalent:@""];
    [menu addItem:[NSMenuItem separatorItem]];
    [menu addItemWithTitle:@"Quit" action:@selector(terminate:) keyEquivalent:@"q"];
    self.statusItem.menu = menu;
}

#pragma mark - Carbon hotkeys

static OSStatus JarvisHotKeyHandler(EventHandlerCallRef next, EventRef event, void *userData) {
    EventHotKeyID identifier;
    if (GetEventParameter(event, kEventParamDirectObject, typeEventHotKeyID, NULL,
                          sizeof(identifier), NULL, &identifier) != noErr) return eventNotHandledErr;
    JarvisBridge *bridge = (__bridge JarvisBridge *)userData;
    // The capture chain blocks (a synthetic ⌘C waits on the target app's copy).
    // Never do that on the main thread: the handler must return promptly or the
    // keystroke stalls the whole event target.
    dispatch_async(dispatch_get_global_queue(QOS_CLASS_USER_INITIATED, 0), ^{
        if (identifier.id == kHotKeyContextID) [bridge dropContext];
        else if (identifier.id == kHotKeyScreenshotID) [bridge dropScreenshot];
    });
    return noErr;
}

- (void)registerHotKeys {
    EventTypeSpec spec = {kEventClassKeyboard, kEventHotKeyPressed};
    InstallEventHandler(GetApplicationEventTarget(), &JarvisHotKeyHandler, 1, &spec,
                        (__bridge void *)self, NULL);
    EventHotKeyID contextID = {kHotKeySignature, kHotKeyContextID};
    EventHotKeyID shotID = {kHotKeySignature, kHotKeyScreenshotID};
    OSStatus a = RegisterEventHotKey(kVK_ANSI_C, controlKey | shiftKey, contextID,
                                     GetApplicationEventTarget(), 0, &_contextHotKey);
    OSStatus b = RegisterEventHotKey(kVK_ANSI_S, controlKey | shiftKey, shotID,
                                     GetApplicationEventTarget(), 0, &_screenshotHotKey);
    NSLog(@"Jarvis Mac Bridge hotkeys: ctrl-shift-C=%d ctrl-shift-S=%d (0 = registered)",
          (int)a, (int)b);
}

- (void)dropContextFromMenu:(id)sender {
    dispatch_async(dispatch_get_global_queue(QOS_CLASS_USER_INITIATED, 0), ^{ [self dropContext]; });
}

- (void)dropScreenshotFromMenu:(id)sender {
    dispatch_async(dispatch_get_global_queue(QOS_CLASS_USER_INITIATED, 0), ^{ [self dropScreenshot]; });
}

- (void)requestPermissions:(id)sender {
    NSDictionary *options = @{(__bridge NSString *)kAXTrustedCheckOptionPrompt: @YES};
    AXIsProcessTrustedWithOptions((__bridge CFDictionaryRef)options);
    CGRequestScreenCaptureAccess();
}

- (NSString *)loadOrCreateToken:(NSError **)error {
    NSString *dir = [NSHomeDirectory() stringByAppendingPathComponent:@"Library/Application Support/Jarvis"];
    if (![[NSFileManager defaultManager] createDirectoryAtPath:dir withIntermediateDirectories:YES
                                                    attributes:@{NSFilePosixPermissions: @0700} error:error]) return nil;
    NSString *path = [dir stringByAppendingPathComponent:@"bridge.token"];
    NSString *existing = [NSString stringWithContentsOfFile:path encoding:NSUTF8StringEncoding error:nil];
    existing = [existing stringByTrimmingCharactersInSet:[NSCharacterSet whitespaceAndNewlineCharacterSet]];
    if (existing.length >= 32) return existing;
    uint8_t bytes[32];
    if (SecRandomCopyBytes(kSecRandomDefault, sizeof(bytes), bytes) != errSecSuccess) {
        if (error) *error = [NSError errorWithDomain:@"JarvisMacBridge" code:1
                                            userInfo:@{NSLocalizedDescriptionKey: @"Could not create RPC token"}];
        return nil;
    }
    NSString *token = [[NSData dataWithBytes:bytes length:sizeof(bytes)] base64EncodedStringWithOptions:0];
    if (![token writeToFile:path atomically:YES encoding:NSUTF8StringEncoding error:error]) return nil;
    chmod(path.fileSystemRepresentation, 0600);
    return token;
}

- (void)runServer {
    self.serverFD = socket(AF_INET, SOCK_STREAM, 0);
    int yes = 1;
    setsockopt(self.serverFD, SOL_SOCKET, SO_REUSEADDR, &yes, sizeof(yes));
    struct sockaddr_in address = {0};
    address.sin_len = sizeof(address);
    address.sin_family = AF_INET;
    address.sin_port = htons(kBridgePort);
    address.sin_addr.s_addr = htonl(INADDR_LOOPBACK);
    if (bind(self.serverFD, (struct sockaddr *)&address, sizeof(address)) != 0 ||
        listen(self.serverFD, 16) != 0) {
        NSLog(@"Jarvis Mac Bridge could not bind 127.0.0.1:%d", kBridgePort);
        return;
    }
    NSLog(@"Jarvis Mac Bridge %@ listening on 127.0.0.1:%d", kBridgeVersion, kBridgePort);
    while (self.serverFD > 0) {
        int client = accept(self.serverFD, NULL, NULL);
        if (client < 0) continue;
        dispatch_async(dispatch_get_global_queue(QOS_CLASS_USER_INITIATED, 0), ^{
            [self handleClient:client];
        });
    }
}

- (void)handleClient:(int)client {
    @autoreleasepool {
        NSMutableData *data = [NSMutableData data];
        uint8_t buffer[8192];
        ssize_t count;
        while ((count = recv(client, buffer, sizeof(buffer), 0)) > 0 && data.length < 1048576) {
            [data appendBytes:buffer length:(NSUInteger)count];
            if (memchr(buffer, '\n', (size_t)count)) break;
        }
        NSDictionary *request = [NSJSONSerialization JSONObjectWithData:data options:0 error:nil];
        NSDictionary *response = [self route:[request isKindOfClass:NSDictionary.class] ? request : @{}];
        NSMutableData *out = [[NSJSONSerialization dataWithJSONObject:response options:0 error:nil] mutableCopy];
        uint8_t newline = '\n'; [out appendBytes:&newline length:1];
        send(client, out.bytes, out.length, 0);
        close(client);
    }
}

- (NSDictionary *)ok:(id)result request:(NSDictionary *)request {
    return @{@"id": request[@"id"] ?: NSUUID.UUID.UUIDString, @"ok": @YES, @"result": result ?: @{}};
}

- (NSDictionary *)fail:(NSString *)message request:(NSDictionary *)request {
    return @{@"id": request[@"id"] ?: NSUUID.UUID.UUIDString, @"ok": @NO, @"error": message ?: @"error"};
}

- (NSDictionary *)route:(NSDictionary *)request {
    if (![request[@"token"] isEqualToString:self.token]) return [self fail:@"unauthorized" request:request];
    NSString *method = request[@"method"];
    NSDictionary *params = [request[@"params"] isKindOfClass:NSDictionary.class] ? request[@"params"] : @{};
    if ([method isEqualToString:@"ping"])
        return [self ok:@{@"version": kBridgeVersion, @"pid": @(NSProcessInfo.processInfo.processIdentifier)} request:request];
    if ([method isEqualToString:@"capabilities"])
        return [self ok:[self capabilities] request:request];
    if ([method isEqualToString:@"frontmost_app"]) {
        NSRunningApplication *app = NSWorkspace.sharedWorkspace.frontmostApplication;
        return [self ok:@{@"name": app.localizedName ?: @"", @"bundle_id": app.bundleIdentifier ?: @"",
                          @"pid": @(app.processIdentifier)} request:request];
    }
    if ([method isEqualToString:@"permissions.request"]) {
        dispatch_async(dispatch_get_main_queue(), ^{ [self requestPermissions:nil]; });
        return [self ok:[self capabilities] request:request];
    }
    if ([method isEqualToString:@"app.open"])
        return [self run:@[@"-a", params[@"name"] ?: @""] executable:@"/usr/bin/open" request:request];
    if ([method isEqualToString:@"screen.capture"]) return [self capture:request];
    if ([method isEqualToString:@"input.click"]) return [self click:params request:request];
    if ([method isEqualToString:@"input.type"]) return [self typeText:params request:request];
    if ([method isEqualToString:@"ui.snapshot"]) return [self snapshot:params request:request];
    if ([method isEqualToString:@"ui.perform"]) return [self perform:params request:request];
    // Same code path the hotkeys take, exposed so the capture chain can be tested
    // and driven without synthesising a keystroke.
    if ([method isEqualToString:@"context.drop"]) {
        NSString *kind = params[@"kind"] ?: @"selection";
        NSDictionary *result = [kind isEqualToString:@"screenshot"]
            ? [self dropScreenshot]
            : [self dropContextSkippingAX:[params[@"skip_ax"] boolValue]];
        if (![result[@"ok"] boolValue]) return [self fail:result[@"error"] request:request];
        NSMutableDictionary *payload = [result[@"drop"] mutableCopy];
        payload[@"path"] = result[@"path"];
        return [self ok:payload request:request];
    }
    return [self fail:[NSString stringWithFormat:@"unknown method: %@", method ?: @""] request:request];
}

- (NSDictionary *)capabilities {
    return @{@"version": kBridgeVersion, @"bundle_id": NSBundle.mainBundle.bundleIdentifier ?: @"com.jarvis.macbridge",
             @"accessibility": @(AXIsProcessTrusted()), @"screen_capture": @(CGPreflightScreenCaptureAccess()),
             @"input_control": @(AXIsProcessTrusted()), @"port": @(kBridgePort)};
}

- (NSDictionary *)run:(NSArray<NSString *> *)arguments executable:(NSString *)executable request:(NSDictionary *)request {
    NSTask *task = [[NSTask alloc] init]; task.executableURL = [NSURL fileURLWithPath:executable]; task.arguments = arguments;
    NSError *error = nil;
    if (![task launchAndReturnError:&error]) return [self fail:error.localizedDescription request:request];
    [task waitUntilExit];
    return task.terminationStatus == 0 ? [self ok:@{@"completed": @YES} request:request]
                                       : [self fail:@"native command failed" request:request];
}

- (NSDictionary *)capture:(NSDictionary *)request {
    NSString *dir = [NSHomeDirectory() stringByAppendingPathComponent:@"Library/Caches/Jarvis/Bridge"];
    [[NSFileManager defaultManager] createDirectoryAtPath:dir withIntermediateDirectories:YES attributes:nil error:nil];
    NSString *path = [dir stringByAppendingPathComponent:[NSString stringWithFormat:@"screen-%lld.png", (long long)(NSDate.date.timeIntervalSince1970 * 1000)]];
    NSDictionary *response = [self run:@[@"-x", @"-C", path] executable:@"/usr/sbin/screencapture" request:request];
    return [response[@"ok"] boolValue] ? [self ok:@{@"path": path} request:request] : response;
}

- (NSDictionary *)click:(NSDictionary *)params request:(NSDictionary *)request {
    CGPoint point = CGPointMake([params[@"x"] doubleValue], [params[@"y"] doubleValue]);
    BOOL right = [params[@"button"] isEqualToString:@"right"];
    CGMouseButton button = right ? kCGMouseButtonRight : kCGMouseButtonLeft;
    CGEventRef down = CGEventCreateMouseEvent(NULL, right ? kCGEventRightMouseDown : kCGEventLeftMouseDown, point, button);
    CGEventRef up = CGEventCreateMouseEvent(NULL, right ? kCGEventRightMouseUp : kCGEventLeftMouseUp, point, button);
    if (!down || !up) return [self fail:@"could not create mouse event" request:request];
    CGEventPost(kCGHIDEventTap, down); CGEventPost(kCGHIDEventTap, up); CFRelease(down); CFRelease(up);
    return [self ok:@{@"clicked": @YES, @"x": @(point.x), @"y": @(point.y)} request:request];
}

- (NSDictionary *)typeText:(NSDictionary *)params request:(NSDictionary *)request {
    NSString *text = params[@"text"] ?: @"";
    CGEventRef down = CGEventCreateKeyboardEvent(NULL, 0, true), up = CGEventCreateKeyboardEvent(NULL, 0, false);
    if (!down || !up) return [self fail:@"could not create keyboard event" request:request];
    NSUInteger length = text.length; UniChar *chars = calloc(MAX(length, 1), sizeof(UniChar));
    [text getCharacters:chars range:NSMakeRange(0, length)];
    CGEventKeyboardSetUnicodeString(down, length, chars); CGEventKeyboardSetUnicodeString(up, length, chars);
    CGEventPost(kCGHIDEventTap, down); CGEventPost(kCGHIDEventTap, up);
    free(chars); CFRelease(down); CFRelease(up);
    return [self ok:@{@"typed": @YES, @"characters": @(text.length)} request:request];
}

- (NSRunningApplication *)applicationNamed:(NSString *)name {
    if (!name.length) return NSWorkspace.sharedWorkspace.frontmostApplication;
    NSString *needle = name.lowercaseString;
    for (NSRunningApplication *app in NSWorkspace.sharedWorkspace.runningApplications)
        if ([app.localizedName.lowercaseString isEqualToString:needle] ||
            [app.bundleIdentifier.lowercaseString isEqualToString:needle] ||
            [app.localizedName.lowercaseString containsString:needle]) return app;
    return nil;
}

- (id)attribute:(AXUIElementRef)element name:(CFStringRef)name {
    CFTypeRef value = NULL;
    if (AXUIElementCopyAttributeValue(element, name, &value) != kAXErrorSuccess || !value) return nil;
    return CFBridgingRelease(value);
}

- (NSDictionary *)snapshot:(NSDictionary *)params request:(NSDictionary *)request {
    if (!AXIsProcessTrusted()) return [self fail:@"Accessibility permission is not granted" request:request];
    NSRunningApplication *app = [self applicationNamed:params[@"app"]];
    if (!app) return [self fail:@"application is not running" request:request];
    NSInteger maxNodes = MIN(MAX([params[@"max_nodes"] integerValue] ?: 500, 1), 2000);
    AXUIElementRef root = AXUIElementCreateApplication(app.processIdentifier);
    NSMutableArray *queue = [NSMutableArray arrayWithObject:@{ @"element": (__bridge id)root }];
    NSMutableArray *nodes = [NSMutableArray array];
    [self.handleLock lock]; [self.handles removeAllObjects]; [self.handleLock unlock];
    while (queue.count && nodes.count < maxNodes) {
        NSDictionary *entry = queue.firstObject; [queue removeObjectAtIndex:0];
        AXUIElementRef element = (__bridge AXUIElementRef)entry[@"element"];
        NSString *handle = NSUUID.UUID.UUIDString.lowercaseString;
        [self.handleLock lock]; self.handles[handle] = (__bridge id)element; [self.handleLock unlock];
        NSMutableDictionary *node = [@{@"handle": handle} mutableCopy];
        if (entry[@"parent"]) node[@"parent"] = entry[@"parent"];
        NSDictionary *attrs = @{@"role": (__bridge NSString *)kAXRoleAttribute,
                                @"title": (__bridge NSString *)kAXTitleAttribute,
                                @"label": (__bridge NSString *)kAXDescriptionAttribute,
                                @"identifier": (__bridge NSString *)kAXIdentifierAttribute};
        [attrs enumerateKeysAndObjectsUsingBlock:^(NSString *key, NSString *attr, BOOL *stop) {
            id value = [self attribute:element name:(__bridge CFStringRef)attr];
            if ([value isKindOfClass:NSString.class] && [value length]) node[key] = value;
        }];
        id value = [self attribute:element name:kAXValueAttribute];
        if ([value isKindOfClass:NSString.class]) node[@"value"] = [value length] > 500 ? [value substringToIndex:500] : value;
        else if ([value isKindOfClass:NSNumber.class]) node[@"value"] = value;
        CFArrayRef actions = NULL;
        if (AXUIElementCopyActionNames(element, &actions) == kAXErrorSuccess && actions) node[@"actions"] = CFBridgingRelease(actions);
        [nodes addObject:node];
        NSArray *children = [self attribute:element name:kAXChildrenAttribute];
        if ([children isKindOfClass:NSArray.class])
            for (id child in [children subarrayWithRange:NSMakeRange(0, MIN(children.count, 250))])
                [queue addObject:@{@"element": child, @"parent": handle}];
    }
    CFRelease(root);
    return [self ok:@{@"app": app.localizedName ?: @"", @"bundle_id": app.bundleIdentifier ?: @"",
                      @"pid": @(app.processIdentifier), @"nodes": nodes, @"truncated": @(queue.count > 0)} request:request];
}

- (NSDictionary *)perform:(NSDictionary *)params request:(NSDictionary *)request {
    NSString *handle = params[@"handle"] ?: @"", *action = [params[@"action"] lowercaseString] ?: @"press";
    [self.handleLock lock]; id stored = self.handles[handle]; [self.handleLock unlock];
    if (!stored) return [self fail:@"unknown or expired UI handle" request:request];
    AXUIElementRef element = (__bridge AXUIElementRef)stored;
    AXError result;
    if ([action isEqualToString:@"set_value"] || [action isEqualToString:@"type"])
        result = AXUIElementSetAttributeValue(element, kAXValueAttribute, (__bridge CFTypeRef)(params[@"value"] ?: @""));
    else if ([action isEqualToString:@"focus"])
        result = AXUIElementSetAttributeValue(element, kAXFocusedAttribute, kCFBooleanTrue);
    else {
        CFStringRef name = [action isEqualToString:@"open"] ? CFSTR("AXOpen") :
                           [action isEqualToString:@"confirm"] ? kAXConfirmAction : kAXPressAction;
        result = AXUIElementPerformAction(element, name);
    }
    return result == kAXErrorSuccess ? [self ok:@{@"performed": @YES, @"handle": handle, @"action": action} request:request]
                                     : [self fail:[NSString stringWithFormat:@"Accessibility action failed: %d", result] request:request];
}

#pragma mark - Context drops (Item 21)

// Selection capture is a three-stage chain, not one API call. AX is free and has
// no side effects but is sparse outside native apps (Item 17 measured Chrome as
// four unlabelled AXGroups), so it cannot be the only mechanism. The synthetic ⌘C
// fallback works everywhere because it uses the app's OWN copy implementation —
// at the cost of clobbering the user's clipboard, which is why it is saved and
// restored around the copy.

- (NSString *)selectedTextViaAX:(pid_t)pid {
    if (!AXIsProcessTrusted()) return nil;
    AXUIElementRef app = AXUIElementCreateApplication(pid);
    if (!app) return nil;
    NSString *text = nil;
    CFTypeRef focused = NULL;
    if (AXUIElementCopyAttributeValue(app, kAXFocusedUIElementAttribute, &focused) == kAXErrorSuccess && focused) {
        CFTypeRef selection = NULL;
        if (AXUIElementCopyAttributeValue((AXUIElementRef)focused, kAXSelectedTextAttribute,
                                          &selection) == kAXErrorSuccess && selection) {
            if (CFGetTypeID(selection) == CFStringGetTypeID())
                text = [(__bridge NSString *)selection copy];
            CFRelease(selection);
        }
        CFRelease(focused);
    }
    CFRelease(app);
    return text.length ? text : nil;
}

/// Full snapshot of every pasteboard item and type, so restore is lossless for
/// non-text clipboards (images, file refs) rather than just the string flavour.
- (NSArray<NSDictionary *> *)snapshotPasteboard {
    NSMutableArray *snapshot = [NSMutableArray array];
    for (NSPasteboardItem *item in NSPasteboard.generalPasteboard.pasteboardItems) {
        NSMutableDictionary *entry = [NSMutableDictionary dictionary];
        for (NSPasteboardType type in item.types) {
            NSData *data = [item dataForType:type];
            if (data) entry[type] = data;
        }
        if (entry.count) [snapshot addObject:entry];
    }
    return snapshot;
}

- (void)restorePasteboard:(NSArray<NSDictionary *> *)snapshot {
    NSPasteboard *board = NSPasteboard.generalPasteboard;
    [board clearContents];
    if (!snapshot.count) return;
    NSMutableArray<NSPasteboardItem *> *items = [NSMutableArray array];
    for (NSDictionary *entry in snapshot) {
        NSPasteboardItem *item = [[NSPasteboardItem alloc] init];
        [entry enumerateKeysAndObjectsUsingBlock:^(NSPasteboardType type, NSData *data, BOOL *stop) {
            [item setData:data forType:type];
        }];
        [items addObject:item];
    }
    [board writeObjects:items];
}

- (NSString *)selectedTextViaSyntheticCopy {
    NSPasteboard *board = NSPasteboard.generalPasteboard;
    NSArray<NSDictionary *> *saved = [self snapshotPasteboard];
    NSInteger before = board.changeCount;

    CGEventSourceRef source = CGEventSourceCreate(kCGEventSourceStateHIDSystemState);
    CGEventRef down = CGEventCreateKeyboardEvent(source, (CGKeyCode)kVK_ANSI_C, true);
    CGEventRef up = CGEventCreateKeyboardEvent(source, (CGKeyCode)kVK_ANSI_C, false);
    if (!down || !up) {
        if (down) CFRelease(down);
        if (up) CFRelease(up);
        if (source) CFRelease(source);
        return nil;
    }
    CGEventSetFlags(down, kCGEventFlagMaskCommand);
    CGEventSetFlags(up, kCGEventFlagMaskCommand);
    CGEventPost(kCGHIDEventTap, down);
    CGEventPost(kCGHIDEventTap, up);
    CFRelease(down); CFRelease(up);
    if (source) CFRelease(source);

    // Don't trust a fixed settle delay — Item 17 found a synthetic event's effects
    // are not instantaneous and vary by app. Poll changeCount instead, so a fast
    // app returns immediately and a slow one still gets its full budget.
    NSString *text = nil;
    for (int attempt = 0; attempt < 40; attempt++) {  // up to ~1.0s
        usleep(25000);
        if (board.changeCount != before) {
            text = [board stringForType:NSPasteboardTypeString];
            break;
        }
    }
    [self restorePasteboard:saved];
    return text.length ? text : nil;
}

- (NSString *)dropsDirectory {
    NSString *dir = [NSHomeDirectory()
        stringByAppendingPathComponent:@"Library/Application Support/Jarvis/context_drops"];
    [[NSFileManager defaultManager] createDirectoryAtPath:dir withIntermediateDirectories:YES
                                              attributes:@{NSFilePosixPermissions: @0700} error:nil];
    return dir;
}

/// Write one drop to the queue. Deliberately a FILE QUEUE, not an HTTP POST: the
/// bridge has no outbound client, a queue needs no port/token/CORS, and — the real
/// reason — a drop taken while the Python backend is restarting is still there
/// when it comes back. Written to .tmp then renamed so a watcher polling the
/// directory can never observe a half-written JSON object.
- (NSDictionary *)writeDrop:(NSDictionary *)payload {
    NSString *identifier = NSUUID.UUID.UUIDString.lowercaseString;
    NSMutableDictionary *drop = [payload mutableCopy];
    drop[@"id"] = identifier;
    drop[@"created_at"] = @(NSDate.date.timeIntervalSince1970);
    drop[@"source"] = @"mac_bridge_hotkey";

    NSError *error = nil;
    NSData *data = [NSJSONSerialization dataWithJSONObject:drop options:0 error:&error];
    if (!data) return @{@"ok": @NO, @"error": error.localizedDescription ?: @"could not encode drop"};

    NSString *name = [NSString stringWithFormat:@"%013lld-%@.json",
                      (long long)(NSDate.date.timeIntervalSince1970 * 1000), identifier];
    NSString *final = [[self dropsDirectory] stringByAppendingPathComponent:name];
    NSString *staged = [final stringByAppendingPathExtension:@"tmp"];
    if (![data writeToFile:staged atomically:YES]) return @{@"ok": @NO, @"error": @"could not stage drop"};
    chmod(staged.fileSystemRepresentation, 0600);
    if (rename(staged.fileSystemRepresentation, final.fileSystemRepresentation) != 0) {
        unlink(staged.fileSystemRepresentation);
        return @{@"ok": @NO, @"error": @"could not commit drop"};
    }
    NSLog(@"Jarvis Mac Bridge queued %@ drop: %@", drop[@"kind"], name);
    [self flashStatusItem];
    return @{@"ok": @YES, @"path": final, @"drop": drop};
}

/// Cheap visible acknowledgement that a gesture registered, so the user isn't
/// waiting on the backend's poll to learn whether the hotkey fired at all.
- (void)flashStatusItem {
    dispatch_async(dispatch_get_main_queue(), ^{
        self.statusItem.button.title = @"◆";
        dispatch_after(dispatch_time(DISPATCH_TIME_NOW, (int64_t)(0.9 * NSEC_PER_SEC)),
                       dispatch_get_main_queue(), ^{ self.statusItem.button.title = @"J"; });
    });
}

- (NSDictionary *)frontmostDescriptor {
    NSRunningApplication *app = NSWorkspace.sharedWorkspace.frontmostApplication;
    return @{@"name": app.localizedName ?: @"", @"bundle_id": app.bundleIdentifier ?: @"",
             @"pid": @(app.processIdentifier)};
}

- (NSDictionary *)dropContext { return [self dropContextSkippingAX:NO]; }

/// ``skipAX`` exists only so the synthetic-⌘C tier can be exercised deterministically
/// from the RPC surface. The hotkeys always pass NO — in real use AX is tried first
/// because it is free and has no side effects. Without this the fallback would only
/// ever run on apps that happen to have poor AX, i.e. it would ship untested.
- (NSDictionary *)dropContextSkippingAX:(BOOL)skipAX {
    NSDictionary *front = [self frontmostDescriptor];
    NSMutableDictionary *payload = [@{@"app": front} mutableCopy];

    // Finder is a different gesture, not a different app: ⌘C there copies file
    // references, not text, so the text chain is meaningless. Mark it for the
    // Python side to resolve — Jarvis's interpreter already holds Automation→Finder
    // and the bridge does not, so asking here would cost a new TCC prompt.
    if ([front[@"bundle_id"] isEqualToString:@"com.apple.finder"]) {
        payload[@"kind"] = @"finder_selection";
        payload[@"needs_finder_selection"] = @YES;
        return [self writeDrop:payload];
    }

    payload[@"kind"] = @"selection";
    NSString *text = skipAX ? nil : [self selectedTextViaAX:[front[@"pid"] intValue]];
    NSString *method = @"ax";
    if (!text.length) {
        text = [self selectedTextViaSyntheticCopy];
        method = text.length ? @"synthetic_copy" : @"none";
    }
    payload[@"capture_method"] = method;
    if (text.length) payload[@"text"] = text;
    else payload[@"error"] = @"no selected text found";
    return [self writeDrop:payload];
}

- (NSDictionary *)dropScreenshot {
    NSString *dir = [NSHomeDirectory() stringByAppendingPathComponent:@"Library/Caches/Jarvis/Bridge"];
    [[NSFileManager defaultManager] createDirectoryAtPath:dir withIntermediateDirectories:YES
                                              attributes:nil error:nil];
    NSString *path = [dir stringByAppendingPathComponent:
        [NSString stringWithFormat:@"drop-%lld.png", (long long)(NSDate.date.timeIntervalSince1970 * 1000)]];
    NSTask *task = [[NSTask alloc] init];
    task.executableURL = [NSURL fileURLWithPath:@"/usr/sbin/screencapture"];
    task.arguments = @[@"-x", @"-C", path];
    NSError *error = nil;
    if (![task launchAndReturnError:&error])
        return @{@"ok": @NO, @"error": error.localizedDescription ?: @"screencapture failed"};
    [task waitUntilExit];
    if (task.terminationStatus != 0 || ![NSFileManager.defaultManager fileExistsAtPath:path])
        return @{@"ok": @NO, @"error": @"screencapture failed (Screen Recording permission?)"};
    return [self writeDrop:@{@"kind": @"screenshot", @"app": [self frontmostDescriptor],
                             @"image_path": path}];
}
@end

int main(int argc, const char *argv[]) {
    @autoreleasepool {
        NSApplication *app = NSApplication.sharedApplication;
        JarvisBridge *delegate = [[JarvisBridge alloc] init];
        app.delegate = delegate;
        [app setActivationPolicy:NSApplicationActivationPolicyAccessory];
        [app run];
    }
    return 0;
}

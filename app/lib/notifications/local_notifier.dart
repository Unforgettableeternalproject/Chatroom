import 'dart:io';

import 'package:flutter/foundation.dart';
import 'package:flutter_local_notifications/flutter_local_notifications.dart';
import 'package:logging/logging.dart';

import '../l10n/l10n.dart';
import 'notification_center.dart';
import 'notification_sound.dart';

final _log = Logger('notifier');

/// OS 層通知（Windows toast／macOS 通知中心／Linux 的 freedesktop
/// 通知／Android notification）。
///
/// 點擊通知 → [onSelectRoom]（由 app 層設定成導頁到該房間）。
/// 初始化失敗不致命：app 照常運作，只是沒有系統通知（記 log）。
///
/// 系統通知一律靜音；提示音由 [sound] 在通知真的送出之後自己播。
class LocalNotifier {
  LocalNotifier._()
      : _plugin = FlutterLocalNotificationsPlugin(),
        _throttle = NotificationSoundThrottle();

  /// 測試用：換掉外掛、音效與時鐘。
  @visibleForTesting
  LocalNotifier.forTest({
    required FlutterLocalNotificationsPlugin plugin,
    this.sound,
    DateTime Function()? clock,
  })  : _plugin = plugin, // ignore: prefer_initializing_formals
        _throttle = NotificationSoundThrottle(clock: clock);

  static final LocalNotifier instance = LocalNotifier._();

  /// 提示音。app 啟動時指定；沒指定就不響。
  NotificationSound? sound;

  /// 提示音開關（設定頁「通知音效」）；app 啟動時接上設定。
  bool Function() soundEnabled = () => true;

  final NotificationSoundThrottle _throttle;

  /// 點擊通知時的處理（payload = roomId，或 `path:` 開頭的站內路徑）。
  /// app 建好 router 後指定。
  void Function(String roomId)? onSelectRoom;

  final FlutterLocalNotificationsPlugin _plugin;
  bool _ready = false;
  int _nextId = 1;

  Future<void> init() async {
    if (_ready) return;
    try {
      final settings = InitializationSettings(
        android: AndroidInitializationSettings('@mipmap/ic_launcher'),
        windows: WindowsInitializationSettings(
          appName: 'Chatroom',
          appUserModelId: 'UEP.Chatroom.App',
          guid: '7ff7b54d-fe7a-42dd-9e2c-921a9206140c',
        ),
        // macOS：初始化時向系統要通知權限（拒絕＝安靜退化成沒有通知）。
        // 角標只有 Windows 工作列有做，所以不要角標權限。
        macOS: const DarwinInitializationSettings(
          requestAlertPermission: true,
          requestSoundPermission: true,
          requestBadgePermission: false,
        ),
        // Linux：走 D-Bus 的 org.freedesktop.Notifications；沒有通知服務時
        // initialize 會丟例外，由下面的 catch 接住（只是沒有系統通知）
        linux: const LinuxInitializationSettings(
          defaultActionName: 'Chatroom',
        ),
      );
      await _plugin.initialize(
        settings,
        onDidReceiveNotificationResponse: (response) {
          final roomId = response.payload;
          if (roomId != null && roomId.isNotEmpty) {
            onSelectRoom?.call(roomId);
          }
        },
      );
      if (Platform.isAndroid) {
        // Android 13+ 通知需要 runtime 權限；拒絕就安靜退化成無通知
        await _plugin
            .resolvePlatformSpecificImplementation<
                AndroidFlutterLocalNotificationsPlugin>()
            ?.requestNotificationsPermission();
      }
      _ready = true;
    } catch (e) {
      _log.warning('通知初始化失敗（app 照常運作，僅無系統通知）：$e');
    }
  }

  Future<void> show(RoomNotification n) async {
    if (!_ready) return;
    try {
      await _plugin.show(
        _nextId++,
        n.mentioned
            ? L10n.current.notifyMentionedTitle(n.roomName)
            : n.roomName,
        n.body,
        NotificationDetails(
          // 系統通知一律靜音，提示音由 app 自己播（見下方 [_playSound]）。
          // Android 的聲音掛在 channel 上、建立後不可改，所以另用
          // silent 讓每一則都不響。
          android: AndroidNotificationDetails(
            'chatroom_messages',
            L10n.current.notifyChannelName,
            channelDescription: L10n.current.notifyChannelDesc,
            importance: Importance.high,
            priority: Priority.high,
            playSound: false,
            silent: true,
          ),
          windows: WindowsNotificationDetails(
            audio: WindowsNotificationAudio.silent(),
          ),
          macOS: const DarwinNotificationDetails(
            presentAlert: true,
            presentSound: false,
            presentBadge: false,
          ),
          linux: const LinuxNotificationDetails(suppressSound: true),
        ),
        payload: n.target ?? n.roomId,
      );
    } catch (e) {
      _log.warning('通知送出失敗：$e');
      return;
    }
    _playSound();
  }

  /// 通知已送出之後才呼叫：開關開著、2 秒內沒響過才播；播放失敗不影響通知。
  void _playSound() {
    final s = sound;
    if (s == null || !soundEnabled() || !_throttle.tryAcquire()) return;
    try {
      s.play().catchError((Object e) {
        _log.fine('通知音效播放失敗：$e');
      });
    } catch (e) {
      _log.fine('通知音效播放失敗：$e');
    }
  }
}

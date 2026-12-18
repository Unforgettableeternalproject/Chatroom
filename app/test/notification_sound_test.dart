import 'package:chatroom_app/notifications/local_notifier.dart';
import 'package:chatroom_app/notifications/notification_center.dart';
import 'package:chatroom_app/notifications/notification_sound.dart';
import 'package:flutter_local_notifications/flutter_local_notifications.dart';
import 'package:flutter_test/flutter_test.dart';

class _FakePlugin extends Fake implements FlutterLocalNotificationsPlugin {
  _FakePlugin({this.failShow = false, this.failInit = false});

  final bool failShow;
  final bool failInit;
  final shown = <NotificationDetails?>[];

  @override
  Future<bool?> initialize(
    InitializationSettings initializationSettings, {
    DidReceiveNotificationResponseCallback? onDidReceiveNotificationResponse,
    DidReceiveBackgroundNotificationResponseCallback?
        onDidReceiveBackgroundNotificationResponse,
  }) async {
    if (failInit) throw StateError('init 失敗');
    return true;
  }

  @override
  Future<void> show(
    int id,
    String? title,
    String? body,
    NotificationDetails? notificationDetails, {
    String? payload,
  }) async {
    if (failShow) throw StateError('show 失敗');
    shown.add(notificationDetails);
  }
}

class _FakeSound implements NotificationSound {
  _FakeSound({this.fail = false});

  final bool fail;
  int plays = 0;

  @override
  Future<void> play() async {
    plays++;
    if (fail) throw StateError('播放失敗');
  }
}

const _n = RoomNotification(
  roomId: 'r1',
  roomName: '房間',
  body: '內容',
  mentioned: false,
);

void main() {
  late DateTime now;
  late _FakePlugin plugin;
  late _FakeSound sound;
  late LocalNotifier notifier;

  Future<void> build({_FakePlugin? p, _FakeSound? s, bool init = true}) async {
    plugin = p ?? _FakePlugin();
    sound = s ?? _FakeSound();
    notifier = LocalNotifier.forTest(
      plugin: plugin,
      sound: sound,
      clock: () => now,
    );
    if (init) await notifier.init();
  }

  setUp(() => now = DateTime.utc(2026, 12, 18, 12));

  test('通知送出後才響一次', () async {
    await build();
    await notifier.show(_n);
    expect(plugin.shown, hasLength(1));
    expect(sound.plays, 1);
  });

  test('init 失敗、show 直接 return：不響', () async {
    await build(p: _FakePlugin(failInit: true));
    await notifier.show(_n);
    expect(plugin.shown, isEmpty);
    expect(sound.plays, 0);
  });

  test('show 丟例外：不響，也不往外丟', () async {
    await build(p: _FakePlugin(failShow: true));
    await notifier.show(_n);
    expect(sound.plays, 0);
  });

  test('播放失敗不影響通知、不往外丟', () async {
    await build(s: _FakeSound(fail: true));
    await notifier.show(_n);
    await Future<void>.delayed(Duration.zero);
    expect(plugin.shown, hasLength(1));
    expect(sound.plays, 1);
  });

  test('2 秒內只響一次，過了又響；通知照送', () async {
    await build();
    await notifier.show(_n);
    now = now.add(const Duration(milliseconds: 1999));
    await notifier.show(_n);
    expect(plugin.shown, hasLength(2));
    expect(sound.plays, 1);
    now = now.add(const Duration(milliseconds: 1));
    await notifier.show(_n);
    expect(sound.plays, 2);
  });

  test('開關關閉：通知照送、不響，且不吃掉節流額度', () async {
    await build();
    var on = false;
    notifier.soundEnabled = () => on;
    await notifier.show(_n);
    expect(plugin.shown, hasLength(1));
    expect(sound.plays, 0);
    on = true;
    await notifier.show(_n);
    expect(sound.plays, 1);
  });

  test('系統通知本身靜音', () async {
    await build();
    await notifier.show(_n);
    final d = plugin.shown.single!;
    expect(d.android!.playSound, isFalse);
    expect(d.android!.silent, isTrue);
    expect(d.windows!.audio!.isSilent, isTrue);
    expect(d.macOS!.presentSound, isFalse);
    expect(d.linux!.suppressSound, isTrue);
  });
}

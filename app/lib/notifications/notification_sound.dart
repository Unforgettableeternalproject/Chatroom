import 'package:audioplayers/audioplayers.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';
import 'package:logging/logging.dart';

final _log = Logger('notify_sound');

/// 通知提示音（系統通知本身靜音，音效由 app 自己播）。
/// 抽成介面讓測試換掉；播放失敗一律吞掉。
abstract class NotificationSound {
  Future<void> play();
}

/// audioplayers 的實作。播放器延遲建立：不放音效的人（含測試）不會碰原生層。
class AudioplayersNotificationSound implements NotificationSound {
  AudioPlayer? _player;

  @override
  Future<void> play() async {
    try {
      final p = _player ??= AudioPlayer();
      await p.stop();
      await p.play(AssetSource('sounds/notify.wav'));
    } catch (e) {
      _log.fine('通知音效播放失敗：$e');
    }
  }
}

/// 固定間隔節流：間隔內的事件丟棄，不排隊補放。
class NotificationSoundThrottle {
  NotificationSoundThrottle({
    this.minGap = const Duration(seconds: 2),
    DateTime Function()? clock,
  }) : _clock = clock ?? DateTime.now;

  final Duration minGap;
  final DateTime Function() _clock;
  DateTime? _last;

  /// 可以放就記下時間並回 true。
  bool tryAcquire() {
    final now = _clock();
    final last = _last;
    if (last != null && now.difference(last) < minGap) return false;
    _last = now;
    return true;
  }
}

/// 設定頁「試聽」與 [LocalNotifier] 共用同一個播放器。
final notificationSoundProvider = Provider<NotificationSound>(
  (ref) => AudioplayersNotificationSound(),
);

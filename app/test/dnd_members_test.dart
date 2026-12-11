import 'package:chatroom_app/core/config/app_settings.dart';
import 'package:chatroom_app/models/message.dart';
import 'package:chatroom_app/models/question.dart';
import 'package:chatroom_app/notifications/notification_center.dart';
import 'package:chatroom_app/ws/room_feed.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:shared_preferences/shared_preferences.dart';

Message _msg(int seq, String sender, {List<String> mentions = const []}) =>
    Message(
      id: 'm$seq',
      seq: seq,
      updateSeq: 0,
      kind: 'chat',
      content: 'hi',
      createdAt: '',
      senderId: sender,
      senderName: sender,
      mentions: mentions,
    );

void main() {
  TestWidgetsFlutterBinding.ensureInitialized();

  group('SettingsRepository 勿擾', () {
    late SettingsRepository settings;
    setUp(() async {
      SharedPreferences.setMockInitialValues({});
      settings = SettingsRepository(await SharedPreferences.getInstance());
    });

    test('設定後在期限內有效，過期自動失效', () async {
      final now = DateTime(2026, 12, 11, 10);
      await settings.setMemberDnd('r1', 'p1', now.add(const Duration(hours: 1)),
          now: now);
      expect(settings.isMemberDnd('r1', 'p1', now: now), isTrue);
      expect(settings.isMemberDnd('r1', 'p2', now: now), isFalse);
      expect(settings.isMemberDnd('r2', 'p1', now: now), isFalse);
      expect(
          settings.isMemberDnd('r1', 'p1',
              now: now.add(const Duration(hours: 1, seconds: 1))),
          isFalse);
    });

    test('解除與清空移除 key', () async {
      final now = DateTime(2026, 12, 11, 10);
      await settings.setMemberDnd('r1', 'p1', now.add(const Duration(hours: 1)),
          now: now);
      await settings.setMemberDnd('r1', 'p1', null, now: now);
      expect(settings.dndMembers('r1', now: now), isEmpty);
      expect(settings.prefs.containsKey('chatroom.dnd_members.r1'), isFalse);
    });
  });

  group('NotificationCenter 勿擾', () {
    late Map<String, RoomFeed> feeds;
    late NotificationCenter center;
    late List<RoomNotification> sent;
    late List<String> activity;
    late List<String> mentions;
    late List<RoomFreshBatch> fresh;

    setUp(() {
      feeds = {};
      sent = [];
      activity = [];
      mentions = [];
      fresh = [];
      center = NotificationCenter(
        (roomId, {String? participantId}) =>
            feeds.putIfAbsent(roomId, () => RoomFeed(roomId)),
        (_) {},
        (_, _) {},
      );
      center.notifications.listen(sent.add);
      center.activity.listen(activity.add);
      center.mentionsOfMe.listen(mentions.add);
      center.fresh.listen(fresh.add);
      center.isMemberMuted = (room, id) => id == 'agent';
    });
    tearDown(() => center.dispose());

    Future<void> pump() => Future<void>.delayed(Duration.zero);

    test('勿擾成員的訊息（含 @ 我）不跳通知，但 @ 待辦、未讀與 fresh 照常', () async {
      center.follow('r1', roomName: 'R', myParticipantId: 'me', myDisplayName: 'Me');
      feeds['r1']!.upsertAll([_msg(1, 'x')]);
      await pump();
      feeds['r1']!.upsertAll([_msg(2, 'agent', mentions: ['Me'])]);
      await pump();
      expect(sent, isEmpty);
      expect(mentions, ['r1']);
      expect(activity, ['r1']);
      expect(fresh.expand((b) => b.messages).map((m) => m.seq), [2]);
    });

    test('同批只有一部分勿擾時，其餘仍通知', () async {
      center.follow('r1', roomName: 'R', myParticipantId: 'me');
      feeds['r1']!.upsertAll([_msg(1, 'x')]);
      await pump();
      feeds['r1']!.upsertAll([_msg(2, 'agent'), _msg(3, 'other')]);
      await pump();
      expect(sent, hasLength(1));
      expect(sent.single.body, contains('other'));
    });
  });

  test('Question 新欄位缺值時容錯', () {
    final q = Question.fromJson({'id': 'q1'});
    expect(q.isProxy, isFalse);
    expect(q.answeredBy, isNull);
    final p = Question.fromJson({
      'id': 'q2',
      'status': 'answered',
      'target_id': 'h1',
      'answered_by': 'h2',
      'answered_by_name': 'Bob',
      'is_proxy': true,
    });
    expect(p.isProxy, isTrue);
    expect(p.answeredByName, 'Bob');
    expect(p.targetId, 'h1');
  });

  test('pending 但已過期的題目不算進行中', () {
    final past = DateTime.now().subtract(const Duration(minutes: 1));
    final future = DateTime.now().add(const Duration(minutes: 5));
    expect(
        Question.fromJson({'id': 'a', 'status': 'pending', 'expires_at': past.toUtc().toIso8601String()}).isPending,
        isFalse);
    expect(
        Question.fromJson({'id': 'b', 'status': 'pending', 'expires_at': future.toUtc().toIso8601String()}).isPending,
        isTrue);
    expect(Question.fromJson({'id': 'c', 'status': 'pending'}).isPending, isTrue);
  });
}

import 'package:chatroom_app/models/app_notification.dart';
import 'package:flutter_test/flutter_test.dart';

void main() {
  test('新 kind（task_notice／task_deleted／reaction）照 summary 解析，不被濾掉', () {
    for (final kind in ['task_notice', 'task_deleted', 'reaction']) {
      final n = AppNotification.fromJson({
        'id': 1,
        'kind': kind,
        'summary': '摘要',
        'board_id': 'b1',
        'item_kind': 'task',
        'item_id': 't1',
      });
      expect(n.kind, kind);
      expect(n.summary, '摘要');
      expect(n.targetRoute, '/boards/b1?task=t1');
    }
  });

  test('reaction 只有房間時導向該房', () {
    final n = AppNotification.fromJson(
        {'id': 2, 'kind': 'reaction', 'room_id': 'r1', 'summary': 's'});
    expect(n.targetRoute, '/rooms/r1');
  });
}

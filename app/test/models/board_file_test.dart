import 'package:chatroom_app/models/board_file.dart';
import 'package:flutter_test/flutter_test.dart';

/// 檔案庫項目的解析。契約見 Hub 的 `_board_files_view`。
Map<String, dynamic> _json({
  String displayName = '',
  bool archived = false,
  bool attached = true,
  List<Map<String, dynamic>>? stages,
}) =>
    {
      'attachment_id': 'a1',
      'filename': 'run.log',
      'mime': 'text/plain',
      'size': 2048,
      'display_name': displayName,
      'note': '對照用',
      'hidden': false,
      'added_by': 'human:bernie',
      'added_by_name': '艾斯維爾',
      'first_added_at': '2026-12-01T00:00:00+00:00',
      'last_used_at': '2026-12-02T00:00:00+00:00',
      'source_room': {
        'id': 'r1',
        'name': '工作房',
        'status': archived ? 'archived' : 'active',
        'archived': archived,
        'visibility': 'private',
        'attached': attached,
      },
      'stages': stages ??
          [
            {'checklist_id': 'c1', 'title': '階段一', 'file_id': 'f1'},
          ],
      'reusable': true,
    };

void main() {
  group('BoardFile.fromJson', () {
    test('完整欄位', () {
      final f = BoardFile.fromJson(_json(displayName: '執行紀錄'));
      expect(f.attachmentId, 'a1');
      expect(f.filename, 'run.log');
      expect(f.size, 2048);
      expect(f.readableSize, '2 KB');
      expect(f.displayName, '執行紀錄');
      expect(f.label, '執行紀錄');
      expect(f.note, '對照用');
      expect(f.addedByName, '艾斯維爾');
      expect(f.sourceRoom.name, '工作房');
      expect(f.sourceRoom.visibility, 'private');
      expect(f.stages.single.checklistId, 'c1');
      expect(f.stages.single.title, '階段一');
      expect(f.stages.single.fileId, 'f1');
      expect(f.reusable, isTrue);
    });

    test('display_name 為空字串：顯示名退回檔名', () {
      final f = BoardFile.fromJson(_json());
      expect(f.displayName, '');
      expect(f.label, 'run.log');
    });

    test('stages 為空或缺鍵：空清單，不拋', () {
      expect(BoardFile.fromJson(_json(stages: [])).stages, isEmpty);
      final j = _json()..remove('stages');
      expect(BoardFile.fromJson(j).stages, isEmpty);
    });

    test('source_room 的旗標：封存、已解除掛接', () {
      final a = BoardFile.fromJson(_json(archived: true));
      expect(a.sourceRoom.archived, isTrue);
      expect(a.sourceRoom.attached, isTrue);
      final d = BoardFile.fromJson(_json(attached: false));
      expect(d.sourceRoom.archived, isFalse);
      expect(d.sourceRoom.attached, isFalse);
    });

    test('缺 source_room：不當成封存也不當成已解除（不平白多掛警示）', () {
      final j = _json()..remove('source_room');
      final f = BoardFile.fromJson(j);
      expect(f.sourceRoom.archived, isFalse);
      expect(f.sourceRoom.attached, isTrue);
    });

    test('asAttachment 的 id 是附件 id', () {
      expect(BoardFile.fromJson(_json()).asAttachment.id, 'a1');
    });
  });

  group('搜尋比對', () {
    final f = BoardFile.fromJson(_json(displayName: '執行紀錄'));
    test('顯示名、檔名、備註都比對，不分大小寫', () {
      expect(f.matches('執行'), isTrue);
      expect(f.matches('RUN.LOG'), isTrue);
      expect(f.matches('對照'), isTrue);
      expect(f.matches('找不到'), isFalse);
    });
    test('空字串與空白＝全部符合', () {
      expect(f.matches(''), isTrue);
      expect(f.matches('  '), isTrue);
    });
  });

  group('回應解析', () {
    test('listFrom：非清單回空', () {
      expect(BoardFile.listFrom(null), isEmpty);
      expect(BoardFile.listFrom({'a': 1}), isEmpty);
      expect(BoardFile.listFrom([_json()]).single.attachmentId, 'a1');
    });

    test('登記回應：created 與 board_seq（冪等時為 null）', () {
      final r = BoardFileRegistered.fromJson(
          {'file': _json(), 'created': false, 'board_seq': null});
      expect(r.created, isFalse);
      expect(r.boardSeq, isNull);
      expect(r.file!.attachmentId, 'a1');
    });

    test('改動回應：changed', () {
      final r = BoardFileUpdated.fromJson(
          {'file': _json(), 'changed': true, 'board_seq': 12});
      expect(r.changed, isTrue);
      expect(r.boardSeq, 12);
    });
  });
}

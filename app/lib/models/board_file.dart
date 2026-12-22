import 'package:flutter/foundation.dart';

import 'attachment.dart';

/// 檔案庫裡一份檔的來源房。
///
/// **檔案庫的檔屬於板，附件卻屬於某一間房**：來源房被封存後會被自動清理，
/// 檔案會跟著消失，所以畫面要看得出「這份檔的來源房現在怎麼了」。
@immutable
class BoardFileSourceRoom {
  const BoardFileSourceRoom({
    this.id = '',
    this.name = '',
    this.status = '',
    this.archived = false,
    this.visibility = '',
    this.attached = true,
  });

  final String id;
  final String name;
  final String status;

  /// 來源房已封存（之後會被自動清理，檔會跟著消失）。
  final bool archived;
  final String visibility;

  /// 來源房現在還掛在這塊板上。`false`＝已解除掛接。
  ///
  /// 缺鍵時當作 `true`：舊 Hub 沒說就不要平白多掛一個警示標籤。
  final bool attached;

  factory BoardFileSourceRoom.fromJson(Map<String, dynamic> json) =>
      BoardFileSourceRoom(
        id: (json['id'] as String?) ?? '',
        name: (json['name'] as String?) ?? '',
        status: (json['status'] as String?) ?? '',
        archived: (json['archived'] as bool?) ?? false,
        visibility: (json['visibility'] as String?) ?? '',
        attached: (json['attached'] as bool?) ?? true,
      );
}

/// 檔案庫的檔目前掛在哪個階段。
@immutable
class BoardFileStageRef {
  const BoardFileStageRef({
    required this.checklistId,
    this.title = '',
    this.fileId = '',
  });

  final String checklistId;
  final String title;

  /// 掛接關係的 id（`StageFile.id`）。
  final String fileId;

  factory BoardFileStageRef.fromJson(Map<String, dynamic> json) =>
      BoardFileStageRef(
        checklistId: (json['checklist_id'] as String?) ?? '',
        title: (json['title'] as String?) ?? '',
        fileId: (json['file_id'] as String?) ?? '',
      );
}

/// 一塊板的檔案庫項目：這塊板用過的檔。
///
/// 身分是 [attachmentId]——檔案庫不另造 id；改名、備註與隱藏都以它定址。
@immutable
class BoardFile {
  const BoardFile({
    required this.attachmentId,
    required this.filename,
    this.mime = 'application/octet-stream',
    this.size = 0,
    this.displayName = '',
    this.note = '',
    this.hidden = false,
    this.addedBy = '',
    this.addedByName = '',
    this.firstAddedAt = '',
    this.lastUsedAt = '',
    this.sourceRoom = const BoardFileSourceRoom(),
    this.stages = const [],
    this.reusable = true,
    this.linkCount,
    this.alsoUsedByBoards = 0,
  });

  final String attachmentId;

  /// 上傳者給的原始檔名。僅供顯示，不可拿來組路徑。
  final String filename;
  final String mime;
  final int size;

  /// 板上給它的名字。**空字串＝沿用 [filename]**。
  final String displayName;
  final String note;
  final bool hidden;
  final String addedBy;
  final String addedByName;
  final String firstAddedAt;
  final String lastUsedAt;
  final BoardFileSourceRoom sourceRoom;
  final List<BoardFileStageRef> stages;

  /// 還掛得回階段。缺鍵時當作可以（舊 Hub 沒有這個欄位）。
  final bool reusable;

  /// 目前掛在幾個階段（刪檔確認用）。缺鍵時退回 [stages] 的數量。
  final int? linkCount;

  /// 還有幾塊別的板的檔案庫也放著它（刪檔會一起清）。缺鍵為 0。
  final int alsoUsedByBoards;

  int get stageLinkCount => linkCount ?? stages.length;

  /// 清單上顯示的名字：顯示名優先，沒有就用檔名。
  String get label => displayName.isNotEmpty ? displayName : filename;

  bool get isImage => mime.startsWith('image/');

  String get readableSize => asAttachment.readableSize;

  bool isOnStage(String checklistId) =>
      stages.any((s) => s.checklistId == checklistId);

  /// 搜尋比對：顯示名、檔名、備註（不分大小寫）。純前端過濾。
  bool matches(String query) {
    final q = query.trim().toLowerCase();
    if (q.isEmpty) return true;
    return label.toLowerCase().contains(q) ||
        filename.toLowerCase().contains(q) ||
        note.toLowerCase().contains(q);
  }

  /// 轉成附件，交給既有的附件元件預覽／下載。id 用 [attachmentId]。
  Attachment get asAttachment => Attachment(
        id: attachmentId,
        filename: filename,
        mime: mime,
        size: size,
        isImage: isImage,
      );

  factory BoardFile.fromJson(Map<String, dynamic> json) {
    final room = json['source_room'];
    final stages = json['stages'];
    return BoardFile(
      attachmentId: (json['attachment_id'] as String?) ?? '',
      filename: (json['filename'] as String?) ?? '檔案',
      mime: (json['mime'] as String?) ?? 'application/octet-stream',
      size: (json['size'] as int?) ?? 0,
      displayName: (json['display_name'] as String?) ?? '',
      note: (json['note'] as String?) ?? '',
      hidden: (json['hidden'] as bool?) ?? false,
      addedBy: (json['added_by'] as String?) ?? '',
      addedByName: (json['added_by_name'] as String?) ?? '',
      firstAddedAt: (json['first_added_at'] as String?) ?? '',
      lastUsedAt: (json['last_used_at'] as String?) ?? '',
      sourceRoom: room is Map<String, dynamic>
          ? BoardFileSourceRoom.fromJson(room)
          : const BoardFileSourceRoom(),
      stages: [
        if (stages is List)
          for (final e in stages)
            if (e is Map<String, dynamic>) BoardFileStageRef.fromJson(e),
      ],
      reusable: (json['reusable'] as bool?) ?? true,
      linkCount: (json['link_count'] as num?)?.toInt(),
      alsoUsedByBoards: (json['also_used_by_boards'] as num?)?.toInt() ?? 0,
    );
  }

  /// 從 Hub 回的清單解析；缺鍵或型別不對一律回空列表。
  static List<BoardFile> listFrom(dynamic raw) {
    if (raw is! List) return const [];
    return [
      for (final e in raw)
        if (e is Map<String, dynamic>) BoardFile.fromJson(e),
    ];
  }
}

/// `POST /api/boards/{id}/files` 的回應。
@immutable
class BoardFileRegistered {
  const BoardFileRegistered({this.file, this.created = false, this.boardSeq});

  final BoardFile? file;

  /// `false`＝本來就在檔案庫裡（冪等）。
  final bool created;
  final int? boardSeq;

  factory BoardFileRegistered.fromJson(Map<String, dynamic> json) {
    final file = json['file'];
    return BoardFileRegistered(
      file: file is Map<String, dynamic> ? BoardFile.fromJson(file) : null,
      created: (json['created'] as bool?) ?? false,
      boardSeq: json['board_seq'] as int?,
    );
  }
}

/// `DELETE /api/boards/{id}/files/{attachment_id}` 的回應。
@immutable
class BoardFileDeleted {
  const BoardFileDeleted(
      {this.removedLinks = 0, this.removedLibrary = 0, this.boardSeq});

  final int removedLinks;
  final int removedLibrary;
  final int? boardSeq;

  factory BoardFileDeleted.fromJson(Map<String, dynamic> json) =>
      BoardFileDeleted(
        removedLinks: (json['removed_links'] as num?)?.toInt() ?? 0,
        removedLibrary: (json['removed_library'] as num?)?.toInt() ?? 0,
        boardSeq: (json['board_seq'] as num?)?.toInt(),
      );
}

/// `PATCH /api/boards/{id}/files/{attachment_id}` 的回應。
@immutable
class BoardFileUpdated {
  const BoardFileUpdated({this.file, this.changed = false, this.boardSeq});

  final BoardFile? file;

  /// `false`＝送來的值與現況完全相同，Hub 沒有動。
  final bool changed;
  final int? boardSeq;

  factory BoardFileUpdated.fromJson(Map<String, dynamic> json) {
    final file = json['file'];
    return BoardFileUpdated(
      file: file is Map<String, dynamic> ? BoardFile.fromJson(file) : null,
      changed: (json['changed'] as bool?) ?? false,
      boardSeq: json['board_seq'] as int?,
    );
  }
}

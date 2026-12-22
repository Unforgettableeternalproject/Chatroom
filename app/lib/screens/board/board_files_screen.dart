import 'package:flutter/material.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';
import 'package:go_router/go_router.dart';

import '../../core/errors/api_exception.dart';
import '../../core/theme/uep_theme.dart';
import '../../core/theme/uep_tokens.dart';
import '../../l10n/l10n.dart';
import '../../models/board.dart';
import '../../models/board_file.dart';
import '../../state/board_providers.dart';
import '../../widgets/board_files.dart';
import '../../widgets/empty_error_states.dart';
import '../../widgets/stage_files.dart';

/// 任務板的檔案庫：這塊板用過的檔。
///
/// 從任務板頁首的檔案庫鈕進來（與設定頁同一種形式：頁首鈕 → 子路由）。
/// 卸除過的素材仍在這裡，可以再掛到別的階段。
///
/// **板軸（沒有房）進來**：可看、可預覽下載、可改名／備註／隱藏、可掛到
/// 階段（Hub 允許時）；**不能上傳**——附件要上傳到一間房，條件與
/// 「新增素材」一致。
///
/// 板有變動時（水位前進）清單由 [boardFilesProvider] 重抓；這個畫面自己
/// 也 watch 板，WS 的推播才叫得醒它。搜尋字與「顯示已隱藏」放在這個 State，
/// 重抓只換資料，不動它們。
class BoardFilesScreen extends ConsumerStatefulWidget {
  const BoardFilesScreen({super.key, required this.boardId, this.roomId});

  /// 板軸的板 id；房軸網址帶 `?board=`，少了它就從這間房掛的板取。
  final String boardId;

  /// 從聊天室的板進來時是那間房——返回回到房軸那塊板，上傳也要它。
  final String? roomId;

  @override
  ConsumerState<BoardFilesScreen> createState() => _BoardFilesScreenState();
}

class _BoardFilesScreenState extends ConsumerState<BoardFilesScreen> {
  final _search = TextEditingController();
  bool _showHidden = false;

  @override
  void dispose() {
    _search.dispose();
    super.dispose();
  }

  AsyncValue<BoardSnapshot> _watchBoard() => widget.roomId != null
      ? ref.watch(boardProvider(widget.roomId!))
      : ref.watch(boardByIdProvider(widget.boardId));

  Future<void> _edit(BoardActions actions, String boardId, BoardFile f) async {
    final r = await showBoardFileEditDialog(context, f);
    if (r == null || !mounted) return;
    // 只送改過的欄位；兩個都沒變就不送（Hub 對空的 PATCH 回 422）
    final nameChanged = r.displayName != f.displayName;
    final noteChanged = r.note != f.note;
    if (!nameChanged && !noteChanged) return;
    await runStageFileAction(
      context,
      () => actions.updateBoardFile(
        boardId,
        f.attachmentId,
        displayName: nameChanged ? r.displayName : null,
        note: noteChanged ? r.note : null,
      ),
    );
  }

  /// 刪檔：先確認，再刪。404（已經不在庫裡）不當錯誤——清單已重抓，
  /// 它自然會消失。
  Future<void> _delete(
      BoardActions actions, String boardId, BoardFile f) async {
    final messenger = ScaffoldMessenger.maybeOf(context);
    final l10n = AppLocalizations.of(context);
    if (!await confirmDeleteBoardFile(context, f) || !mounted) return;
    final done = await runStageFileActionOn<bool>(messenger, () async {
      try {
        await actions.deleteBoardFile(boardId, f.attachmentId);
        return true;
      } on ApiException catch (e) {
        if (e.code == 'board_file_not_found') return false;
        rethrow;
      }
    });
    if (done == true && messenger != null && messenger.mounted) {
      messenger.showSnackBar(SnackBar(content: Text(l10n.boardFilesDeleted)));
    }
  }

  Future<void> _toggleHidden(
      BoardActions actions, String boardId, BoardFile f) async {
    await runStageFileAction(
      context,
      () => actions.updateBoardFile(boardId, f.attachmentId, hidden: !f.hidden),
    );
  }

  @override
  Widget build(BuildContext context) {
    final s = context.uep;
    final l10n = AppLocalizations.of(context);
    final boardAsync = _watchBoard();
    final snap = boardAsync.value;
    final boardId =
        widget.boardId.isNotEmpty ? widget.boardId : (snap?.boardId ?? '');

    final editable = boardEditability(
            settled: snap?.isSettled ?? false, role: snap?.myRole ?? '') ==
        BoardEditability.editable;
    final actions = boardId.isEmpty
        ? null
        : (widget.roomId != null
            ? ref.read(boardActionsProvider(widget.roomId!))
            : ref.read(boardActionsByIdProvider(boardId)));
    final canWrite = editable && actions != null && snap != null;
    // 上傳只有房軸有：附件要上傳到一間房
    final canUpload = canWrite && widget.roomId != null;

    return Scaffold(
      backgroundColor: s.bg,
      appBar: AppBar(
        backgroundColor: s.bgSoft,
        surfaceTintColor: Colors.transparent,
        shape: Border(bottom: BorderSide(color: s.line)),
        leading: IconButton(
          icon: Icon(Icons.arrow_back, size: 18, color: s.inkSoft),
          onPressed: () => context.go(widget.roomId != null
              ? '/rooms/${widget.roomId}/board'
              : '/boards/$boardId'),
        ),
        title: Text(l10n.boardFilesTitle,
            style: UepText.pageTitle(color: s.inkTitle)),
        actions: [
          if (canUpload)
            TextButton.icon(
              key: const ValueKey('board-files-upload'),
              onPressed: () => pickAndRegisterBoardFile(
                context,
                boardId: boardId,
                roomId: widget.roomId!,
                actions: actions,
              ),
              icon: Icon(Icons.upload_file, size: 16, color: s.inkSoft),
              label: Text(l10n.boardFilesUpload,
                  style: UepText.fieldLabel(color: s.inkSoft)),
            ),
          const SizedBox(width: 8),
        ],
      ),
      body: boardId.isEmpty
          ? (boardAsync.hasError
              ? ErrorState(
                  error: boardAsync.error!,
                  onRetry: () => widget.roomId != null
                      ? ref.invalidate(boardProvider(widget.roomId!))
                      : ref.invalidate(boardByIdProvider(widget.boardId)))
              : const Center(child: CircularProgressIndicator()))
          : StageFileDropTarget(
              onDrop: !canUpload
                  ? null
                  : (items) => dropRegisterBoardFiles(
                        context,
                        boardId: boardId,
                        roomId: widget.roomId!,
                        actions: actions,
                        items: items,
                      ),
              child: _body(context, boardId, snap, actions, canWrite),
            ),
    );
  }

  Widget _body(BuildContext context, String boardId, BoardSnapshot? snap,
      BoardActions? actions, bool canWrite) {
    final s = context.uep;
    final l10n = AppLocalizations.of(context);
    final key = (boardId: boardId, roomId: widget.roomId);
    // 重抓期間 `.value` 仍是舊清單：不要在重抓時整片換成轉圈圈
    final filesAsync = ref.watch(boardFilesProvider(key));
    final files = filesAsync.value;
    final participantId = widget.roomId == null
        ? null
        : ref.watch(boardParticipantIdProvider(widget.roomId!)).value;

    Widget content;
    if (files == null) {
      content = filesAsync.hasError
          ? ErrorState(
              error: filesAsync.error!,
              onRetry: () => ref.invalidate(boardFilesProvider(key)))
          : const Center(child: CircularProgressIndicator());
    } else {
      final visible = [
        for (final f in files)
          if ((_showHidden || !f.hidden) && f.matches(_search.text)) f,
      ];
      final anyShown = files.any((f) => _showHidden || !f.hidden);
      content = visible.isEmpty
          ? EmptyState(
              title: anyShown ? l10n.boardFilesNoMatch : l10n.boardFilesEmpty)
          : ListView.separated(
              itemCount: visible.length,
              separatorBuilder: (_, _) => Padding(
                padding: const EdgeInsets.symmetric(vertical: 10),
                child: Divider(height: 1, color: s.hairline),
              ),
              itemBuilder: (context, i) {
                final f = visible[i];
                return BoardFileRow(
                  key: ValueKey('board-file-${f.attachmentId}'),
                  file: f,
                  participantId: participantId,
                  useSessionKey: widget.roomId == null,
                  onEdit: !canWrite ? null : () => _edit(actions!, boardId, f),
                  onToggleHidden:
                      !canWrite ? null : () => _toggleHidden(actions!, boardId, f),
                  onDelete:
                      !canWrite ? null : () => _delete(actions!, boardId, f),
                  onAttach: !canWrite || snap == null
                      ? null
                      : () => attachBoardFileToStage(
                            context,
                            file: f,
                            snapshot: snap,
                            boardId: boardId,
                            actions: actions!,
                          ),
                );
              },
            );
    }

    return Center(
      child: ConstrainedBox(
        constraints: const BoxConstraints(maxWidth: kPageMaxWidth),
        child: Padding(
          padding: const EdgeInsets.all(24),
          child: Column(
            crossAxisAlignment: CrossAxisAlignment.stretch,
            children: [
              TextField(
                key: const ValueKey('board-files-search'),
                controller: _search,
                onChanged: (_) => setState(() {}),
                style: UepText.sans(size: 13, color: s.ink),
                decoration: InputDecoration(
                  isDense: true,
                  border: const OutlineInputBorder(),
                  prefixIcon: Icon(Icons.search, size: 16, color: s.inkMute),
                  prefixIconConstraints:
                      const BoxConstraints(minWidth: 32, minHeight: 32),
                  hintText: l10n.boardFilesSearchHint,
                ),
              ),
              const SizedBox(height: 8),
              Align(
                alignment: Alignment.centerLeft,
                child: Row(mainAxisSize: MainAxisSize.min, children: [
                  Switch(
                    key: const ValueKey('board-files-show-hidden'),
                    value: _showHidden,
                    onChanged: (v) => setState(() => _showHidden = v),
                  ),
                  const SizedBox(width: 8),
                  Flexible(
                    child: Text(l10n.boardFilesShowHidden,
                        style: UepText.fieldLabel(color: s.inkSoft)),
                  ),
                ]),
              ),
              const SizedBox(height: 8),
              Expanded(child: content),
            ],
          ),
        ),
      ),
    );
  }
}

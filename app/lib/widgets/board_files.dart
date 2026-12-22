import 'package:file_picker/file_picker.dart';
import 'package:flutter/material.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';
import 'package:desktop_drop/desktop_drop.dart';

import '../core/theme/uep_theme.dart';
import '../core/theme/uep_tokens.dart';
import '../l10n/l10n.dart';
import '../models/board.dart';
import '../models/board_file.dart';
import '../state/app_providers.dart';
import '../state/board_providers.dart';
import 'attachment_view.dart';
import 'empty_error_states.dart';
import 'stage_files.dart';
import 'uep_button.dart';
import 'uep_tap.dart';

/// 任務板檔案庫的畫面元件（庫的頁面在 `screens/board/board_files_screen.dart`）。
///
/// 檔案庫是**板層級**的：這塊板用過的檔，卸除之後仍在，可以再掛到別的階段。
/// 預覽／下載、階段挑選、上傳之後的共用路徑都沿用階段素材那一份
/// （[openAttachmentPreview]、[showStagePickerDialog]、[uploadRoomFilePaths]）。

/// 小標籤：來源房已封存、已隱藏等狀態用。**文案要短**，不附原理說明。
class _Tag extends StatelessWidget {
  const _Tag(this.text, {this.warn = false});

  final String text;
  final bool warn;

  @override
  Widget build(BuildContext context) {
    final s = context.uep;
    final color = warn ? UepColors.gold : s.inkMute;
    return Container(
      padding: const EdgeInsets.symmetric(horizontal: 6, vertical: 2),
      decoration: BoxDecoration(
        border: Border.all(color: color.withValues(alpha: .6)),
        borderRadius: BorderRadius.circular(4),
      ),
      child: Text(text, style: UepText.mono(size: 10, color: color)),
    );
  }
}

/// 一份檔的來源房與狀態標籤。**換行排開**，字級放大時不溢出。
///
/// - 來源房名一律顯示；
/// - 來源房已封存（之後會被自動清理，檔會跟著消失）→「來源房已封存」；
/// - 來源房已不掛在這塊板上 →「來源房已解除」；
/// - 已隱藏 →「已隱藏」。
class BoardFileTags extends StatelessWidget {
  const BoardFileTags({super.key, required this.file, this.showHidden = true});

  final BoardFile file;
  final bool showHidden;

  @override
  Widget build(BuildContext context) {
    final l10n = AppLocalizations.of(context);
    final room = file.sourceRoom;
    return Wrap(
      spacing: 6,
      runSpacing: 4,
      crossAxisAlignment: WrapCrossAlignment.center,
      children: [
        _Tag(l10n.boardFilesSourceRoom(
            room.name.isEmpty ? l10n.commonUnnamed : room.name)),
        if (room.archived) _Tag(l10n.boardFilesSourceArchived, warn: true),
        if (!room.attached) _Tag(l10n.boardFilesSourceDetached, warn: true),
        if (showHidden && file.hidden) _Tag(l10n.boardFilesHiddenTag),
      ],
    );
  }
}

/// 檔案庫清單的一列。
///
/// 點檔名預覽／下載（沿用 [openAttachmentPreview]）。動作是否出現由呼叫端
/// 給的回呼決定：唯讀時都是 null。
class BoardFileRow extends ConsumerWidget {
  const BoardFileRow({
    super.key,
    required this.file,
    this.participantId,
    this.useSessionKey = false,
    this.onEdit,
    this.onToggleHidden,
    this.onAttach,
    this.onDelete,
  });

  final BoardFile file;

  /// 房軸的身分；板軸沒有房，改用 [useSessionKey]（見 [StageFilesList]）。
  final String? participantId;
  final bool useSessionKey;
  final VoidCallback? onEdit;
  final VoidCallback? onToggleHidden;
  final VoidCallback? onAttach;
  final VoidCallback? onDelete;

  @override
  Widget build(BuildContext context, WidgetRef ref) {
    final s = context.uep;
    final l10n = AppLocalizations.of(context);
    final config = ref.watch(appConfigProvider);
    final dim = file.hidden;
    final hasActions =
        onEdit != null ||
        onToggleHidden != null ||
        onAttach != null ||
        onDelete != null;
    return Column(
      crossAxisAlignment: CrossAxisAlignment.start,
      children: [
        Row(
          crossAxisAlignment: CrossAxisAlignment.start,
          children: [
            Padding(
              padding: const EdgeInsets.only(top: 3),
              child: Icon(stageFileIcon(file.mime), size: 15, color: s.inkMute),
            ),
            const SizedBox(width: 8),
            Expanded(
              child: UepTap(
                onTap: () => openAttachmentPreview(
                  context,
                  ref,
                  attachment: file.asAttachment,
                  serverUrl: config.serverUrl,
                  token: config.token,
                  participantId: participantId,
                  sessionKey: useSessionKey ? config.deviceKey : null,
                ),
                child: Padding(
                  padding: const EdgeInsets.symmetric(vertical: 2),
                  child: Text(
                    file.label,
                    style: UepText.serif(
                        size: 13.5,
                        color: dim ? s.inkMute : s.ink,
                        height: 1.5),
                  ),
                ),
              ),
            ),
            const SizedBox(width: 10),
            Padding(
              padding: const EdgeInsets.only(top: 5),
              child: Text(file.readableSize,
                  style: UepText.mono(
                      size: 10, color: s.inkMute, letterSpacing: 1.1)),
            ),
          ],
        ),
        Padding(
          padding: const EdgeInsets.only(left: 23, top: 4),
          child: Column(
            crossAxisAlignment: CrossAxisAlignment.start,
            children: [
              // 改過顯示名時，原檔名留在下面：檔案本來叫什麼不能因為改名而丟掉
              if (file.displayName.isNotEmpty && file.displayName != file.filename)
                Padding(
                  padding: const EdgeInsets.only(bottom: 4),
                  child: Text(file.filename,
                      style: UepText.mono(size: 10, color: s.inkMute)),
                ),
              BoardFileTags(file: file),
              if (file.stages.isNotEmpty)
                Padding(
                  padding: const EdgeInsets.only(top: 4),
                  child: Text(
                    l10n.boardFilesOnStages([
                      for (final st in file.stages)
                        st.title.isEmpty ? l10n.commonUnnamed : st.title,
                    ].join('、')),
                    style: UepText.serif(size: 12.5, color: s.inkSoft, height: 1.5),
                  ),
                ),
              if (file.note.isNotEmpty)
                Padding(
                  padding: const EdgeInsets.only(top: 4),
                  child: Text(file.note,
                      style: UepText.serif(
                          size: 13, color: s.inkSoft, height: 1.6)),
                ),
              if (hasActions)
                Align(
                  alignment: Alignment.centerLeft,
                  child: Wrap(
                    children: [
                      if (onAttach != null)
                        IconButton(
                          key: const ValueKey('board-file-attach'),
                          tooltip: l10n.boardFilesAttachToStage,
                          visualDensity: VisualDensity.compact,
                          onPressed: file.reusable ? onAttach : null,
                          icon: Icon(Icons.link, size: 16, color: s.inkMute),
                        ),
                      if (onEdit != null)
                        IconButton(
                          key: const ValueKey('board-file-edit'),
                          tooltip: l10n.boardFilesEdit,
                          visualDensity: VisualDensity.compact,
                          onPressed: onEdit,
                          icon: Icon(Icons.edit_note, size: 16, color: s.inkMute),
                        ),
                      if (onToggleHidden != null)
                        IconButton(
                          key: const ValueKey('board-file-hide'),
                          tooltip: file.hidden
                              ? l10n.boardFilesUnhide
                              : l10n.boardFilesHide,
                          visualDensity: VisualDensity.compact,
                          onPressed: onToggleHidden,
                          icon: Icon(
                              file.hidden
                                  ? Icons.visibility_outlined
                                  : Icons.visibility_off_outlined,
                              size: 16,
                              color: s.inkMute),
                        ),
                      if (onDelete != null)
                        IconButton(
                          key: const ValueKey('board-file-delete'),
                          tooltip: l10n.boardFilesDelete,
                          visualDensity: VisualDensity.compact,
                          onPressed: onDelete,
                          icon: Icon(Icons.delete_outline,
                              size: 16, color: s.inkMute),
                        ),
                    ],
                  ),
                ),
            ],
          ),
        ),
      ],
    );
  }
}

// ---------- 刪檔 ----------

/// 從檔案庫刪檔的確認視窗。回 true＝確認刪除。
///
/// 三件事各一句：從幾個階段移除（有才講）、聊天訊息裡的也刪且無法復原、
/// 其他幾塊板的檔案庫也一起移除（有才講）。主要鈕是破壞性樣式。
Future<bool> confirmDeleteBoardFile(BuildContext context, BoardFile file) async {
  final ok = await showDialog<bool>(
    context: context,
    builder: (ctx) {
      final s = ctx.uep;
      final l10n = AppLocalizations.of(ctx);
      final body = UepText.serif(size: 14, color: s.inkSoft, height: 1.6);
      return AlertDialog(
        backgroundColor: s.bgCard,
        title: Text(l10n.boardFilesDeleteTitle,
            style: UepText.sectionTitle(color: s.inkTitle)),
        content: SizedBox(
          width: 420,
          child: SingleChildScrollView(
            child: Column(
              mainAxisSize: MainAxisSize.min,
              crossAxisAlignment: CrossAxisAlignment.start,
              children: [
                Text(file.label,
                    style: UepText.sans(
                        size: 13.5, weight: FontWeight.w600, color: s.ink)),
                const SizedBox(height: 8),
                if (file.stageLinkCount > 0)
                  Text(l10n.boardFilesDeleteLinks(file.stageLinkCount),
                      style: body),
                Text(l10n.boardFilesDeleteMessages, style: body),
                if (file.alsoUsedByBoards > 0)
                  Text(l10n.boardFilesDeleteOtherBoards(file.alsoUsedByBoards),
                      style: body),
              ],
            ),
          ),
        ),
        actions: [
          UepButton(
            label: l10n.commonCancel,
            variant: UepButtonVariant.outline,
            small: true,
            onPressed: () => Navigator.of(ctx).pop(false),
          ),
          UepButton(
            label: l10n.commonDelete,
            variant: UepButtonVariant.danger,
            small: true,
            onPressed: () => Navigator.of(ctx).pop(true),
          ),
        ],
      );
    },
  );
  return ok == true;
}

// ---------- 上傳進庫（不掛階段）----------

/// 選檔 → 上傳到這間房 → 登記進檔案庫，**不掛階段**。
///
/// 🔴 要有房才做得到（附件是房內資源）；呼叫端在板軸不畫這個入口。
/// 與 [pickAndAttachStageFile] 同一條規矩：選好檔之後不再依賴 [context]
/// 還活著，要用的東西在選檔前先拿好。
Future<void> pickAndRegisterBoardFile(
  BuildContext context, {
  required String boardId,
  required String roomId,
  required BoardActions actions,
  @visibleForTesting Future<List<PlatformFile>> Function()? pickFiles,
}) async {
  final container = ProviderScope.containerOf(context, listen: false);
  final messenger = ScaffoldMessenger.maybeOf(context);
  final picked = await (pickFiles ?? FilePicker.pickFiles)();
  if (picked.isEmpty) return;
  await registerBoardFilePaths(
    container: container,
    messenger: messenger,
    boardId: boardId,
    roomId: roomId,
    actions: actions,
    files: [
      for (final f in picked)
        if (f.path != null) (path: f.path!, name: f.name),
    ],
  );
}

/// 路徑清單 → 上傳到房 → 登記進檔案庫。選檔與拖放共用，與階段素材共用
/// [uploadRoomFilePaths]。
Future<void> registerBoardFilePaths({
  required ProviderContainer container,
  required ScaffoldMessengerState? messenger,
  required String boardId,
  required String roomId,
  required BoardActions actions,
  required List<({String path, String name})> files,
}) =>
    uploadRoomFilePaths(
      container: container,
      messenger: messenger,
      roomId: roomId,
      files: files,
      afterUpload: (attachmentId) =>
          actions.registerBoardFile(boardId, attachmentId: attachmentId),
    );

/// 拖進檔案庫頁的檔案：上傳並登記進庫。
Future<void> dropRegisterBoardFiles(
  BuildContext context, {
  required String boardId,
  required String roomId,
  required BoardActions actions,
  required List<DropItem> items,
}) =>
    registerBoardFilePaths(
      container: ProviderScope.containerOf(context, listen: false),
      messenger: ScaffoldMessenger.maybeOf(context),
      boardId: boardId,
      roomId: roomId,
      actions: actions,
      files: stageDropCandidates(items),
    );

// ---------- 掛到階段 ----------

/// 「掛到階段」的選項：這塊板上開著的階段。
///
/// - 週期凍結的階段列出來但不可選（寫入必然 409 `objective_closed`）；
/// - 這份檔已經掛著的階段同樣不可選。
List<StagePickOption> boardFileStageOptions(
  AppLocalizations l10n,
  BoardSnapshot snapshot,
  BoardFile file,
) =>
    [
      for (final o in snapshot.sortedObjectives)
        for (final c in snapshot.checklistsOf(o.id))
          if (c.status == 'open' && !c.isUncategorised)
            StagePickOption(
              o,
              c,
              disabledLabel: (file.isOnStage(c.id) ||
                      c.files.any((f) => f.attachmentId == file.attachmentId))
                  ? l10n.boardFilesStageHas
                  : o.frozen
                      ? l10n.boardFilesStageFrozen
                      : '',
            ),
    ];

/// 把檔案庫的一份檔掛到某個階段：挑階段 → 呼叫既有的掛接。
///
/// 凍結的週期底下的階段不可選；即使畫面是舊的、選到了，Hub 回的
/// `objective_closed` 也由 [stageFileErrorText] 講成明確的一句話。
Future<void> attachBoardFileToStage(
  BuildContext context, {
  required BoardFile file,
  required BoardSnapshot snapshot,
  required String boardId,
  required BoardActions actions,
}) async {
  final messenger = ScaffoldMessenger.maybeOf(context);
  final l10n = AppLocalizations.of(context);
  final options = boardFileStageOptions(l10n, snapshot, file);
  if (options.isEmpty) {
    messenger?.showSnackBar(SnackBar(content: Text(l10n.boardFilesNoStage)));
    return;
  }
  final picked = await showStagePickerDialog(context,
      filename: file.label, options: options);
  if (picked == null) return;
  final added = await runStageFileActionOn(
    messenger,
    () => actions.addStageFile(boardId, picked.id,
        attachmentId: file.attachmentId),
  );
  if (added == null || messenger == null || !messenger.mounted) return;
  messenger.showSnackBar(
      SnackBar(content: Text(l10n.stageFileAttached(picked.title))));
}

// ---------- 從檔案庫挑（階段素材列）----------

/// 階段素材列的「從檔案庫挑」：挑一份庫裡的檔，掛到這個階段。
///
/// 不上傳，所以**不需要房**。挑完之後不再依賴 [context] 還活著（板重建
/// 的教訓，見 [pickAndAttachStageFile]）。
Future<void> pickBoardFileForStage(
  BuildContext context, {
  required String boardId,
  required String? roomId,
  required String checklistId,
  required Set<String> attachedAttachmentIds,
  required BoardActions actions,
}) async {
  final messenger = ScaffoldMessenger.maybeOf(context);
  final picked = await showDialog<BoardFile>(
    context: context,
    builder: (_) => BoardFilePickerDialog(
      filesKey: (boardId: boardId, roomId: roomId),
      checklistId: checklistId,
      attachedAttachmentIds: attachedAttachmentIds,
    ),
  );
  if (picked == null) return;
  await runStageFileActionOn(
    messenger,
    () => actions.addStageFile(boardId, checklistId,
        attachmentId: picked.attachmentId),
  );
}

/// 挑檔案庫的檔。列出**未隱藏、且尚未掛在這個階段**的檔，可搜尋；
/// 點一列就是選它。
///
/// 搜尋字與清單都在這個 State 裡：板重新整理只會換掉清單資料，
/// 不會動到打到一半的字。
class BoardFilePickerDialog extends ConsumerStatefulWidget {
  const BoardFilePickerDialog({
    super.key,
    required this.filesKey,
    required this.checklistId,
    this.attachedAttachmentIds = const {},
  });

  final BoardFilesKey filesKey;
  final String checklistId;

  /// 這個階段目前已掛的附件 id（取自板的快照，比檔案庫的 `stages` 新）。
  final Set<String> attachedAttachmentIds;

  @override
  ConsumerState<BoardFilePickerDialog> createState() =>
      _BoardFilePickerDialogState();
}

class _BoardFilePickerDialogState extends ConsumerState<BoardFilePickerDialog> {
  final _search = TextEditingController();

  @override
  void dispose() {
    _search.dispose();
    super.dispose();
  }

  @override
  Widget build(BuildContext context) {
    final s = context.uep;
    final l10n = AppLocalizations.of(context);
    final async = ref.watch(boardFilesProvider(widget.filesKey));
    final all = async.value;
    final candidates = all == null
        ? const <BoardFile>[]
        : [
            for (final f in all)
              if (!f.hidden &&
                  f.reusable &&
                  !f.isOnStage(widget.checklistId) &&
                  !widget.attachedAttachmentIds.contains(f.attachmentId))
                f,
          ];
    final shown = [for (final f in candidates) if (f.matches(_search.text)) f];
    return AlertDialog(
      backgroundColor: s.bgCard,
      title: Text(l10n.boardFilesPickTitle,
          style: UepText.sectionTitle(color: s.inkTitle)),
      content: SizedBox(
        width: 460,
        height: 380,
        child: Column(children: [
          TextField(
            key: const ValueKey('board-file-picker-search'),
            controller: _search,
            autofocus: true,
            onChanged: (_) => setState(() {}),
            style: UepText.sans(size: 14, color: s.ink),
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
          Expanded(
            child: all == null
                ? (async.hasError
                    ? ErrorState(error: async.error!)
                    : const Center(child: CircularProgressIndicator()))
                : shown.isEmpty
                    ? Center(
                        child: Text(
                            candidates.isEmpty
                                ? l10n.boardFilesPickEmpty
                                : l10n.boardFilesNoMatch,
                            style: UepText.sans(size: 13, color: s.inkMute)))
                    : ListView(children: [
                        for (final f in shown)
                          UepTap(
                            key: ValueKey('pick-file-${f.attachmentId}'),
                            onTap: () => Navigator.of(context).pop(f),
                            child: Padding(
                              padding: const EdgeInsets.symmetric(
                                  horizontal: 4, vertical: 8),
                              child: Column(
                                crossAxisAlignment: CrossAxisAlignment.start,
                                children: [
                                  Row(children: [
                                    Icon(stageFileIcon(f.mime),
                                        size: 15, color: s.inkMute),
                                    const SizedBox(width: 8),
                                    Expanded(
                                      child: Text(f.label,
                                          style: UepText.serif(
                                              size: 13.5,
                                              color: s.ink,
                                              height: 1.5)),
                                    ),
                                    const SizedBox(width: 8),
                                    Text(f.readableSize,
                                        style: UepText.mono(
                                            size: 10, color: s.inkMute)),
                                  ]),
                                  Padding(
                                    padding: const EdgeInsets.only(
                                        left: 23, top: 4),
                                    child: BoardFileTags(file: f),
                                  ),
                                  if (f.note.isNotEmpty)
                                    Padding(
                                      padding: const EdgeInsets.only(
                                          left: 23, top: 4),
                                      child: Text(f.note,
                                          style: UepText.serif(
                                              size: 12.5,
                                              color: s.inkSoft,
                                              height: 1.5)),
                                    ),
                                ],
                              ),
                            ),
                          ),
                      ]),
          ),
        ]),
      ),
      actions: [
        UepButton(
          label: l10n.commonCancel,
          variant: UepButtonVariant.outline,
          small: true,
          onPressed: () => Navigator.of(context).pop(),
        ),
      ],
    );
  }
}

// ---------- 改顯示名與備註 ----------

/// 改一份檔的顯示名與備註。回 `null`＝取消。**現有的值要當預設帶進去**——
/// 不帶的話「編輯」實際上是「重打」。
///
/// 兩個欄位的 controller 在對話框自己的 State 裡，外面的板重建動不到它。
Future<({String displayName, String note})?> showBoardFileEditDialog(
  BuildContext context,
  BoardFile file,
) =>
    showDialog<({String displayName, String note})>(
      context: context,
      builder: (_) => _BoardFileEditDialog(file: file),
    );

class _BoardFileEditDialog extends StatefulWidget {
  const _BoardFileEditDialog({required this.file});

  final BoardFile file;

  @override
  State<_BoardFileEditDialog> createState() => _BoardFileEditDialogState();
}

class _BoardFileEditDialogState extends State<_BoardFileEditDialog> {
  late final _name = TextEditingController(text: widget.file.displayName);
  late final _note = TextEditingController(text: widget.file.note);

  @override
  void dispose() {
    _name.dispose();
    _note.dispose();
    super.dispose();
  }

  void _submit() => Navigator.of(context)
      .pop((displayName: _name.text.trim(), note: _note.text.trim()));

  Widget _field(BuildContext context,
      {required Key key,
      required TextEditingController controller,
      required String label,
      required String hint,
      bool autofocus = false,
      int maxLines = 1}) {
    final s = context.uep;
    return Column(
      crossAxisAlignment: CrossAxisAlignment.start,
      children: [
        Text(label, style: UepText.fieldLabel(color: s.inkSoft)),
        const SizedBox(height: 7),
        Container(
          decoration: BoxDecoration(
            color: s.bgSunken,
            border: Border.all(color: s.hairlineStrong),
            borderRadius: BorderRadius.circular(8),
          ),
          padding: const EdgeInsets.symmetric(horizontal: 12),
          child: TextField(
            key: key,
            controller: controller,
            autofocus: autofocus,
            maxLines: maxLines,
            minLines: 1,
            style: UepText.serif(size: 14, color: s.ink, height: 1.6),
            decoration: InputDecoration(
              isDense: true,
              border: InputBorder.none,
              hintText: hint,
              hintStyle: UepText.serif(size: 13, color: s.inkMute),
              contentPadding: const EdgeInsets.symmetric(vertical: 12),
            ),
          ),
        ),
      ],
    );
  }

  @override
  Widget build(BuildContext context) {
    final s = context.uep;
    final l10n = AppLocalizations.of(context);
    return AlertDialog(
      title: Column(
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          Text(l10n.boardFilesEdit, style: UepText.pageTitle(color: s.inkTitle)),
          const SizedBox(height: 4),
          Text(widget.file.filename,
              style: UepText.mono(size: 10.5, color: s.inkMute)),
        ],
      ),
      content: SizedBox(
        width: 420,
        child: SingleChildScrollView(
          child: Column(
            mainAxisSize: MainAxisSize.min,
            crossAxisAlignment: CrossAxisAlignment.start,
            children: [
              _field(context,
                  key: const ValueKey('board-file-edit-name'),
                  controller: _name,
                  label: l10n.boardFilesDisplayNameLabel,
                  hint: l10n.boardFilesDisplayNameHint,
                  autofocus: true),
              const SizedBox(height: 14),
              _field(context,
                  key: const ValueKey('board-file-edit-note'),
                  controller: _note,
                  label: l10n.boardFilesNoteLabel,
                  hint: l10n.stageFileNoteHint,
                  maxLines: 4),
            ],
          ),
        ),
      ),
      actions: [
        UepButton(
          label: l10n.commonCancel,
          variant: UepButtonVariant.outline,
          onPressed: () => Navigator.of(context).pop(),
        ),
        UepButton(label: l10n.commonSave, onPressed: _submit),
      ],
    );
  }
}

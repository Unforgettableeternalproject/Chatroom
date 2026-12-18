import 'dart:io';

import 'package:desktop_drop/desktop_drop.dart';
import 'package:file_picker/file_picker.dart';
import 'package:flutter/material.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';

import '../core/errors/api_exception.dart';
import '../core/platform/app_platform.dart';
import '../core/theme/uep_theme.dart';
import '../core/theme/uep_tokens.dart';
import '../l10n/l10n.dart';
import '../models/board.dart';
import '../models/stage_file.dart';
import '../state/app_providers.dart';
import '../state/board_providers.dart';
import '../state/composer_attachments.dart';
import '../state/messages_providers.dart';
import 'attachment_view.dart';
import 'reveal.dart';
import 'uep_button.dart';
import 'uep_tap.dart';

/// 階段素材（共享附件）的畫面元件。
///
/// 素材掛在**階段**上，該階段底下的卡與 run 共用——所以它的入口在階段標題
/// 列，不在某一張卡裡面。契約見階段素材契約（2026-09-17）。

/// 把素材相關的失敗講成使用者看得懂的一句話。
///
/// ⚠️ **判準是 code 與型別，不是 message 的字串比對**（api_exception 的規矩）。
/// 兩個特例值得寫死：重複掛不是錯誤而是「它已經在上面了」，403 則要講「沒有
/// 權限」而不是 Hub 那句與房間身分有關的話——素材的權限來自板與掛接房，
/// 重新加入聊天室一百次也不會改變它。
String stageFileErrorText(AppLocalizations l10n, ApiException e) {
  if (e.code == 'stage_file_exists') return l10n.stageFileAlreadyAttached;
  // 週期凍結：掛接與卸除一樣不可寫。Hub 的原話講的是「這個 objective 關著」，
  // 這裡講下一步（先打回）
  if (e.code == 'objective_closed') return l10n.boardErrorObjectiveClosed;
  // 檔案庫的 code。判準是 code，不是 message
  if (e.code == 'board_file_not_found') return l10n.boardFilesErrorNotFound;
  if (e.code == 'board_file_patch_empty') return l10n.boardFilesErrorPatchEmpty;
  if (e.code == 'stage_file_room_mismatch') {
    return l10n.boardFilesErrorRoomMismatch;
  }
  if (e is BoardAccessException ||
      e is ParticipantInvalidException ||
      e is RootTokenRequiredException ||
      e is HumanCredentialRequiredException ||
      e is NotYourAgentException) {
    return l10n.commonNoPermission;
  }
  return e.message;
}

/// 素材動作共用的執行殼。回 `null` 代表失敗，且已經對使用者說過了。
Future<T?> runStageFileAction<T>(
  BuildContext context,
  Future<T> Function() body,
) =>
    runStageFileActionOn(ScaffoldMessenger.maybeOf(context), body);

/// [runStageFileAction] 的本體，**不拿呼叫端的 context**：錯誤訊息走事先
/// 抓好的 [messenger]。body 跑的那段時間裡呼叫端的 widget 可能已經被重建
/// 掉了，而 ScaffoldMessenger 在 App 那一層，活得比它久。
Future<T?> runStageFileActionOn<T>(
  ScaffoldMessengerState? messenger,
  Future<T> Function() body,
) async {
  try {
    return await body();
  } on ApiException catch (e) {
    if (messenger == null || !messenger.mounted) return null;
    messenger.showSnackBar(SnackBar(
        content: Text(
            stageFileErrorText(AppLocalizations.of(messenger.context), e))));
    return null;
  }
}

/// 階段標題列上的素材數。**0 不顯示**——沒有素材是常態，
/// 每一列都掛一個「素材 0」只會讓真的有東西的那幾列不顯眼。
class StageFileCount extends StatelessWidget {
  const StageFileCount({super.key, required this.count});

  final int count;

  @override
  Widget build(BuildContext context) {
    final s = context.uep;
    if (count <= 0) return const SizedBox.shrink();
    return Row(mainAxisSize: MainAxisSize.min, children: [
      Icon(Icons.attach_file, size: 12, color: s.inkMute),
      const SizedBox(width: 3),
      Text(AppLocalizations.of(context).stageFileCount(count),
          style:
              UepText.mono(size: 10, color: s.inkMute, letterSpacing: 1.4)),
    ]);
  }
}

/// 依 mime 給一個圖示。**只是讓人一眼分得出哪一列是圖、哪一列是報告**，
/// 認不出來的型別就用通用檔案圖示，不要為了精準去猜副檔名。
IconData stageFileIcon(String mime) {
  if (mime.startsWith('image/')) return Icons.image_outlined;
  if (mime == 'application/pdf') return Icons.picture_as_pdf_outlined;
  if (mime.startsWith('video/')) return Icons.movie_outlined;
  if (mime.startsWith('audio/')) return Icons.audiotrack_outlined;
  if (mime.startsWith('text/')) return Icons.description_outlined;
  if (mime.contains('zip') || mime.contains('compressed')) {
    return Icons.folder_zip_outlined;
  }
  return Icons.insert_drive_file_outlined;
}

/// 展開之後的素材清單。每列一份素材，點檔名開檢視（圖片在 App 內，其餘
/// 交給系統程式），右邊一顆卸除。
class StageFilesList extends ConsumerWidget {
  const StageFilesList({
    super.key,
    required this.boardId,
    required this.checklistId,
    required this.files,
    required this.actions,
    this.participantId,
    this.useSessionKey = false,
    this.readOnly = false,
    this.onAdd,
    this.onPickFromLibrary,
  });

  /// 這塊板。**還不知道時（房軸要等第一次回應）呼叫端不要畫這個元件**。
  final String boardId;
  final String checklistId;
  final List<StageFile> files;

  /// 卸除要打 API。唯讀或還沒有身分時是 null。
  final BoardActions? actions;

  /// 房內身分。附件是房內內容，取圖要它——沒有時圖片畫佔位而不是發出
  /// 一個註定 401 的請求（同 [AttachmentView] 的理由）。
  final String? participantId;

  /// 板軸（Board Library 的 `/boards/:id`）：**那條路上沒有房、也就沒有
  /// participant**，附件要靠 `X-Session-Key` 才讀得到；只認 participant 的話
  /// 素材點開只會是「身分待定」。
  ///
  /// 房軸維持 false：那裡的 participant 只是還沒到，要的是「稍候再試」，
  /// 不是改拿另一個身分去敲門。
  ///
  /// ⚠️ 是旗標不是金鑰本身——key 要在**真的要畫**的時候才去讀
  /// [appConfigProvider]（理由見 [build] 裡那段）。
  final bool useSessionKey;
  final bool readOnly;

  /// 「新增素材」。唯讀或沒有房（附件要上傳到某一間房）時是 null，那時
  /// 空清單整個不佔版面。
  final VoidCallback? onAdd;

  /// 「從檔案庫挑」。與 [onAdd] 同一組唯讀／凍結條件，但**不需要房**：
  /// 從庫裡挑不必上傳，板軸可寫時也能用。
  final VoidCallback? onPickFromLibrary;

  @override
  Widget build(BuildContext context, WidgetRef ref) {
    // 整塊出現／消失（最後一份被卸除、或唯讀切換）時撐高收合，
    // 免得階段底下的卡片整排跳位。
    //
    // ⚠️ **不畫的時候連 provider 都不 watch**：`appConfigProvider` 在只掛
    // 板子的情境下可能根本沒被覆寫，提前 watch 會把那些畫面弄成錯誤狀態
    final show = !(files.isEmpty && onAdd == null && onPickFromLibrary == null);
    return UepExpand(
      expanded: show,
      child: show ? _list(context, ref) : const SizedBox.shrink(),
    );
  }

  Widget _list(BuildContext context, WidgetRef ref) {
    final config = ref.watch(appConfigProvider);
    final sessionKey = useSessionKey ? config.deviceKey : null;
    return Column(
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          for (final f in files)
            Padding(
              padding: const EdgeInsets.only(bottom: 6),
              child: _StageFileRow(
                file: f,
                serverUrl: config.serverUrl,
                token: config.token,
                participantId: participantId,
                sessionKey: sessionKey,
                onRemove: (readOnly || actions == null)
                    ? null
                    : () => _remove(context, f),
                onEditNote: (readOnly || actions == null)
                    ? null
                    : () => _editNote(context, f),
              ),
            ),
          // 入口留在清單底部：要加東西的人是先看過已經有什麼才決定加的。
          // 空清單不放空狀態文案——那句話佔的位置比這顆按鈕還大
          if (onAdd != null || onPickFromLibrary != null)
            Padding(
              padding: const EdgeInsets.only(top: 2),
              child: Wrap(
                crossAxisAlignment: WrapCrossAlignment.center,
                children: [
                  if (onAdd != null)
                    _addButton(
                      context,
                      onPressed: onAdd!,
                      icon: Icons.add,
                      label: AppLocalizations.of(context).stageFileAdd,
                    ),
                  if (onPickFromLibrary != null)
                    _addButton(
                      context,
                      key: const ValueKey('stage-file-pick-library'),
                      onPressed: onPickFromLibrary!,
                      icon: Icons.folder_open_outlined,
                      label: AppLocalizations.of(context).boardFilesPickFromLibrary,
                    ),
                ],
              ),
            ),
        ],
    );
  }

  Widget _addButton(
    BuildContext context, {
    Key? key,
    required VoidCallback onPressed,
    required IconData icon,
    required String label,
  }) =>
      TextButton.icon(
        key: key,
        onPressed: onPressed,
        style: TextButton.styleFrom(
          padding: const EdgeInsets.symmetric(horizontal: 8, vertical: 4),
          minimumSize: Size.zero,
          tapTargetSize: MaterialTapTargetSize.shrinkWrap,
        ),
        icon: Icon(icon, size: 14, color: context.uep.inkMute),
        label: Text(label,
            style: UepText.fieldLabel(color: context.uep.inkMute)),
      );

  Future<void> _remove(BuildContext context, StageFile f) async {
    // 卸除確認一次：素材是別人可能正在用的東西，而清單上每一列長得一樣，
    // 按錯一格與按對一格在畫面上沒有差別
    final ok = await showDialog<bool>(
      context: context,
      // 用對話框自己的 context pop：外層 context 屬於板畫面那一層 Navigator，
      // 從那裡 pop 會關掉板而不是對話框，遮罩留在原地，整個畫面變成一片灰
      builder: (dialogContext) => AlertDialog(
        title: Column(
          crossAxisAlignment: CrossAxisAlignment.start,
          children: [
            Text(AppLocalizations.of(context).stageFileRemoveTitle,
                style: UepText.sectionTitle(color: context.uep.inkTitle)),
            const SizedBox(height: 4),
            // 檔名放在標題底下：確認的那句話要短，但按錯一列的人需要看得到
            // 自己按的是哪一份
            Text(f.filename,
                style: UepText.mono(size: 10.5, color: context.uep.inkMute)),
          ],
        ),
        content: Text(
          AppLocalizations.of(context).stageFileRemoveConfirm,
          style: UepText.serif(
              size: 14, color: context.uep.inkSoft, height: 1.8),
        ),
        actions: [
          UepButton(
            label: AppLocalizations.of(context).commonCancel,
            variant: UepButtonVariant.outline,
            onPressed: () => Navigator.of(dialogContext).pop(false),
          ),
          UepButton(
              label: AppLocalizations.of(context).stageFileRemoveAction,
              onPressed: () => Navigator.of(dialogContext).pop(true)),
        ],
      ),
    );
    if (ok != true || !context.mounted) return;
    await runStageFileAction(
      context,
      () => actions!.removeStageFile(boardId, checklistId, f.id),
    );
  }

  /// 改這一列的備註。**現有那句要當預設值帶進去**——不帶的話「編輯」
  /// 實際上是「重打」，而多數時候要改的只是其中幾個字。
  Future<void> _editNote(BuildContext context, StageFile f) async {
    final note = await showStageNoteDialog(
      context,
      filename: f.filename,
      initialNote: f.note,
      editing: true,
    );
    // 取消（null）不動；空字串是「把備註清掉」，那是有意的，要送出去
    if (note == null || !context.mounted) return;
    await runStageFileAction(
      context,
      () => actions!
          .updateStageFileNote(boardId, checklistId, f.id, note: note),
    );
  }
}

class _StageFileRow extends ConsumerWidget {
  const _StageFileRow({
    required this.file,
    required this.serverUrl,
    required this.token,
    required this.participantId,
    required this.sessionKey,
    required this.onRemove,
    required this.onEditNote,
  });

  final StageFile file;
  final String serverUrl;
  final String token;
  final String? participantId;
  final String? sessionKey;
  final VoidCallback? onRemove;

  /// 改備註。與 [onRemove] 同一組條件：唯讀或沒有動作時是 null。
  final VoidCallback? onEditNote;

  @override
  Widget build(BuildContext context, WidgetRef ref) {
    final s = context.uep;
    return Column(
      crossAxisAlignment: CrossAxisAlignment.start,
      children: [
        Row(
          crossAxisAlignment: CrossAxisAlignment.center,
          children: [
            Icon(stageFileIcon(file.mime), size: 15, color: s.inkMute),
            const SizedBox(width: 8),
            // 檔名就是開啟的入口：檢視與下載整組沿用訊息附件那份
            // （[openAttachmentPreview]）——素材與附件在使用者眼裡是同一種
            // 東西，兩套實作會長出兩種行為
            Flexible(
              child: UepTap(
                onTap: () => openAttachmentPreview(
                  context,
                  ref,
                  attachment: file.asAttachment,
                  serverUrl: serverUrl,
                  token: token,
                  participantId: participantId,
                  sessionKey: sessionKey,
                ),
                child: Padding(
                  padding: const EdgeInsets.symmetric(vertical: 2),
                  child: Text(
                    file.filename,
                    style: UepText.serif(size: 13.5, color: s.ink, height: 1.5),
                    overflow: TextOverflow.ellipsis,
                  ),
                ),
              ),
            ),
            const SizedBox(width: 10),
            Text(file.readableSize,
                style: UepText.mono(
                    size: 10, color: s.inkMute, letterSpacing: 1.1)),
            if (file.addedByName.isNotEmpty) ...[
              const SizedBox(width: 8),
              Text(
                  AppLocalizations.of(context)
                      .stageFileAddedBy(file.addedByName),
                  style: UepText.mono(size: 10, color: s.inkMute)),
            ],
            if (onEditNote != null)
              IconButton(
                tooltip: AppLocalizations.of(context).stageFileEditNote,
                visualDensity: VisualDensity.compact,
                onPressed: onEditNote,
                icon: Icon(Icons.edit_note, size: 16, color: s.inkMute),
              ),
            if (onRemove != null)
              IconButton(
                tooltip: AppLocalizations.of(context).stageFileRemoveTooltip,
                visualDensity: VisualDensity.compact,
                onPressed: onRemove,
                icon: Icon(Icons.link_off, size: 15, color: s.inkMute),
              ),
          ],
        ),
        // note 是「這份素材是什麼」。沒有的話這一行整個不出現——空白的
        // 一行會讓清單看起來每一列都少了東西
        if (file.note.isNotEmpty)
          Padding(
            padding: const EdgeInsets.only(left: 23, top: 1),
            child: Text(file.note,
                style: UepText.serif(size: 13, color: s.inkSoft, height: 1.6)),
          ),
      ],
    );
  }
}

/// 階段列的「加素材」：選檔 → 上傳到目前這間房 → 掛上階段。
///
/// 🔴 **要有房才做得到**：附件是房內資源（`POST /api/rooms/{rid}/attachments`），
/// 而 Board Library 那條路徑上連上傳到哪間房都答不出來。呼叫端在沒有房時
/// 不要畫這顆按鈕。
///
/// 🔴 **選好檔之後就不再依賴 [context] 還活著。** 板的 provider 依賴一動
/// （WS 水位、房間詳情每 20 秒刷新）就會重拉，呼叫端那一層可能在檔案對話框
/// 開著時被整個換掉。這裡原本每一步都 `if (!context.mounted) return`——
/// 結果是使用者選好的檔**靜默消失**，連一句失敗都沒有（2026-09-29）。
/// 所以要用的東西（provider 容器、訊息列）在選檔前先拿好。
Future<void> pickAndAttachStageFile(
  BuildContext context, {
  required String boardId,
  required String checklistId,
  required String roomId,
  required BoardActions actions,
  @visibleForTesting Future<List<PlatformFile>> Function()? pickFiles,
}) async {
  // file_picker 12 起 pickFiles 是靜態方法，取消時回空 list 而不是 null，
  // 而且預設就是多選——選了三個檔案，這裡就要問三次、掛三次
  final container = ProviderScope.containerOf(context, listen: false);
  final messenger = ScaffoldMessenger.maybeOf(context);
  final picked = await (pickFiles ?? FilePicker.pickFiles)();
  if (picked.isEmpty) return;

  String note = '';
  // 備註對話框要 context。呼叫端已經不在時**跳過備註、照樣掛上**：備註
  // 之後在清單上補得回來（編輯鈕），選好的檔丟了就只能重選
  if (shouldAskStageNote(picked.length) && context.mounted) {
    final answer = await showStageNoteDialog(context, filename: picked.first.name);
    // 取消就是整批都反悔了
    if (answer == null) return;
    note = answer;
  }

  await attachStageFilePaths(
    container: container,
    messenger: messenger,
    boardId: boardId,
    checklistId: checklistId,
    roomId: roomId,
    actions: actions,
    files: [
      for (final f in picked)
        if (f.path != null) (path: f.path!, name: f.name),
    ],
    note: note,
  );
}

/// 路徑清單 → 上傳到房 → 掛上階段。選檔與拖放共用這一條，錯誤提示照舊。
Future<void> attachStageFilePaths({
  required ProviderContainer container,
  required ScaffoldMessengerState? messenger,
  required String boardId,
  required String checklistId,
  required String roomId,
  required BoardActions actions,
  required List<({String path, String name})> files,
  String note = '',
}) =>
    uploadRoomFilePaths(
      container: container,
      messenger: messenger,
      roomId: roomId,
      files: files,
      // 上傳之後的下一步：掛上階段
      afterUpload: (attachmentId) => actions.addStageFile(
        boardId,
        checklistId,
        attachmentId: attachmentId,
        note: note,
      ),
    );

/// 路徑清單 → 上傳到房 → 交給 [afterUpload]。**階段素材與檔案庫共用這一條**：
/// 差別只在上傳之後做什麼（掛上階段，或登記進檔案庫而不掛階段）。
///
/// 逐檔序列處理，不是只吃第一個：一次選多個檔案時，前面那份少掉的不是
/// 上傳失敗，是後面的檔案從來沒被送出去過。
Future<void> uploadRoomFilePaths({
  required ProviderContainer container,
  required ScaffoldMessengerState? messenger,
  required String roomId,
  required List<({String path, String name})> files,
  required Future<Object?> Function(String attachmentId) afterUpload,
}) async {
  for (final file in files) {
    // 這一份失敗（重複、沒權限……）[runStageFileAction] 已經說過話了，
    // 不能讓它擋住其餘檔案——選了五個檔案，其中一個已經掛過，不該讓剩下
    // 四個因此連送都沒送出去
    await runStageFileActionOn(messenger, () async {
      final identity = await container.read(identityProvider(roomId).future);
      final uploaded = await container.read(attachmentsApiProvider).uploadPath(
            roomId,
            participantId: identity.participantId,
            path: file.path,
            filename: file.name,
            mime: ComposerAttachmentDrafts.guessMime(file.name),
          );
      return afterUpload(uploaded.id);
    });
  }
}

/// 拖進來的項目裡留下「讀得到的一般檔案」：資料夾、已不存在或讀不到的
/// 一律略過，不讓整批失敗。
List<({String path, String name})> stageDropCandidates(
    Iterable<DropItem> items) {
  final out = <({String path, String name})>[];
  for (final item in items) {
    try {
      if (item is DropItemDirectory) continue;
      if (FileSystemEntity.typeSync(item.path) != FileSystemEntityType.file) {
        continue;
      }
      out.add((path: item.path, name: item.name));
    } on FileSystemException {
      continue;
    }
  }
  return out;
}

/// 把拖進階段的檔案掛上去。和 [pickAndAttachStageFile] 一樣，開頭就把
/// provider 容器與訊息列拿好，之後不再依賴 [context] 還活著。
/// 拖放不問備註（一次可能很多個檔；備註之後在清單上補）。
Future<void> dropAttachStageFiles(
  BuildContext context, {
  required String boardId,
  required String checklistId,
  required String roomId,
  required BoardActions actions,
  required List<DropItem> items,
}) {
  return attachStageFilePaths(
    container: ProviderScope.containerOf(context, listen: false),
    messenger: ScaffoldMessenger.maybeOf(context),
    boardId: boardId,
    checklistId: checklistId,
    roomId: roomId,
    actions: actions,
    files: stageDropCandidates(items),
  );
}

/// 階段區段的 OS 檔案拖放落點。
///
/// [onDrop] 為 `null`（凍結、唯讀、沒有房等不能新增素材）或不是桌面平台時
/// **不掛** DropTarget，也不畫高亮。懸停高亮用 info 藍，和搬卡的金色分開；
/// 兩者是不同的包層，可同時存在。
class StageFileDropTarget extends StatefulWidget {
  const StageFileDropTarget({
    super.key,
    required this.onDrop,
    required this.child,
  });

  final void Function(List<DropItem> items)? onDrop;
  final Widget child;

  @override
  State<StageFileDropTarget> createState() => _StageFileDropTargetState();
}

class _StageFileDropTargetState extends State<StageFileDropTarget> {
  bool _hot = false;

  @override
  Widget build(BuildContext context) {
    final onDrop = widget.onDrop;
    if (onDrop == null || !supportsDesktopFileDrop) return widget.child;
    return DropTarget(
      onDragEntered: (_) => setState(() => _hot = true),
      onDragExited: (_) => setState(() => _hot = false),
      onDragDone: (d) {
        setState(() => _hot = false);
        onDrop(d.files);
      },
      child: DecoratedBox(
        decoration: BoxDecoration(
          color: _hot ? UepColors.info.withValues(alpha: .08) : null,
          border: Border.all(
            color: _hot ? UepColors.info : Colors.transparent,
            width: 2,
          ),
        ),
        child: widget.child,
      ),
    );
  }
}

/// 一次選了幾個檔就決定要不要問備註：**只有一個檔才問**。
///
/// 多檔逐個問的話，選了八個檔就是連開八次對話框，而那時使用者要的只是
/// 「把這批掛上去」——備註之後在清單上逐列補（[StageFilesList] 的編輯鈕）。
bool shouldAskStageNote(int pickedCount) => pickedCount == 1;

/// 問一句「這份素材是什麼」。**可以留白**——逼人寫一句話才掛得上去，
/// 結果會是一堆「圖」「log」，那比空的還糟。
///
/// [initialNote] 有值時是在改既有的備註：預設值要帶進去，不然「編輯」
/// 會變成每次都從空白重打。
///
/// 回 `null` 代表取消，回空字串代表留白。
Future<String?> showStageNoteDialog(
  BuildContext context, {
  required String filename,
  String? stageTitle,
  String initialNote = '',
  bool editing = false,
}) {
  final controller = TextEditingController(text: initialNote);
  return showDialog<String>(
    context: context,
    builder: (dialogContext) {
      final s = dialogContext.uep;
      void submit() =>
          Navigator.of(dialogContext).pop(controller.text.trim());
      return AlertDialog(
        title: Column(
          crossAxisAlignment: CrossAxisAlignment.start,
          children: [
            Text(
                editing
                    ? AppLocalizations.of(dialogContext).stageFileEditNote
                    : AppLocalizations.of(dialogContext).stageFileAddTitle,
                style: UepText.pageTitle(color: s.inkTitle)),
            const SizedBox(height: 4),
            Text(stageTitle == null ? filename : '$filename › $stageTitle',
                style: UepText.mono(size: 10.5, color: s.inkMute)),
          ],
        ),
        content: SizedBox(
          width: 420,
          child: Column(
            crossAxisAlignment: CrossAxisAlignment.start,
            mainAxisSize: MainAxisSize.min,
            children: [
              Text(AppLocalizations.of(dialogContext).stageFileNoteLabel,
                  style: UepText.fieldLabel(color: s.inkSoft)),
              const SizedBox(height: 7),
              Container(
                decoration: BoxDecoration(
                  color: s.bgSunken,
                  border: Border.all(color: s.hairlineStrong),
                  borderRadius: BorderRadius.circular(8),
                ),
                padding: const EdgeInsets.symmetric(horizontal: 12),
                child: TextField(
                  controller: controller,
                  autofocus: true,
                  onSubmitted: (_) => submit(),
                  style: UepText.serif(size: 14, color: s.ink, height: 1.6),
                  decoration: InputDecoration(
                    isDense: true,
                    border: InputBorder.none,
                    hintText:
                        AppLocalizations.of(dialogContext).stageFileNoteHint,
                    hintStyle: UepText.serif(size: 13, color: s.inkMute),
                    contentPadding:
                        const EdgeInsets.symmetric(vertical: 12),
                  ),
                ),
              ),
            ],
          ),
        ),
        actions: [
          UepButton(
            label: AppLocalizations.of(dialogContext).commonCancel,
            variant: UepButtonVariant.outline,
            onPressed: () => Navigator.of(dialogContext).pop(),
          ),
          UepButton(
              label: editing
                  ? AppLocalizations.of(dialogContext).commonSave
                  : AppLocalizations.of(dialogContext).stageFileAttach,
              onPressed: submit),
        ],
      );
    },
  );
}

/// 挑階段對話框的一個選項。[disabledLabel] 非空＝列出來但不可選，並說明為什麼。
class StagePickOption {
  const StagePickOption(this.objective, this.checklist, {this.disabledLabel = ''});

  final BoardObjective objective;
  final BoardChecklist checklist;
  final String disabledLabel;
}

/// 挑一個階段。取消回 null。「加到階段」與檔案庫的「掛到階段」共用。
Future<BoardChecklist?> showStagePickerDialog(
  BuildContext context, {
  required String filename,
  required List<StagePickOption> options,
}) {
  return showDialog<BoardChecklist>(
    context: context,
    builder: (dialogContext) {
      final s = dialogContext.uep;
      return AlertDialog(
        title: Column(
          crossAxisAlignment: CrossAxisAlignment.start,
          children: [
            Text(AppLocalizations.of(dialogContext).stageFilePickStageTitle,
                style: UepText.pageTitle(color: s.inkTitle)),
            const SizedBox(height: 4),
            Text(filename, style: UepText.mono(size: 10.5, color: s.inkMute)),
          ],
        ),
        content: SizedBox(
          width: 420,
          child: SingleChildScrollView(
            child: Column(
              crossAxisAlignment: CrossAxisAlignment.start,
              mainAxisSize: MainAxisSize.min,
              children: [
                for (final opt in options)
                  UepTap(
                    onTap: opt.disabledLabel.isNotEmpty
                        ? null
                        : () => Navigator.of(dialogContext).pop(opt.checklist),
                    child: Padding(
                      padding: const EdgeInsets.symmetric(vertical: 9),
                      child: Column(
                        crossAxisAlignment: CrossAxisAlignment.start,
                        children: [
                          Text(opt.checklist.title,
                              style: UepText.sans(
                                  size: 14,
                                  weight: FontWeight.w600,
                                  color: opt.disabledLabel.isNotEmpty
                                      ? s.inkMute
                                      : s.ink)),
                          // 階段名字在不同週期底下會重複（「測試」「收尾」），
                          // 只列階段的話挑的人分不出是哪一個
                          Text(
                              opt.disabledLabel.isEmpty
                                  ? opt.objective.title
                                  : '${opt.objective.title} · ${opt.disabledLabel}',
                              style:
                                  UepText.mono(size: 10.5, color: s.inkMute)),
                        ],
                      ),
                    ),
                  ),
              ],
            ),
          ),
        ),
        actions: [
          UepButton(
            label: AppLocalizations.of(dialogContext).commonCancel,
            variant: UepButtonVariant.outline,
            onPressed: () => Navigator.of(dialogContext).pop(),
          ),
        ],
      );
    },
  );
}

/// 訊息附件的「加到階段」：挑這間房掛著的板底下**還開著的**階段。
///
/// 收尾／取消的階段不列出來——掛上去也不會有人看到它，而那時使用者已經
/// 以為交代完了。
Future<void> showAddToStageDialog(
  BuildContext context,
  WidgetRef ref, {
  required String roomId,
  required String attachmentId,
  required String filename,
}) async {
  final snapshot = ref.read(boardProvider(roomId)).value;
  final boardId = ref.read(boardCacheProvider.notifier).boardIdOf(roomId);
  final stages = <(BoardObjective, BoardChecklist)>[
    if (snapshot != null)
      for (final o in snapshot.sortedObjectives)
        for (final c in snapshot.checklistsOf(o.id))
          if (c.status == 'open' && !c.isUncategorised) (o, c),
  ];

  if (snapshot == null || boardId == null || stages.isEmpty) {
    ScaffoldMessenger.of(context).showSnackBar(
      SnackBar(
          content:
              Text(AppLocalizations.of(context).stageFileNoOpenStage)),
    );
    return;
  }

  final picked = await showStagePickerDialog(
    context,
    filename: filename,
    options: [for (final (o, c) in stages) StagePickOption(o, c)],
  );
  if (picked == null || !context.mounted) return;

  final note = await showStageNoteDialog(context,
      filename: filename, stageTitle: picked.title);
  if (note == null || !context.mounted) return;

  // 失敗時 [runStageFileAction] 已經說過話了，回 null——**那時不可以再報
  // 一次成功**，兩句話會同時停在畫面上，而後說的那句是錯的
  final added = await runStageFileAction(
    context,
    () => ref.read(boardActionsProvider(roomId)).addStageFile(
          boardId,
          picked.id,
          attachmentId: attachmentId,
          note: note,
        ),
  );
  if (added == null || !context.mounted) return;
  ScaffoldMessenger.of(context).showSnackBar(
    SnackBar(
        content: Text(
            AppLocalizations.of(context).stageFileAttached(picked.title))),
  );
}

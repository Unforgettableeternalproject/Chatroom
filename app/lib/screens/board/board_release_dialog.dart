import 'package:flutter/material.dart';

import '../../core/errors/api_exception.dart';
import '../../core/theme/uep_theme.dart';
import '../../core/theme/uep_tokens.dart';
import '../../l10n/l10n.dart';
import '../../models/release.dart';
import '../../state/board_providers.dart';
import '../../core/host_reason.dart';
import '../../widgets/host_reason.dart';
import '../../widgets/uep_button.dart';
import '../../widgets/uep_tap.dart';
import 'board_action_feedback.dart' show releaseCodeMessage;

/// 確認週期，順便上板（C6）。
///
/// ## 為什麼確認要先問一次 Hub
///
/// 「這個週期改過哪些 repo」只有 Hub 算得出來（run 的 git 欄位），「那個
/// repo 的穩定分支是什麼」只有線上的執行器知道。所以對話框一開就打一次
/// `release/candidates`：**`possible` 為 false 就完全不顯示上板那一段**——
/// 畫一個必定被 Hub 擋下來的開關，只是讓人多按一次。
///
/// ## 候選拿不到不擋確認
///
/// 確認週期本來就不需要上板。候選失敗時上面寫一句為什麼，確認照樣按得下去
/// （送出的 body 不帶 `release`）。
///
/// ## verify 與 release 是同一筆請求
///
/// 兩件事要嘛一起成立要嘛都不發生（Hub 端同一交易）。分兩次送的話，會出現
/// 「已確認但沒上板」而畫面上看不出缺了哪一步。
Future<void> showObjectiveVerifyDialog(
  BuildContext context, {
  required BoardActions actions,
  required String objectiveId,
}) =>
    showDialog<void>(
      context: context,
      builder: (_) =>
          _VerifyDialog(actions: actions, objectiveId: objectiveId),
    );

/// 已確認（verified／done）的週期補上板。
///
/// 重用確認對話框的候選清單與表單，但送出走 `createRelease`、不動週期
/// 狀態：給 verified 但從沒上板過的週期補一次上板。
Future<void> showObjectiveReleaseDialog(
  BuildContext context, {
  required BoardActions actions,
  required String objectiveId,
}) =>
    showDialog<void>(
      context: context,
      builder: (_) => _VerifyDialog(
          actions: actions,
          objectiveId: objectiveId,
          releaseOnly: true),
    );

/// ## 挑選上板（候選回 `mode: "pick"`）
///
/// 候選多帶一份階段清單，畫面在既有 repo 表單**之上**加一段「要上板的階段」：
/// 可上的（pending／partial）預設全勾，已上板與不上板的列出來但不可勾。
/// 要送的 repo 由勾選決定——**勾選階段有待上板 commit 的 repo 自動納入、
/// 不給取消**（少帶一個 repo 就是 Hub 的 409 `release_repo_missing`）；
/// 沒有待上板 commit 的 repo 不列。舊模式（候選沒有 `mode`）完全維持原樣。
///
/// 勾選與展開都放在這個 State 裡，候選只在開啟時載一次：板重拉不會重建
/// 對話框，使用者勾到一半的東西不會被吃掉。
class _VerifyDialog extends StatefulWidget {
  const _VerifyDialog({
    required this.actions,
    required this.objectiveId,
    this.releaseOnly = false,
  });

  final BoardActions actions;
  final String objectiveId;

  /// true＝只上板：不確認週期，開關固定開著。
  final bool releaseOnly;

  @override
  State<_VerifyDialog> createState() => _VerifyDialogState();
}

class _VerifyDialogState extends State<_VerifyDialog> {
  ReleaseCandidates? _candidates;
  bool _loading = true;

  /// 候選拿不到的那一筆。**存例外不存字串**：要講哪句話得看 `code`，而
  /// 文字跟著語言走——在 `setState` 裡就把話定下來的話，切語言之後它不會變。
  ApiException? _loadFailure;
  bool _busy = false;
  String? _error;

  /// 上板總開關。預設關——確認週期是常態，上板是額外決定。
  late bool _release = widget.releaseOnly;

  /// repo 名 → 有沒有勾。
  final _picked = <String, bool>{};

  /// repo 名 → 來源分支欄。
  final _sources = <String, TextEditingController>{};

  final _tag = TextEditingController();

  /// 同名 tag 被擋、而使用者不強推時，tag 欄旁的短錯誤。改 tag 就清掉。
  bool _tagTaken = false;

  /// 挑選模式：被勾的階段 id。載入時預設全勾可上的那些。
  final _stagePicked = <String>{};

  /// 挑選模式：展開看 commit 的階段。
  final _stageOpen = <String>{};

  @override
  void initState() {
    super.initState();
    _load();
  }

  @override
  void dispose() {
    for (final c in _sources.values) {
      c.dispose();
    }
    _tag.dispose();
    super.dispose();
  }

  Future<void> _load() async {
    try {
      final got = await widget.actions.releaseCandidates(widget.objectiveId);
      if (!mounted) return;
      setState(() {
        _candidates = got;
        _loading = false;
        for (final repo in got?.repos ?? const <ReleaseRepoCandidate>[]) {
          // 預設納入有穩定分支的那些；沒設的不可勾
          _picked[repo.name] = repo.eligible;
          _sources[repo.name] =
              TextEditingController(text: repo.defaultSource);
        }
        for (final st in got?.stages ?? const <ReleaseStage>[]) {
          if (st.selectable) _stagePicked.add(st.checklistId);
        }
      });
    } on ApiException catch (e) {
      if (!mounted) return;
      setState(() {
        _loading = false;
        _loadFailure = e;
      });
    }
  }

  /// 候選失敗那一行要說的話。
  ///
  /// **「房間已封存」不是這裡該講的事**：候選打的是板背後那間工作房，房沒
  /// 封存、或根本沒綁工作區時 Hub 回的都是它自己那套話。原樣轉述的話，看的
  /// 人會去找一個他根本沒封存過的房間。這兩種都收斂成同一句——對他而言
  /// 下一步是一樣的：把板掛到綁了工作區的房上。
  String _loadErrorText(AppLocalizations l10n, ApiException e) =>
      (e is RoomArchivedException || e.code == 'workspace_not_bound')
          ? l10n.boardReleaseNoWorkspaceRoom
          : e.message;

  List<ReleaseRepoCandidate> get _repos => _candidates?.repos ?? const [];

  /// 上板區塊該不該出現：Hub 說可以，而且真的有候選。
  bool get _releasable => (_candidates?.possible ?? false) && _repos.isNotEmpty;

  /// `possible` 為 false 時，要不要多講一句「換個地方按」。
  ///
  /// 只有 `board_axis`（從板分頁進來）與 `not_ops_room_member`（人不在那間
  /// 工作房）值得講：這兩種**換個地方按就成立**。其餘（例如
  /// `workspace_not_bound`）維持完全不畫上板區——講了也沒有當場做得到的
  /// 下一步。
  bool get _showOpsRoomHint {
    final c = _candidates;
    if (c == null || c.possible) return false;
    return c.reason == 'board_axis' || c.reason == 'not_ops_room_member';
  }

  bool get _pick => _candidates?.isPick ?? false;

  /// 列在清單裡的階段。`none`（沒有東西可上）不列：講「無變更」沒有下一步。
  List<ReleaseStage> get _listedStages => [
        for (final st in _candidates?.stages ?? const <ReleaseStage>[])
          if (st.state != 'none') st,
      ];

  /// 現在勾著、而且真的還能上的階段（依階段順序）。
  List<ReleaseStage> get _pickedStages => [
        for (final st in _candidates?.stages ?? const <ReleaseStage>[])
          if (st.selectable && _stagePicked.contains(st.checklistId)) st,
      ];

  /// 勾選階段裡有待上板 commit 的 repo → 顆數。這些 repo 一定要送。
  Map<String, int> get _neededRepos {
    final out = <String, int>{};
    for (final st in _pickedStages) {
      for (final r in st.repos) {
        final n = r.pendingCount;
        if (n > 0) out[r.name] = (out[r.name] ?? 0) + n;
      }
    }
    return out;
  }

  /// 要畫的 repo 列：舊模式是全部候選；挑選模式只有勾選階段需要的。
  /// 候選裡找不到的 repo 補一列不可勾的，讓人看得到缺了誰。
  List<ReleaseRepoCandidate> get _shownRepos {
    if (!_pick) return _repos;
    final need = _neededRepos;
    final known = {for (final r in _repos) r.name};
    return [
      for (final r in _repos)
        if (need.containsKey(r.name)) r,
      for (final n in need.keys)
        if (!known.contains(n)) ReleaseRepoCandidate(name: n),
    ];
  }

  /// 挑選模式但執行器太舊：不讓送。
  bool get _runnerUnsupported =>
      _pick && !(_candidates?.pickSupported ?? true);

  /// 挑選模式送不出去的原因；null＝可以送。
  String? _pickProblem(AppLocalizations l10n) {
    if (_runnerUnsupported) return l10n.boardReleaseRunnerUnsupported;
    if (_pickedStages.isEmpty) return l10n.boardReleaseNoStage;
    for (final r in _shownRepos) {
      if (!r.eligible) return l10n.boardReleaseRepoNotEligible;
      if ((_sources[r.name]?.text.trim() ?? '').isEmpty) {
        return l10n.boardReleaseSourceRequired;
      }
    }
    return null;
  }

  ReleaseRequest? _request() {
    if (!_release || !_releasable) return null;
    if (_pick) {
      if (_pickedStages.isEmpty) return null;
      return ReleaseRequest(
        repos: [
          for (final r in _shownRepos)
            if (r.eligible &&
                (_sources[r.name]?.text.trim() ?? '').isNotEmpty)
              ReleaseRepoSelection(
                  name: r.name, sourceBranch: _sources[r.name]!.text.trim()),
        ],
        tag: _tag.text.trim(),
        stages: [for (final st in _pickedStages) st.checklistId],
      );
    }
    final picked = <ReleaseRepoSelection>[];
    for (final repo in _repos) {
      if (!repo.eligible || _picked[repo.name] != true) continue;
      final source = _sources[repo.name]?.text.trim() ?? '';
      if (source.isEmpty) continue;
      picked.add(
          ReleaseRepoSelection(name: repo.name, sourceBranch: source));
    }
    return picked.isEmpty ? null : ReleaseRequest(repos: picked, tag: _tag.text.trim());
  }

  Future<void> _submit() async {
    if (_busy) return;
    final l10n = AppLocalizations.of(context);
    final problem = (_release && _releasable && _pick) ? _pickProblem(l10n) : null;
    if (problem != null) {
      setState(() => _error = problem);
      return;
    }
    final release = _request();
    // 開了上板卻一個都沒勾（或分支空著）＝這一步的意思講不出來，先問清楚
    if (_release && _releasable && release == null) {
      setState(() => _error = l10n.boardReleaseNoRepo);
      return;
    }
    // 主持人模式：確認週期前問一次理由（補上板不問）
    var reason = '';
    if (!widget.releaseOnly) {
      final asked = await askHostReason(context,
          title: l10n.hostReasonVerifyObjectiveTitle);
      if (asked == null || !mounted) return;
      reason = asked;
    }
    setState(() {
      _busy = true;
      _error = null;
    });
    if (widget.releaseOnly && release == null) {
      // 沒有候選可送（_request 為 null）：沒東西能上板
      setState(() {
        _busy = false;
        _error = l10n.boardReleaseNoRepo;
      });
      return;
    }
    Future<void> send(ReleaseRequest? r) => widget.releaseOnly
        ? widget.actions.createRelease(widget.objectiveId, r!)
        : runWithHostReason(
            reason,
            () => widget.actions
                .verifyObjective(widget.objectiveId, release: r),
          );
    try {
      try {
        await send(release);
      } on ApiException catch (e) {
        // 同名 tag：問一次要不要強推。確認就用同一份請求加 move_tag 重送，
        // 重送再失敗走下面一般的錯誤處理
        if (e.code != 'release_tag_exists' || release == null) rethrow;
        if (!mounted) return;
        final move = await _confirmMoveTag(release.tag);
        if (!mounted) return;
        if (move != true) {
          setState(() {
            _busy = false;
            _tagTaken = true;
          });
          return;
        }
        await send(release.withMoveTag());
      }
      if (mounted) Navigator.of(context).pop();
    } on ApiException catch (e) {
      if (!mounted) return;
      setState(() {
        _busy = false;
        _error = _messageFor(e);
      });
    }
  }

  /// 「這個 tag 用過了，要移過來嗎」。主要鈕是破壞性樣式（強推）。
  Future<bool?> _confirmMoveTag(String tag) {
    final s = context.uep;
    final l10n = AppLocalizations.of(context);
    return showDialog<bool>(
      context: context,
      builder: (ctx) => AlertDialog(
        backgroundColor: s.bgCard,
        title: Text(l10n.boardReleaseTagExistsTitle,
            style: UepText.sectionTitle(color: s.inkTitle)),
        content: SizedBox(
          width: 420,
          child: Text(l10n.boardReleaseTagExistsBody(tag),
              style: UepText.serif(size: 14, color: s.inkSoft, height: 1.6)),
        ),
        actions: [
          UepButton(
            label: l10n.commonCancel,
            variant: UepButtonVariant.outline,
            small: true,
            onPressed: () => Navigator.of(ctx).pop(false),
          ),
          UepButton(
            label: l10n.boardReleaseTagMove,
            variant: UepButtonVariant.danger,
            small: true,
            onPressed: () => Navigator.of(ctx).pop(true),
          ),
        ],
      ),
    );
  }

  /// 上板那幾個碼要講得出「現在怎麼了」。其餘一律用 Hub 的原話——
  /// 它知道為什麼被拒絕，我們只知道被拒絕了。
  String _messageFor(ApiException e) {
    final l10n = AppLocalizations.of(context);
    return switch (e.code) {
      'objective_not_verified' => l10n.boardReleaseNotVerified,
      'release_in_progress' => l10n.boardReleaseInProgress,
      'release_repo_not_eligible' => l10n.boardReleaseRepoNotEligible,
      'release_requires_ops_room' => l10n.boardReleaseOpsRoomOnly,
      _ => releaseCodeMessage(l10n, e) ?? e.message,
    };
  }

  @override
  Widget build(BuildContext context) {
    final s = context.uep;
    final l10n = AppLocalizations.of(context);
    final only = widget.releaseOnly;
    return AlertDialog(
      backgroundColor: s.bgCard,
      title: Text(only ? l10n.opsRelease : l10n.boardVerifyTitle,
          style: UepText.sectionTitle(color: s.inkTitle)),
      content: SizedBox(
        width: 460,
        child: SingleChildScrollView(
          child: Column(
            mainAxisSize: MainAxisSize.min,
            crossAxisAlignment: CrossAxisAlignment.start,
            children: [
              if (!only)
                Text(l10n.boardVerifyExplain,
                    style: UepText.serif(
                        size: 13, color: s.inkMute, height: 1.55)),
              if (_loading) ...[
                const SizedBox(height: 12),
                Text(l10n.commonLoading,
                    style: UepText.serif(size: 13, color: s.inkMute)),
              ],
              if (_loadFailure != null) ...[
                const SizedBox(height: 12),
                Text(l10n.boardReleaseCandidatesFailed(
                        _loadErrorText(l10n, _loadFailure!)),
                    style:
                        UepText.serif(size: 13, color: s.inkMute, height: 1.5)),
              ],
              if (_showOpsRoomHint) ...[
                const SizedBox(height: 12),
                Text(l10n.boardReleaseOpsRoomOnly,
                    style:
                        UepText.serif(size: 13, color: s.inkMute, height: 1.5)),
              ],
              if (_releasable && only) ..._releaseBody(s, l10n),
              if (_releasable && !only) ...[
                const SizedBox(height: 6),
                Row(
                  children: [
                    Expanded(
                      child: Text(l10n.boardReleaseToggle,
                          style:
                              UepText.sans(size: 13.5, color: s.inkTitle)),
                    ),
                    Switch(
                      value: _release,
                      activeThumbColor: UepColors.gold,
                      activeTrackColor:
                          UepColors.gold.withValues(alpha: .28),
                      materialTapTargetSize:
                          MaterialTapTargetSize.shrinkWrap,
                      onChanged: _busy
                          ? null
                          : (v) => setState(() => _release = v),
                    ),
                  ],
                ),
                if (_release) ..._releaseBody(s, l10n),
              ],
              if (_error != null) ...[
                const SizedBox(height: 10),
                Text(_error!,
                    style: UepText.sans(
                        size: 13, color: UepColors.error, height: 1.45)),
              ],
            ],
          ),
        ),
      ),
      actions: [
        UepButton(
          label: l10n.commonCancel,
          variant: UepButtonVariant.outline,
          small: true,
          onPressed: _busy ? null : () => Navigator.of(context).pop(),
        ),
        UepButton(
          label: only ? l10n.opsRelease : l10n.boardObjectiveVerify,
          small: true,
          // 只上板時沒有候選就沒東西可送
          onPressed: (_busy ||
                  _loading ||
                  (only && !_releasable) ||
                  // 挑選模式：要上板卻沒勾任何階段，或執行器太舊
                  (_pick &&
                      _release &&
                      _releasable &&
                      (_pickedStages.isEmpty || _runnerUnsupported)))
              ? null
              : _submit,
        ),
      ],
    );
  }

  List<Widget> _releaseBody(UepSurface s, AppLocalizations l10n) {
    final settings = _candidates?.settings ?? const ReleaseSettings();
    return [
      const SizedBox(height: 4),
      if (_runnerUnsupported)
        Padding(
          padding: const EdgeInsets.only(bottom: 8),
          child: Text(l10n.boardReleaseRunnerUnsupported,
              style: UepText.serif(
                  size: 12.5, color: UepColors.error, height: 1.5)),
        ),
      if (_pick) ..._stageSection(s, l10n),
      Text(
          l10n.boardReleaseMergeMethod(
              _mergeMethodLabel(l10n, settings.mergeMethod)),
          style: UepText.serif(size: 12.5, color: s.inkMute)),
      const SizedBox(height: 8),
      for (final repo in _shownRepos) _repoRow(s, l10n, repo),
      const SizedBox(height: 8),
      TextField(
        key: const ValueKey('release-tag'),
        controller: _tag,
        enabled: !_busy,
        onChanged: (_) {
          if (_tagTaken) setState(() => _tagTaken = false);
        },
        style: UepText.sans(size: 14, color: s.ink),
        decoration: InputDecoration(
          isDense: true,
          border: const OutlineInputBorder(),
          errorText: _tagTaken ? l10n.boardReleaseTagTaken : null,
          labelText: l10n.boardReleaseTag,
          hintText: l10n.boardReleaseTagHint,
          hintStyle: UepText.sans(size: 13.5, color: s.inkMute),
        ),
      ),
    ];
  }

  /// 階段清單、依賴提示與兩行警示。
  List<Widget> _stageSection(UepSurface s, AppLocalizations l10n) {
    final c = _candidates!;
    final warn = UepText.serif(size: 12, color: UepColors.gold, height: 1.5);
    return [
      Text(l10n.boardReleaseStagesTitle,
          style: UepText.sans(
              size: 13, weight: FontWeight.w600, color: s.inkTitle)),
      const SizedBox(height: 6),
      for (final st in _listedStages) _stageRow(s, l10n, st),
      if (c.untracked.count > 0)
        Padding(
          padding: const EdgeInsets.only(bottom: 4),
          child: Text(l10n.boardReleaseWarnUntracked(c.untracked.count),
              style: warn),
        ),
      if (c.mergeCommits.isNotEmpty)
        Padding(
          padding: const EdgeInsets.only(bottom: 4),
          child: Text(l10n.boardReleaseWarnMerges(c.mergeCommits.length),
              style: warn),
        ),
      const SizedBox(height: 6),
    ];
  }

  /// 狀態短標籤。不上板的階段若已有 commit 上過板（標記的是「剩下的不上」），
  /// 帶出 Hub 給的 `released_count`：「不上板（已上 2 顆）」。
  String _stateLabel(AppLocalizations l10n, String state, ReleaseStage st) {
    if (state == 'skipped' && st.releasedCount > 0) {
      return l10n.boardReleaseStateSkippedReleased(st.releasedCount);
    }
    return switch (state) {
      'released' => l10n.boardReleaseStateReleased,
      'partial' => l10n.boardReleaseStatePartial,
      'pending' when st.hasNoCommits => l10n.boardReleaseStateNoCommit,
      'pending' => l10n.boardReleaseStatePending,
      'skipped' => l10n.boardReleaseStateSkipped,
      _ => state,
    };
  }

  /// 被勾的 [st] 依賴、可勾卻沒勾的階段。
  List<ReleaseStage> _missingDeps(ReleaseStage st) {
    if (!_stagePicked.contains(st.checklistId)) return const [];
    final all = _candidates?.stages ?? const <ReleaseStage>[];
    final seen = <String>{};
    final out = <ReleaseStage>[];
    for (final d in _candidates?.stageDeps ?? const <ReleaseStageDep>[]) {
      if (d.stage != st.checklistId || !seen.add(d.needs)) continue;
      for (final n in all) {
        if (n.checklistId == d.needs &&
            n.selectable &&
            !_stagePicked.contains(n.checklistId)) {
          out.add(n);
        }
      }
    }
    return out;
  }

  Widget _stageRow(UepSurface s, AppLocalizations l10n, ReleaseStage st) {
    final id = st.checklistId;
    final on = st.selectable && _stagePicked.contains(id);
    final open = _stageOpen.contains(id);
    final pending = [for (final r in st.repos) r.pendingCount]
        .fold<int>(0, (a, b) => a + b);
    final tone = switch (st.state) {
      'partial' => UepColors.gold,
      'pending' => s.ink,
      _ => s.inkMute,
    };
    return Container(
      margin: const EdgeInsets.only(bottom: 8),
      padding: const EdgeInsets.fromLTRB(10, 6, 10, 8),
      decoration:
          BoxDecoration(color: s.bgSoft, border: Border.all(color: s.hairline)),
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          Row(
            crossAxisAlignment: CrossAxisAlignment.start,
            children: [
              Checkbox(
                key: ValueKey('release-stage-$id'),
                value: on,
                activeColor: UepColors.gold,
                materialTapTargetSize: MaterialTapTargetSize.shrinkWrap,
                onChanged: (_busy || !st.selectable)
                    ? null
                    : (v) => setState(() {
                          if (v ?? false) {
                            _stagePicked.add(id);
                          } else {
                            _stagePicked.remove(id);
                          }
                        }),
              ),
              const SizedBox(width: 6),
              Expanded(
                child: Padding(
                  padding: const EdgeInsets.only(top: 3),
                  child: Column(
                    crossAxisAlignment: CrossAxisAlignment.start,
                    children: [
                      Text(st.title,
                          style: UepText.sans(
                              size: 13.5,
                              weight: FontWeight.w600,
                              color: s.ink)),
                      const SizedBox(height: 2),
                      Text(
                          [
                            _stateLabel(l10n, st.state, st),
                            if (st.selectable && pending > 0)
                              l10n.boardReleaseCommits(pending),
                          ].join(' · '),
                          style: UepText.mono(size: 11, color: tone)),
                      if (st.state == 'skipped' && st.skipReason.isNotEmpty)
                        Padding(
                          padding: const EdgeInsets.only(top: 2),
                          child: Text(
                              l10n.boardReleaseSkipReasonLine(st.skipReason),
                              style: UepText.serif(
                                  size: 12, color: s.inkMute, height: 1.5)),
                        ),
                    ],
                  ),
                ),
              ),
              if (st.repos.isNotEmpty)
                UepTap(
                  key: ValueKey('release-stage-open-$id'),
                  onTap: () => setState(() {
                    if (open) {
                      _stageOpen.remove(id);
                    } else {
                      _stageOpen.add(id);
                    }
                  }),
                  child: Padding(
                    padding: const EdgeInsets.all(4),
                    child: Icon(
                        open ? Icons.expand_less : Icons.expand_more,
                        size: 20,
                        color: s.inkMute),
                  ),
                ),
            ],
          ),
          if (open)
            for (final r in st.repos) ...[
              const SizedBox(height: 6),
              Text(r.name,
                  style: UepText.mono(
                      size: 11, weight: FontWeight.w600, color: s.inkMute)),
              for (final cm in r.commits)
                Padding(
                  padding: const EdgeInsets.only(top: 2),
                  child: Text.rich(TextSpan(children: [
                    TextSpan(
                        text: '${cm.shortSha} ',
                        style: UepText.mono(size: 11, color: s.inkMute)),
                    TextSpan(
                        text: cm.subject,
                        style: UepText.serif(
                            size: 12.5,
                            color: cm.pending ? s.ink : s.inkMute)),
                    if (cm.isMerge || cm.released)
                      TextSpan(
                          text: ' · ${cm.isMerge ? l10n.boardReleaseMergeNotCarried : l10n.boardReleaseStateReleased}',
                          style: UepText.mono(size: 11, color: s.inkMute)),
                  ])),
                ),
            ],
          for (final need in _missingDeps(st))
            Padding(
              padding: const EdgeInsets.only(top: 6),
              child: Wrap(
                crossAxisAlignment: WrapCrossAlignment.center,
                spacing: 8,
                children: [
                  Text(l10n.boardReleaseDependsOn(need.title),
                      style: UepText.serif(
                          size: 12, color: UepColors.gold, height: 1.5)),
                  UepTap(
                    key: ValueKey('release-stage-dep-$id-${need.checklistId}'),
                    onTap: _busy
                        ? null
                        : () => setState(
                            () => _stagePicked.add(need.checklistId)),
                    child: Text(l10n.boardReleaseAlsoPick,
                        style: UepText.mono(size: 11, color: UepColors.gold)),
                  ),
                ],
              ),
            ),
        ],
      ),
    );
  }

  /// 一個候選 repo：勾選、穩定分支、commit 數、來源分支。
  ///
  /// 沒設穩定分支的**留在清單裡但不可勾**：把它整個藏起來的話，人會以為
  /// 那個 repo 沒被改過，而真正要做的事（去執行器設定補穩定分支）沒有任何
  /// 線索。
  Widget _repoRow(
      UepSurface s, AppLocalizations l10n, ReleaseRepoCandidate repo) {
    final source = _sources[repo.name];
    // 挑選模式：列出來的都是勾選階段需要的，一律納入、不給取消
    final on = repo.eligible && (_pick || _picked[repo.name] == true);
    final commits = _pick ? (_neededRepos[repo.name] ?? 0) : repo.commits;
    return Container(
      margin: const EdgeInsets.only(bottom: 8),
      padding: const EdgeInsets.fromLTRB(10, 8, 10, 10),
      decoration:
          BoxDecoration(color: s.bgSoft, border: Border.all(color: s.hairline)),
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          Row(
            children: [
              Checkbox(
                value: on,
                activeColor: UepColors.gold,
                materialTapTargetSize: MaterialTapTargetSize.shrinkWrap,
                onChanged: (_busy || !repo.eligible || _pick)
                    ? null
                    : (v) => setState(() => _picked[repo.name] = v ?? false),
              ),
              const SizedBox(width: 6),
              Expanded(
                child: Text(repo.name,
                    maxLines: 1,
                    overflow: TextOverflow.ellipsis,
                    style: UepText.sans(
                        size: 13.5, weight: FontWeight.w600, color: s.ink)),
              ),
              Text(l10n.boardReleaseCommits(commits),
                  style: UepText.mono(size: 11, color: s.inkMute)),
            ],
          ),
          const SizedBox(height: 4),
          Text(
            repo.stableBranch.isNotEmpty
                ? l10n.boardReleaseStableLabel(repo.stableBranch)
                : l10n.boardReleaseNoStable,
            style: UepText.serif(
                size: 12,
                color: repo.eligible ? s.inkMute : UepColors.error,
                height: 1.5),
          ),
          // 設了穩定分支但本機與 origin 都沒有：執行器會以
          // release_stable_missing 收掉，這裡先不給勾
          if (repo.stableBranch.isNotEmpty && !repo.stableBranchExists) ...[
            const SizedBox(height: 2),
            Text(l10n.boardReleaseStableMissing,
                style: UepText.serif(
                    size: 12, color: UepColors.error, height: 1.5)),
          ],
          if (repo.eligible && source != null) ...[
            const SizedBox(height: 6),
            Row(
              children: [
                Expanded(
                  child: TextField(
                    controller: source,
                    enabled: !_busy && on,
                    style: UepText.sans(size: 13.5, color: s.ink),
                    decoration: InputDecoration(
                      isDense: true,
                      border: const OutlineInputBorder(),
                      labelText: l10n.boardReleaseSourceLabel,
                    ),
                  ),
                ),
                // 下拉只是把候選填進欄位——分支可以自填（Hub 認得的分支不見得
                // 在這份候選裡）
                if (repo.branches.isNotEmpty)
                  PopupMenuButton<String>(
                    enabled: !_busy && on,
                    icon: Icon(Icons.keyboard_arrow_down,
                        size: 20, color: s.inkMute),
                    onSelected: (v) => setState(() => source.text = v),
                    itemBuilder: (_) => [
                      for (final b in repo.branches)
                        PopupMenuItem(
                          value: b,
                          child: Text(b,
                              style:
                                  UepText.serif(size: 13.5, color: s.ink)),
                        ),
                    ],
                  ),
              ],
            ),
          ],
        ],
      ),
    );
  }

  /// 合併方式的顯示名。這裡**唯讀**：要改它的地方在執行器分頁的工作區卡。
  String _mergeMethodLabel(AppLocalizations l10n, String method) =>
      switch (method) {
        'merge' => l10n.hostRunnerMergeMerge,
        'squash' => l10n.hostRunnerMergeSquash,
        'ff_only' => l10n.hostRunnerMergeFfOnly,
        _ => method,
      };
}

/// 「標成不上板」要填理由。
///
/// 理由欄的控制器放在這個 State 裡：打到一半的字不能只存在會被重建的
/// 畫面上（板重拉時階段列整列重建，對話框本身不會）。回 null＝取消。
Future<String?> showReleaseSkipDialog(BuildContext context,
        {required String stageTitle}) =>
    showDialog<String>(
      context: context,
      builder: (_) => _SkipDialog(stageTitle: stageTitle),
    );

class _SkipDialog extends StatefulWidget {
  const _SkipDialog({required this.stageTitle});

  final String stageTitle;

  @override
  State<_SkipDialog> createState() => _SkipDialogState();
}

class _SkipDialogState extends State<_SkipDialog> {
  final _reason = TextEditingController();

  @override
  void dispose() {
    _reason.dispose();
    super.dispose();
  }

  @override
  Widget build(BuildContext context) {
    final s = context.uep;
    final l10n = AppLocalizations.of(context);
    return AlertDialog(
      backgroundColor: s.bgCard,
      title: Text(l10n.boardReleaseStageSkip,
          style: UepText.sectionTitle(color: s.inkTitle)),
      content: SizedBox(
        width: 420,
        child: SingleChildScrollView(
          child: Column(
            mainAxisSize: MainAxisSize.min,
            crossAxisAlignment: CrossAxisAlignment.start,
            children: [
              Text(widget.stageTitle,
                  style: UepText.sans(
                      size: 13.5, weight: FontWeight.w600, color: s.ink)),
              const SizedBox(height: 10),
              TextField(
                key: const ValueKey('release-skip-reason'),
                controller: _reason,
                autofocus: true,
                maxLength: 500,
                maxLines: 3,
                minLines: 1,
                onChanged: (_) => setState(() {}),
                style: UepText.sans(size: 14, color: s.ink),
                decoration: InputDecoration(
                  isDense: true,
                  border: const OutlineInputBorder(),
                  labelText: l10n.boardReleaseSkipReasonLabel,
                ),
              ),
            ],
          ),
        ),
      ),
      actions: [
        UepButton(
          label: l10n.commonCancel,
          variant: UepButtonVariant.outline,
          small: true,
          onPressed: () => Navigator.of(context).pop(),
        ),
        UepButton(
          label: l10n.boardReleaseStageSkip,
          small: true,
          onPressed: _reason.text.trim().isEmpty
              ? null
              : () => Navigator.of(context).pop(_reason.text.trim()),
        ),
      ],
    );
  }
}

/// 「移到其他週期」：挑同一塊板進行中的週期。回選到的週期 id；null＝取消。
Future<String?> showReleaseDeferDialog(BuildContext context,
        {required String stageTitle,
        required List<({String id, String title})> targets}) =>
    showDialog<String>(
      context: context,
      builder: (_) => _DeferDialog(stageTitle: stageTitle, targets: targets),
    );

class _DeferDialog extends StatefulWidget {
  const _DeferDialog({required this.stageTitle, required this.targets});

  final String stageTitle;
  final List<({String id, String title})> targets;

  @override
  State<_DeferDialog> createState() => _DeferDialogState();
}

class _DeferDialogState extends State<_DeferDialog> {
  String? _picked;

  @override
  Widget build(BuildContext context) {
    final s = context.uep;
    final l10n = AppLocalizations.of(context);
    return AlertDialog(
      backgroundColor: s.bgCard,
      title: Text(l10n.boardReleaseStageDefer,
          style: UepText.sectionTitle(color: s.inkTitle)),
      content: SizedBox(
        width: 420,
        child: SingleChildScrollView(
          child: Column(
            mainAxisSize: MainAxisSize.min,
            crossAxisAlignment: CrossAxisAlignment.start,
            children: [
              Text(widget.stageTitle,
                  style: UepText.sans(
                      size: 13.5, weight: FontWeight.w600, color: s.ink)),
              const SizedBox(height: 10),
              for (final t in widget.targets)
                UepTap(
                  key: ValueKey('release-defer-${t.id}'),
                  onTap: () => setState(() => _picked = t.id),
                  child: Container(
                    margin: const EdgeInsets.only(bottom: 6),
                    padding: const EdgeInsets.symmetric(
                        horizontal: 10, vertical: 8),
                    decoration: BoxDecoration(
                      color: s.bgSoft,
                      border: Border.all(
                          color: _picked == t.id
                              ? UepColors.gold
                              : s.hairline),
                    ),
                    child: Row(
                      children: [
                        Expanded(
                          child: Text(t.title,
                              style: UepText.sans(size: 13.5, color: s.ink)),
                        ),
                        if (_picked == t.id)
                          const Icon(Icons.check,
                              size: 16, color: UepColors.gold),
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
          label: l10n.commonCancel,
          variant: UepButtonVariant.outline,
          small: true,
          onPressed: () => Navigator.of(context).pop(),
        ),
        UepButton(
          label: l10n.boardReleaseStageDefer,
          small: true,
          onPressed:
              _picked == null ? null : () => Navigator.of(context).pop(_picked),
        ),
      ],
    );
  }
}

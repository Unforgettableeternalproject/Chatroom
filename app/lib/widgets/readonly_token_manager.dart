import 'package:flutter/material.dart';
import 'package:flutter/services.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';

import '../api/tokens_api.dart';
import '../core/errors/api_exception.dart';
import '../core/theme/uep_theme.dart';
import '../core/theme/uep_tokens.dart';
import '../core/util/relative_time.dart';
import '../l10n/l10n.dart';
import '../state/app_providers.dart';
import '../state/assignments_providers.dart';
import 'invite_manager.dart' show inviteErrorText;
import 'uep_button.dart';

/// 設定頁的「唯讀權杖」區塊：發行、列出、撤銷給外部系統讀取彙總用的權杖。
///
/// 與邀請碼分開：這種權杖只能讀 Hub 白名單內的端點，不能進房間、不能寫入，
/// 所以沒有 QR／邀請碼／加發 agent 憑證那一套。權杖明碼只在發行當下顯示
/// 一次；之後清單只列備註與最近使用時間。
class ReadonlyTokenManager extends ConsumerStatefulWidget {
  const ReadonlyTokenManager({super.key});

  @override
  ConsumerState<ReadonlyTokenManager> createState() =>
      _ReadonlyTokenManagerState();
}

class _ReadonlyTokenManagerState extends ConsumerState<ReadonlyTokenManager> {
  final _label = TextEditingController();
  bool _busy = false;

  @override
  void dispose() {
    _label.dispose();
    super.dispose();
  }

  Future<void> _create() async {
    setState(() => _busy = true);
    try {
      final created = await ref
          .read(tokensApiProvider)
          .createReadonly(label: _label.text.trim());
      _label.clear();
      ref.invalidate(accessTokensProvider);
      if (mounted) await _showToken(created.token, created.label);
    } on ApiException catch (e) {
      if (mounted) {
        ScaffoldMessenger.of(context)
            .showSnackBar(SnackBar(content: Text(inviteErrorText(e))));
      }
    } finally {
      if (mounted) setState(() => _busy = false);
    }
  }

  Future<void> _showToken(String token, String label) async {
    await showDialog<void>(
      context: context,
      builder: (context) {
        final s = context.uep;
        final l10n = AppLocalizations.of(context);
        return AlertDialog(
          backgroundColor: s.bgCard,
          title: Text(
              label.isEmpty
                  ? l10n.readonlyShownTitle
                  : l10n.readonlyShownTitleLabeled(label),
              style: UepText.pageTitle(color: s.inkTitle)),
          content: SizedBox(
            width: 440,
            child: Column(mainAxisSize: MainAxisSize.min, children: [
              Container(
                width: double.infinity,
                padding: const EdgeInsets.all(10),
                decoration: BoxDecoration(
                  color: s.bgSunken,
                  border: Border.all(color: s.lineStrong),
                  borderRadius: BorderRadius.circular(6),
                ),
                child: SelectableText(token,
                    style: UepText.code(size: 12, color: s.ink, height: 1.6)),
              ),
              const SizedBox(height: 12),
              Text(
                l10n.readonlyShownNote,
                style: UepText.serif(size: 13.5, color: s.inkMute, height: 1.7),
              ),
            ]),
          ),
          actions: [
            UepButton(
              label: l10n.commonCopy,
              small: true,
              onPressed: () async {
                await Clipboard.setData(ClipboardData(text: token));
                if (context.mounted) Navigator.of(context).pop();
              },
            ),
            UepButton(
              label: l10n.commonClose,
              variant: UepButtonVariant.outline,
              small: true,
              onPressed: () => Navigator.of(context).pop(),
            ),
          ],
        );
      },
    );
  }

  Future<void> _revoke(AccessToken t) async {
    final s = context.uep;
    final l10n = AppLocalizations.of(context);
    final ok = await showDialog<bool>(
      context: context,
      builder: (context) => AlertDialog(
        backgroundColor: s.bgCard,
        title: Text(l10n.inviteRevokeTitle,
            style: UepText.pageTitle(color: s.inkTitle)),
        content: Text(
          '${l10n.inviteRevokeBody(t.label.isEmpty ? l10n.inviteThisToken : t.label)}'
          '${l10n.commonIrreversible}',
          style: UepText.serif(size: 14.5, color: s.inkSoft, height: 1.7),
        ),
        actions: [
          UepButton(
            label: l10n.commonCancel,
            variant: UepButtonVariant.outline,
            small: true,
            onPressed: () => Navigator.of(context).pop(false),
          ),
          UepButton(
            label: l10n.inviteRevokeAction,
            variant: UepButtonVariant.danger,
            small: true,
            onPressed: () => Navigator.of(context).pop(true),
          ),
        ],
      ),
    );
    if (!(ok ?? false)) return;
    try {
      await ref.read(tokensApiProvider).revoke(t.token);
    } on ApiException catch (e) {
      if (mounted) {
        ScaffoldMessenger.of(context)
            .showSnackBar(SnackBar(content: Text(e.message)));
      }
    } finally {
      ref.invalidate(accessTokensProvider);
    }
  }

  @override
  Widget build(BuildContext context) {
    final s = context.uep;
    final l10n = AppLocalizations.of(context);
    final tokensAsync = ref.watch(accessTokensProvider);

    return Column(crossAxisAlignment: CrossAxisAlignment.start, children: [
      Text(l10n.readonlySectionTitle,
          style: UepText.sans(size: 14.5, color: s.inkTitle)),
      const SizedBox(height: 3),
      Text(
        l10n.readonlySectionHint,
        style: UepText.serif(size: 13, color: s.inkMute, height: 1.7),
      ),
      const SizedBox(height: 12),
      Row(children: [
        Expanded(
          child: Container(
            decoration: BoxDecoration(
              color: s.bgSunken,
              border: Border.all(color: s.lineStrong),
              borderRadius: BorderRadius.circular(8),
            ),
            padding: const EdgeInsets.symmetric(horizontal: 12),
            child: TextField(
              key: const ValueKey('readonly-label'),
              controller: _label,
              maxLength: 64,
              style: UepText.sans(size: 13.5, color: s.ink),
              decoration: InputDecoration(
                isDense: true,
                border: InputBorder.none,
                counterText: '',
                hintText: l10n.readonlyLabelHint,
                hintStyle: UepText.serif(size: 13.5, color: s.inkMute),
                contentPadding: const EdgeInsets.symmetric(vertical: 11),
              ),
            ),
          ),
        ),
        const SizedBox(width: 10),
        UepButton(
          label: l10n.readonlyCreateAction,
          small: true,
          onPressed: _busy ? null : _create,
        ),
      ]),
      const SizedBox(height: 14),
      tokensAsync.when(
        loading: () => const SizedBox(
            height: 20,
            child: Center(
                child: SizedBox(
                    width: 14,
                    height: 14,
                    child: CircularProgressIndicator(
                        strokeWidth: 2, color: UepColors.gold)))),
        // 清單讀不到（例如這張憑證不是主持人）時，邀請區塊已經講過原因，
        // 這裡不重複
        error: (e, _) => const SizedBox.shrink(),
        data: (all) {
          final tokens = all.where((t) => t.audience == 'readonly').toList();
          if (tokens.isEmpty) {
            return Text(l10n.readonlyNoneIssued,
                style: UepText.serif(size: 13, color: s.inkMute));
          }
          return Column(children: [
            for (final t in tokens)
              Container(
                padding: const EdgeInsets.symmetric(vertical: 9),
                decoration: BoxDecoration(
                    border: Border(top: BorderSide(color: s.line))),
                child: Row(children: [
                  Expanded(
                    child: Column(
                      crossAxisAlignment: CrossAxisAlignment.start,
                      children: [
                        Text(t.label.isEmpty ? l10n.commonUnnamed : t.label,
                            overflow: TextOverflow.ellipsis,
                            style: UepText.sans(
                                size: 13.5,
                                weight: FontWeight.w600,
                                color: s.inkTitle)),
                        const SizedBox(height: 2),
                        Text(
                          t.lastUsedAt == null
                              ? l10n.inviteNeverUsed(relativeTime(t.createdAt))
                              : l10n.inviteLastUsed(
                                  relativeTime(t.lastUsedAt!)),
                          style: UepText.mono(size: 10, color: s.inkMute),
                        ),
                      ],
                    ),
                  ),
                  IconButton(
                    key: ValueKey('readonly-revoke-${t.token}'),
                    tooltip: l10n.inviteRevokeAction,
                    visualDensity: VisualDensity.compact,
                    onPressed: () => _revoke(t),
                    icon: Icon(Icons.block,
                        size: 15, color: UepColors.errorText),
                  ),
                ]),
              ),
          ]);
        },
      ),
    ]);
  }
}

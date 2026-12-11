import 'package:flutter/material.dart';
import 'package:flutter/services.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';

import '../api/tokens_api.dart';
import '../core/config/invite_code.dart';
import '../core/errors/api_exception.dart';
import '../core/theme/uep_theme.dart';
import '../core/theme/uep_tokens.dart';
import '../core/util/relative_time.dart';
import '../l10n/l10n.dart';
import '../state/app_providers.dart';
import '../state/assignments_providers.dart';
import 'kind_badge.dart';
import 'uep_button.dart';

/// 發不出邀請時要說的話（d49687c5）。
///
/// 🔴 `root_token_required` 現在有**兩種來源**，而 Hub 兩種都回同一個 code：
///
/// 1. 這台 Hub 由別人主持——發放權留在他那裡（舊的那種）
/// 2. **手上這張憑證的 audience 是 human，而 human ≠ root**（2026-09-07 的
///    憑證分離之後才有的；除錯與 Hub 各實打確認過）
///
/// App 分不出是哪一種——它看不到自己那把 token 的 audience（要看得到得動
/// server，另開卡）。所以這句話寫成**兩種都成立**的講法：講「這張憑證」
/// 而不是「你不是主持人」。後者在第 2 種情況下是錯的，而那正是艾斯維爾
/// 換完憑證後會遇到的那一種。
///
/// ⚠️ 決策 09/07 裁：按鈕留著，用「錯誤講人話」除罪，不做入口隱藏。
String inviteErrorText(Object error) => switch (error) {
      RootTokenRequiredException() => L10n.current.inviteErrorRootTokenRequired,
      ApiException(:final message) => message,
      _ => L10n.current.inviteErrorListFailed,
    };

/// 邀請清單最多自然展開幾列，超過就固定高度改成捲動。
const inviteListMaxRows = 4;

/// 清單一列的高度（單行名稱＋副標＋緊湊圖示鈕，含分隔線）。
const inviteRowHeight = 60.0;

/// 設定頁的「邀請成員」區塊：發一份邀請給還沒連上 Hub 的人，以及收回已發出的。
///
/// 只有持主憑證的人能用；其他人拿到 403，這裡把它畫成說明而不是錯誤
/// ——「這張憑證發不了邀請」不是故障。
class InviteManager extends ConsumerStatefulWidget {
  const InviteManager({super.key});

  @override
  ConsumerState<InviteManager> createState() => _InviteManagerState();
}

class _InviteManagerState extends ConsumerState<InviteManager> {
  final _label = TextEditingController();
  final _scroll = ScrollController();
  bool _busy = false;

  /// 主持人上次手填的對外位址。隧道網址每次重啟都會變，但內網／VPN 的 IP
  /// 不會——記著它，重發邀請時不必每次重打。
  String _lastPublicUrl = '';

  @override
  void dispose() {
    _label.dispose();
    _scroll.dispose();
    super.dispose();
  }

  Future<void> _create() async {
    setState(() => _busy = true);
    try {
      final created =
          await ref.read(tokensApiProvider).create(label: _label.text.trim());
      _label.clear();
      ref.invalidate(accessTokensProvider);
      if (mounted) await _showCode(created.token, created.label);
    } on ApiException catch (e) {
      if (mounted) {
        ScaffoldMessenger.of(context)
            .showSnackBar(SnackBar(content: Text(inviteErrorText(e))));
      }
    } finally {
      if (mounted) setState(() => _busy = false);
    }
  }

  /// 邀請碼裡該放哪個位址。
  ///
  /// 順序：Hub 自報的對外網址（隧道）→ 主持人自己 App 設定裡的那個。
  ///
  /// 🔑 **「主持人怎麼連」與「別人怎麼連」是兩件事**，而這裡原本只有前者：
  /// 主持人就在 Hub 那台機器上，設定裡填 `127.0.0.1` 完全正常，於是發出去
  /// 的邀請碼帶著一個對方永遠連不上的位址——而兩邊都不會看到任何錯誤，
  /// 對方的 App 會安靜地去連他自己的電腦（艾斯維爾 2026-09-12 實測）。
  ///
  /// Hub 讀不到隧道網址（沒開、或版本舊）時回退到設定值，由呼叫端擋本機位址。
  Future<String> _inviteUrl() async {
    final fallback = ref.read(appConfigProvider).serverUrl;
    try {
      final health = await ref.read(roomsApiProvider).health();
      return health.publicUrl.isNotEmpty ? health.publicUrl : fallback;
    } on ApiException {
      // health 打不到不該讓「發邀請」整個失敗——那是錦上添花的一步
      return fallback;
    }
  }

  Future<void> _showCode(String token, String label) async {
    final detected = await _inviteUrl();
    if (!mounted) return;
    // 偵測到本機位址時**要主持人自己填**，並記住這次填的（隧道網址每次重啟
    // 都會變，但內網 IP 不會——記住它讓重發不必每次重打）
    final urlField = TextEditingController(
        text: isLoopbackUrl(detected) ? _lastPublicUrl : detected);
    await showDialog<void>(
      context: context,
      builder: (context) {
        final s = context.uep;
        return StatefulBuilder(builder: (context, setInner) {
          final url = urlField.text.trim();
          final blocked = url.isEmpty || isLoopbackUrl(url);
          final code = blocked
              ? ''
              : InviteCode(serverUrl: url, token: token, label: label).encode();
          return AlertDialog(
            backgroundColor: s.bgCard,
            title: Text(label.isEmpty
                ? AppLocalizations.of(context).inviteCodeTitle
                : AppLocalizations.of(context).inviteCodeTitleLabeled(label),
                style: UepText.pageTitle(color: s.inkTitle)),
            content: SizedBox(
              width: 440,
              child: Column(mainAxisSize: MainAxisSize.min, children: [
                Container(
                  decoration: BoxDecoration(
                    color: s.bgSunken,
                    border: Border.all(
                        color: blocked ? UepColors.errorText : s.lineStrong),
                    borderRadius: BorderRadius.circular(6),
                  ),
                  padding: const EdgeInsets.symmetric(horizontal: 10),
                  child: TextField(
                    controller: urlField,
                    style: UepText.code(size: 12, color: s.ink),
                    onChanged: (_) => setInner(() {}),
                    decoration: InputDecoration(
                      isDense: true,
                      border: InputBorder.none,
                      labelText: AppLocalizations.of(context).inviteFieldTargetUrl,
                      labelStyle: UepText.fieldLabel(color: s.inkMute),
                      hintText: 'https://xxx.trycloudflare.com',
                      hintStyle: UepText.code(size: 12, color: s.inkMute),
                      contentPadding: const EdgeInsets.symmetric(vertical: 10),
                    ),
                  ),
                ),
                if (blocked) ...[
                  const SizedBox(height: 8),
                  Text(
                    url.isEmpty
                        ? AppLocalizations.of(context).inviteUrlEmpty
                        : AppLocalizations.of(context).inviteUrlLoopback,
                    style: UepText.serif(
                        size: 13, color: UepColors.errorText, height: 1.7),
                  ),
                ] else ...[
                  const SizedBox(height: 10),
                  Container(
                    width: double.infinity,
                    padding: const EdgeInsets.all(10),
                    decoration: BoxDecoration(
                      color: s.bgSunken,
                      border: Border.all(color: s.lineStrong),
                      borderRadius: BorderRadius.circular(6),
                    ),
                    child: SelectableText(code,
                        style:
                            UepText.code(size: 12, color: s.ink, height: 1.6)),
                  ),
                ],
                const SizedBox(height: 12),
                Text(
                  AppLocalizations.of(context).inviteCodeWarning,
                  style:
                      UepText.serif(size: 13.5, color: s.inkMute, height: 1.7),
                ),
              ]),
            ),
            actions: [
              UepButton(
                label: AppLocalizations.of(context).commonCopy,
                small: true,
                // 擋住的時候不給複製：一串指向 127.0.0.1 的邀請碼，
                // 送出去之後沒有任何一端會報錯
                onPressed: blocked
                    ? null
                    : () async {
                        _lastPublicUrl = url;
                        await Clipboard.setData(ClipboardData(text: code));
                        if (context.mounted) Navigator.of(context).pop();
                      },
            ),
              UepButton(
                label: AppLocalizations.of(context).commonClose,
                variant: UepButtonVariant.outline,
                small: true,
                onPressed: () => Navigator.of(context).pop(),
              ),
            ],
          );
        });
      },
    );
    urlField.dispose();
  }

  /// 從一張既有的邀請底下加發一張 **agent 憑證**（方案 B）。
  ///
  /// 為什麼掛在既有那張底下而不是單獨發：指派的界線是「群」＝一個人連同
  /// 他的 agent。單獨發的話那個 agent 自成一群，連它的持有者本人都指派
  /// 不動它——而那個症狀要等到他真的去指派時才看得見。
  Future<void> _addAgentToken(AccessToken parent) async {
    setState(() => _busy = true);
    try {
      final created = await ref.read(tokensApiProvider).create(
            label: parent.label.isEmpty
                ? 'agent'
                : AppLocalizations.of(context).inviteAgentTokenLabel(parent.label),
            parentToken: parent.token,
          );
      ref.invalidate(accessTokensProvider);
      if (mounted) await _showAgentToken(created.token, parent.label);
    } on ApiException catch (e) {
      if (mounted) {
        ScaffoldMessenger.of(context)
            .showSnackBar(SnackBar(content: Text(inviteErrorText(e))));
      }
    } finally {
      if (mounted) setState(() => _busy = false);
    }
  }

  /// agent 憑證的交付說明。
  ///
  /// ⚠️ **這裡給的是裸 token，不是邀請碼**——mcp-kit 的安裝器讀的就是裸
  /// 字串（它問的那一格正是「Agent token（主持人給你的那把 agent 憑證）」）。
  /// 給成 `CHATROOM-INVITE-` 的話對方貼不進去。
  ///
  /// ⚠️ **已經裝好 kit 的人不必重裝**：連線資訊的真相只有 kit 根目錄的
  /// `.env` 一份（2026-09-12 起，MCP 設定只放指向它的路徑），把 token 那行
  /// 換掉就生效。但 bridge 是活著的進程，它手上那份是啟動當時讀到的——
  /// 要讓 agent 重連才算數，這句不能省。
  Future<void> _showAgentToken(String token, String who) async {
    await showDialog<void>(
      context: context,
      builder: (context) {
        final s = context.uep;
        return AlertDialog(
          backgroundColor: s.bgCard,
          title: Text(who.isEmpty
              ? AppLocalizations.of(context).inviteAgentTokenTitle
              : AppLocalizations.of(context).inviteAgentTokenTitleLabeled(who),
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
                AppLocalizations.of(context).inviteAgentTokenNote,
                style: UepText.serif(size: 13.5, color: s.inkMute, height: 1.7),
              ),
            ]),
          ),
          actions: [
            UepButton(
              label: AppLocalizations.of(context).commonCopy,
              small: true,
              onPressed: () async {
                await Clipboard.setData(ClipboardData(text: token));
                if (context.mounted) Navigator.of(context).pop();
              },
            ),
            UepButton(
              label: AppLocalizations.of(context).commonClose,
              variant: UepButtonVariant.outline,
              small: true,
              onPressed: () => Navigator.of(context).pop(),
            ),
          ],
        );
      },
    );
  }

  Future<void> _revoke(String token, String label) async {
    final s = context.uep;
    final ok = await showDialog<bool>(
      context: context,
      builder: (context) => AlertDialog(
        backgroundColor: s.bgCard,
        title: Text(AppLocalizations.of(context).inviteRevokeTitle,
            style: UepText.pageTitle(color: s.inkTitle)),
        content: Text(
          '${AppLocalizations.of(context).inviteRevokeBody(label.isEmpty ? AppLocalizations.of(context).inviteThisToken : label)}'
          '${AppLocalizations.of(context).commonIrreversible}',
          style: UepText.serif(size: 14.5, color: s.inkSoft, height: 1.7),
        ),
        actions: [
          UepButton(
            label: AppLocalizations.of(context).commonCancel,
            variant: UepButtonVariant.outline,
            small: true,
            onPressed: () => Navigator.of(context).pop(false),
          ),
          UepButton(
            label: AppLocalizations.of(context).inviteRevokeAction,
            variant: UepButtonVariant.danger,
            small: true,
            onPressed: () => Navigator.of(context).pop(true),
          ),
        ],
      ),
    );
    if (!(ok ?? false)) return;
    try {
      await ref.read(tokensApiProvider).revoke(token);
    } on ApiException catch (e) {
      if (mounted) {
        ScaffoldMessenger.of(context)
            .showSnackBar(SnackBar(content: Text(e.message)));
      }
    } finally {
      ref.invalidate(accessTokensProvider);
    }
  }

  /// 換發憑證：舊的立刻失效，成員身分不變。確認後把新的憑證交給主持人。
  Future<void> _rotate(AccessToken t) async {
    final s = context.uep;
    final l10n = AppLocalizations.of(context);
    final who = t.label.isEmpty ? l10n.inviteThisToken : t.label;
    final isAgent = t.audience == 'agent';
    final ok = await showDialog<bool>(
      context: context,
      builder: (context) => AlertDialog(
        backgroundColor: s.bgCard,
        title: Text(l10n.inviteRotateTitle,
            style: UepText.pageTitle(color: s.inkTitle)),
        content: Text(
          isAgent
              ? l10n.inviteRotateAgentBody(who)
              : l10n.inviteRotateBody(who),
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
            label: l10n.inviteRotateAction,
            variant: UepButtonVariant.danger,
            small: true,
            onPressed: () => Navigator.of(context).pop(true),
          ),
        ],
      ),
    );
    if (!(ok ?? false)) return;
    setState(() => _busy = true);
    try {
      final fresh = await ref.read(tokensApiProvider).rotate(t.token);
      ref.invalidate(accessTokensProvider);
      if (!mounted) return;
      if (isAgent) {
        await _showAgentToken(fresh.token, fresh.label);
      } else {
        await _showCode(fresh.token, fresh.label);
      }
    } on ApiException catch (e) {
      ref.invalidate(accessTokensProvider);
      if (mounted) {
        ScaffoldMessenger.of(context)
            .showSnackBar(SnackBar(content: Text(inviteErrorText(e))));
      }
    } finally {
      if (mounted) setState(() => _busy = false);
    }
  }

  /// 超過 [inviteListMaxRows] 筆時固定高度並可捲動；以內維持自然高度。
  Widget _limited(List<Widget> rows) {
    if (rows.length <= inviteListMaxRows) return Column(children: rows);
    return SizedBox(
      key: const ValueKey('invite-list-scroll'),
      height: inviteListMaxRows * inviteRowHeight,
      child: Scrollbar(
        controller: _scroll,
        thumbVisibility: true,
        child: SingleChildScrollView(
          controller: _scroll,
          child: Column(children: rows),
        ),
      ),
    );
  }

  @override
  Widget build(BuildContext context) {
    final s = context.uep;
    final l10n = AppLocalizations.of(context);
    final tokensAsync = ref.watch(accessTokensProvider);

    return Column(crossAxisAlignment: CrossAxisAlignment.start, children: [
      Text(l10n.inviteSectionTitle,
          style: UepText.sans(size: 14.5, color: s.inkTitle)),
      const SizedBox(height: 3),
      Text(
        l10n.inviteSectionHint,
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
              controller: _label,
              maxLength: 64,
              style: UepText.sans(size: 13.5, color: s.ink),
              decoration: InputDecoration(
                isDense: true,
                border: InputBorder.none,
                counterText: '',
                hintText: l10n.inviteLabelHint,
                hintStyle: UepText.serif(size: 13.5, color: s.inkMute),
                contentPadding: const EdgeInsets.symmetric(vertical: 11),
              ),
            ),
          ),
        ),
        const SizedBox(width: 10),
        UepButton(
          label: l10n.inviteCreateAction,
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
        error: (e, _) => Text(
          // 不是故障。兩處共用同一份文案——分開寫的話，同一個 403 會在
          // 「按下去」與「讀清單」上講出兩句不同的話
          inviteErrorText(e),
          style: UepText.serif(size: 13, color: s.inkMute, height: 1.7),
        ),
        // 唯讀權杖不是邀請碼（沒有 QR／加發 agent 那一套），在
        // ReadonlyTokenManager 另外管理
        data: (all) {
          final tokens = all.where((t) => t.audience != 'readonly').toList();
          return tokens.isEmpty
            ? Text(l10n.inviteNoneIssued,
                style: UepText.serif(size: 13, color: s.inkMute))
            : _limited([
                for (final t in tokens)
                  Container(
                    padding: const EdgeInsets.symmetric(vertical: 9),
                    decoration: BoxDecoration(
                        border:
                            Border(top: BorderSide(color: s.line))),
                    child: Row(children: [
                      Expanded(
                        child: Column(
                          crossAxisAlignment: CrossAxisAlignment.start,
                          children: [
                            Row(children: [
                              Flexible(
                                child: Text(
                                    t.label.isEmpty
                                        ? l10n.commonUnnamed
                                        : t.label,
                                    overflow: TextOverflow.ellipsis,
                                    style: UepText.sans(
                                        size: 13.5,
                                        weight: FontWeight.w600,
                                        color: s.inkTitle)),
                              ),
                              if (t.audience == 'agent') ...[
                                const SizedBox(width: 6),
                                MonoLabel('Agent',
                                    size: 8,
                                    color: UepColors.gold,
                                    letterSpacing: 1.2),
                              ],
                            ]),
                            const SizedBox(height: 2),
                            Text(
                              t.lastUsedAt == null
                                  // 從沒用過通常表示邀請沒送到，而不是對方不想用
                                  ? l10n.inviteNeverUsed(
                                      relativeTime(t.createdAt))
                                  : l10n.inviteLastUsed(
                                      relativeTime(t.lastUsedAt!)),
                              style: UepText.mono(size: 10, color: s.inkMute),
                            ),
                          ],
                        ),
                      ),
                      // agent 憑證的交付形式完全不同（裸 token vs 邀請碼），
                      // 共用一個按鈕的話主持人會把邀請碼給 agent，而對方
                      // 貼不進去——症狀是「照做了卻連不上」
                      if (t.audience == 'agent')
                        IconButton(
                          tooltip: l10n.inviteShowAgentToken,
                          visualDensity: VisualDensity.compact,
                          onPressed: () => _showAgentToken(t.token, t.label),
                          icon: Icon(Icons.smart_toy_outlined,
                              size: 15, color: s.inkMute),
                        )
                      else ...[
                        IconButton(
                          tooltip: l10n.inviteShowCode,
                          visualDensity: VisualDensity.compact,
                          onPressed: () => _showCode(t.token, t.label),
                          icon: Icon(Icons.qr_code_2,
                              size: 15, color: s.inkMute),
                        ),
                        IconButton(
                          tooltip: l10n.inviteAddAgentToken,
                          visualDensity: VisualDensity.compact,
                          onPressed: _busy ? null : () => _addAgentToken(t),
                          icon: Icon(Icons.add_moderator_outlined,
                              size: 15, color: s.inkMute),
                        ),
                      ],
                      IconButton(
                        tooltip: l10n.inviteRotateAction,
                        visualDensity: VisualDensity.compact,
                        onPressed: _busy ? null : () => _rotate(t),
                        icon: Icon(Icons.autorenew,
                            size: 15, color: s.inkMute),
                      ),
                      IconButton(
                        tooltip: l10n.inviteRevokeAction,
                        visualDensity: VisualDensity.compact,
                        onPressed: () => _revoke(t.token, t.label),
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

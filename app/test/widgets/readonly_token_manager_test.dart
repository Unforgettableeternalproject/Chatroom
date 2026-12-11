import 'package:chatroom_app/api/tokens_api.dart';
import 'package:chatroom_app/core/theme/uep_theme.dart';
import 'package:chatroom_app/l10n/app_localizations.dart';
import 'package:chatroom_app/state/app_providers.dart';
import 'package:chatroom_app/state/assignments_providers.dart';
import 'package:chatroom_app/widgets/invite_manager.dart';
import 'package:chatroom_app/widgets/readonly_token_manager.dart';
import 'package:dio/dio.dart';
import 'package:flutter/material.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:google_fonts/google_fonts.dart';

class _FakeTokensApi extends TokensApi {
  _FakeTokensApi() : super(Dio());

  final created = <String>[];
  final revoked = <String>[];

  @override
  Future<AccessToken> createReadonly({String label = ''}) async {
    created.add(label);
    return AccessToken(
      token: 'secret-plaintext',
      label: label,
      audience: 'readonly',
      createdAt: '',
    );
  }

  @override
  Future<void> revoke(String token) async => revoked.add(token);
}

const _tokens = [
  AccessToken(
      token: 'ro-1',
      label: 'dashboard',
      audience: 'readonly',
      createdAt: '2026-01-01T00:00:00Z'),
  AccessToken(
      token: 'inv-1',
      label: 'a-friend',
      audience: 'human',
      createdAt: '2026-01-01T00:00:00Z'),
];

Widget _host(_FakeTokensApi api, Widget child) => ProviderScope(
      overrides: [
        tokensApiProvider.overrideWithValue(api),
        accessTokensProvider.overrideWith((ref) async => _tokens),
      ],
      child: MaterialApp(
        theme: buildUepTheme(Brightness.dark),
        locale: const Locale('zh', 'TW'),
        localizationsDelegates: AppLocalizations.localizationsDelegates,
        supportedLocales: AppLocalizations.supportedLocales,
        home: Scaffold(
          body: Align(
            alignment: Alignment.topLeft,
            child: SizedBox(width: 600, child: child),
          ),
        ),
      ),
    );

void main() {
  setUpAll(() => GoogleFonts.config.allowRuntimeFetching = false);

  testWidgets('只列唯讀權杖，邀請碼清單不含它', (tester) async {
    tester.view.physicalSize = const Size(1000, 1400);
    tester.view.devicePixelRatio = 1;
    addTearDown(tester.view.reset);

    await tester.pumpWidget(
        _host(_FakeTokensApi(), const ReadonlyTokenManager()));
    await tester.pumpAndSettle();
    expect(find.text('dashboard'), findsOneWidget);
    expect(find.text('a-friend'), findsNothing);

    await tester
        .pumpWidget(_host(_FakeTokensApi(), const InviteManager()));
    await tester.pumpAndSettle();
    expect(find.text('a-friend'), findsOneWidget);
    expect(find.text('dashboard'), findsNothing);
  });

  testWidgets('發行：帶 label、明碼只在對話框出現一次；撤銷：呼叫 revoke',
      (tester) async {
    tester.view.physicalSize = const Size(1000, 1400);
    tester.view.devicePixelRatio = 1;
    addTearDown(tester.view.reset);
    final api = _FakeTokensApi();

    await tester.pumpWidget(_host(api, const ReadonlyTokenManager()));
    await tester.pumpAndSettle();
    expect(find.text('secret-plaintext'), findsNothing);

    await tester.enterText(
        find.byKey(const ValueKey('readonly-label')), 'my-system');
    await tester.tap(find.text('發行權杖'));
    await tester.pumpAndSettle();
    expect(api.created, ['my-system']);
    expect(find.text('secret-plaintext'), findsOneWidget);
    expect(find.text('權杖只顯示這一次，請現在複製保存。'), findsOneWidget);

    await tester.tap(find.text('關閉'));
    await tester.pumpAndSettle();
    // 對話框關掉之後不會再出現明碼
    expect(find.text('secret-plaintext'), findsNothing);

    await tester.tap(find.byKey(const ValueKey('readonly-revoke-ro-1')));
    await tester.pumpAndSettle();
    await tester.tap(find.text('撤銷').last);
    await tester.pumpAndSettle();
    expect(api.revoked, ['ro-1']);
  });
}

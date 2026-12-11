"""session key 的解析優先序（G1：Codex 側的身分分裂）。

審核用Codex 在自己身上實證的病理：Codex 原生的身分是 ``CODEX_THREAD_ID``
（與 writer lock 同值），但 bridge 每個進程自己生一把 ``codex-{uuid12}``。
於是 App 掃得到 writer lock 的那個 UUID，房內的 participant 卻掛在 uuid
fallback 上，兩者沒有任何 join/route 關係——**指派送到一把 key 上、監看掛在
另一把上，永遠不會醒，而且不會有任何錯誤訊息**。

修法是讓 resolver 對齊原生身分。這裡釘住優先序，以及**跨 kind 不採用**那條
——它鏡像 claude 分支的舊教訓：從 Claude session 的 shell 拉起的 Codex 會
繼承母環境變數，不設防就會與母 session 撞 key。
"""

import sys

import pytest

from chatroom_mcp import identity

_ALL = (
    "CHATROOM_SESSION_KEY",
    "CLAUDE_CODE_SESSION_ID",
    "CODEX_THREAD_ID",
    "CODEX_SESSION_ID",
    "ANTIGRAVITY_CONVERSATION_ID",
)


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    """每條測試從空白環境開始——否則跑測試那台機器自己的 session id 會
    洩進來，結果隨開發者的環境而變。"""
    for name in _ALL:
        monkeypatch.delenv(name, raising=False)


@pytest.fixture(autouse=True)
def _isolated_agy_root(monkeypatch, tmp_path):
    """gemini 的 presence 推導會讀本機 ~/.gemini；測試一律指到空的暫存根，
    並清掉進程快取，否則開發機上正在跑的 agy 對話會洩進來。"""
    monkeypatch.setattr(identity, "_agy_cli_root", lambda: tmp_path / "no-agy")


class TestCodex:
    def test_thread_id_wins_over_uuid(self, monkeypatch):
        """有 CODEX_THREAD_ID 就用它——那是 Codex 的原生身分，也是 App 掃
        writer lock 時看到的那一把。"""
        monkeypatch.setenv("CODEX_THREAD_ID", "01a05774-2650-7e53")
        assert identity.session_key("codex") == "codex-01a05774-2650-7e53"

    def test_session_id_is_the_fallback(self, monkeypatch):
        """沒有 thread id 時退到 CODEX_SESSION_ID。"""
        monkeypatch.setenv("CODEX_SESSION_ID", "fallback-id")
        assert identity.session_key("codex") == "codex-fallback-id"

    def test_thread_id_beats_session_id(self, monkeypatch):
        """兩個都有時以 thread id 為準——writer lock 用的是它。"""
        monkeypatch.setenv("CODEX_THREAD_ID", "thread")
        monkeypatch.setenv("CODEX_SESSION_ID", "session")
        assert identity.session_key("codex") == "codex-thread"

    def test_explicit_key_still_wins(self, monkeypatch):
        """顯式設定優先於一切——那是「固定人格」的特殊部署用法。"""
        monkeypatch.setenv("CHATROOM_SESSION_KEY", "codex-main")
        monkeypatch.setenv("CODEX_THREAD_ID", "01a05774")
        assert identity.session_key("codex") == "codex-main"

    def test_uuid_remains_the_last_resort(self, monkeypatch):
        """什麼都沒有時仍要生一把——**最後防線不能拿掉**。

        沒有它的話，跑在不提供這些變數的環境裡的 Codex 會完全沒有身分，
        那比每次換一把更糟。
        """
        key = identity.session_key("codex")
        assert key.startswith("codex-")
        assert len(key) > len("codex-")


class TestCrossKindIsolation:
    """**跨 kind 不採用**：這是 claude 分支學過一次的教訓，鏡像過來。

    從 Claude session 的 shell 拉起的 Codex 會繼承母 session 的
    ``CLAUDE_CODE_SESSION_ID``；反過來，Codex 環境裡拉起的 Claude 也可能
    看得到 ``CODEX_*``。任一方向不設防，兩個進程就會撞到同一把 key，
    而 join 冪等會把它們合併成同一個 participant——訊息混流，兩邊都不報錯。
    """

    def test_claude_does_not_take_codex_thread_id(self, monkeypatch):
        monkeypatch.setenv("CODEX_THREAD_ID", "01a05774")
        key = identity.session_key("claude")
        assert "01a05774" not in key

    def test_codex_does_not_take_claude_session_id(self, monkeypatch):
        monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "10a87308")
        key = identity.session_key("codex")
        assert "10a87308" not in key

    def test_other_kinds_take_neither(self, monkeypatch):
        monkeypatch.setenv("CODEX_THREAD_ID", "01a05774")
        monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "10a87308")
        key = identity.session_key("other")
        assert "01a05774" not in key and "10a87308" not in key


class TestStability:
    """**同一個環境重算要得到同一把 key**——那是整個修法的重點。

    bridge 進程會重啟（MCP 重連、Codex 重開），而每次重啟換一把 key 正是
    G1 的病。這條測試把「穩定」變成可驗證的性質，而不是靠實作看起來對。
    """

    def test_codex_key_survives_a_restart(self, monkeypatch):
        monkeypatch.setenv("CODEX_THREAD_ID", "01a05774-2650")
        first = identity.session_key("codex")
        second = identity.session_key("codex")   # 等同進程重啟後重算
        assert first == second

    def test_uuid_fallback_is_the_unstable_one(self, monkeypatch):
        """對照組：沒有原生身分時**本來就會**每次不同。

        這條不是要修的行為，是要**證明上面那條測到了東西**——若 fallback
        也碰巧穩定，穩定性測試就會在實作壞掉時仍然綠。
        """
        assert identity.session_key("codex") != identity.session_key("codex")


class TestGemini:
    def test_conversation_id_is_native_identity(self, monkeypatch):
        """agy 的 ANTIGRAVITY_CONVERSATION_ID 是 session 身分：
        key 為 gemini-<id>，App 轉送以同一把 key 認人。"""
        monkeypatch.setenv("ANTIGRAVITY_CONVERSATION_ID", "35b3994a-8643")
        assert identity.session_key("gemini") == "gemini-35b3994a-8643"

    def test_explicit_key_still_wins(self, monkeypatch):
        monkeypatch.setenv("CHATROOM_SESSION_KEY", "gemini-main")
        monkeypatch.setenv("ANTIGRAVITY_CONVERSATION_ID", "35b3994a")
        assert identity.session_key("gemini") == "gemini-main"

    def test_no_variable_falls_back_to_generated(self):
        key = identity.session_key("gemini")
        assert key.startswith("gemini-") and len(key) == len("gemini-") + 12

    @pytest.mark.parametrize("kind", ["claude", "codex", "other"])
    def test_other_kinds_ignore_the_variable(self, monkeypatch, kind):
        """跨 kind 不採用：從 agy 拉起的其他 agent 會繼承母環境。"""
        monkeypatch.setenv("ANTIGRAVITY_CONVERSATION_ID", "35b3994a")
        assert "35b3994a" not in identity.session_key(kind)

    def test_gemini_ignores_other_platform_variables(self, monkeypatch):
        monkeypatch.setenv("CODEX_THREAD_ID", "t1")
        monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "c1")
        key = identity.session_key("gemini")
        assert key not in ("gemini-t1", "gemini-c1")  # 隨機尾碼可能含 "c1"，不能比子字串


class TestGeminiPresence:
    """agy 的 MCP 子進程拿不到 ANTIGRAVITY_CONVERSATION_ID（v1.3.0-rc2 實測），
    改由 presence lock 推導：**唯一被鎖住**的 UUID 檔才採用，其餘不猜。"""

    A = "8974359d-401a-499a-8f0d-380ff07497e4"
    B = "11111111-2222-3333-4444-555555555555"

    @pytest.fixture(autouse=True)
    def _presence_root(self, monkeypatch, tmp_path):
        root = tmp_path / "antigravity-cli"
        (root / "presence").mkdir(parents=True)
        monkeypatch.setattr(identity, "_agy_cli_root", lambda: root)
        self.presence = root / "presence"
        self._held = []
        yield
        for release in self._held:
            release()

    def _lock(self, name: str) -> None:
        """真的鎖住 presence/<name>.lock（另一個 handle，模擬 agy 持鎖）。"""
        path = self.presence / f"{name}.lock"
        path.write_bytes(b"")
        fh = open(path, "r+b", buffering=0)
        if sys.platform == "win32":
            import msvcrt
            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)

            def release():
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
                fh.close()
        else:
            import fcntl
            fcntl.lockf(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)

            def release():
                fcntl.lockf(fh, fcntl.LOCK_UN)
                fh.close()
        self._held.append(release)

    def test_single_held_lock_becomes_the_key(self):
        self._lock(self.A)
        (self.presence / f"{self.B}.lock").write_bytes(b"")  # 殘留、未鎖
        assert identity.session_key("gemini") == f"gemini-{self.A}"

    def test_no_held_lock_falls_back_with_reason(self, capsys):
        (self.presence / f"{self.A}.lock").write_bytes(b"")
        key = identity.session_key("gemini")
        assert key.startswith("gemini-") and self.A not in key
        assert "沒有被鎖住" in capsys.readouterr().err

    def test_missing_presence_dir_falls_back_with_reason(self, capsys):
        self.presence.rmdir()
        key = identity.session_key("gemini")
        assert len(key) == len("gemini-") + 12
        assert "沒有被鎖住" in capsys.readouterr().err

    def test_multiple_held_locks_do_not_guess(self, capsys):
        self._lock(self.A)
        self._lock(self.B)
        key = identity.session_key("gemini")
        assert self.A not in key and self.B not in key
        err = capsys.readouterr().err
        assert "2 個" in err and "CHATROOM_SESSION_KEY" in err

    def test_non_uuid_filenames_are_ignored(self):
        self._lock("not-a-uuid")
        self._lock(self.A)
        assert identity.session_key("gemini") == f"gemini-{self.A}"

    def test_env_var_beats_presence(self, monkeypatch):
        self._lock(self.A)
        monkeypatch.setenv("ANTIGRAVITY_CONVERSATION_ID", "from-env")
        assert identity.session_key("gemini") == "gemini-from-env"

    def test_explicit_key_beats_presence(self, monkeypatch):
        self._lock(self.A)
        monkeypatch.setenv("CHATROOM_SESSION_KEY", "gemini-main")
        assert identity.session_key("gemini") == "gemini-main"

    @pytest.mark.parametrize("kind", ["claude", "codex", "other"])
    def test_other_kinds_ignore_presence(self, kind):
        self._lock(self.A)
        assert self.A not in identity.session_key(kind)

    def test_probe_does_not_hold_the_lock(self):
        """探測後 agy 的鎖仍只有它自己持有：另一個 handle 照樣讀得到被鎖狀態，
        且我們沒有把檔案留在被鎖定的狀態（釋放後探測回 False）。"""
        self._lock(self.A)
        path = self.presence / f"{self.A}.lock"
        assert identity._lock_is_held(path) is True
        self._held.pop()()
        assert identity._lock_is_held(path) is False


class TestLatePresence:
    """agy 起 MCP 時往往還沒取得 presence 鎖：import 時推不出來**不能**永久
    定案成隨機 key。推不出來時每次需要都重試，一旦推到才固定。"""

    A = TestGeminiPresence.A
    B = TestGeminiPresence.B

    @pytest.fixture(autouse=True)
    def _presence_root(self, monkeypatch, tmp_path):
        root = tmp_path / "antigravity-cli"
        (root / "presence").mkdir(parents=True)
        monkeypatch.setattr(identity, "_agy_cli_root", lambda: root)
        self.presence = root / "presence"
        self._lock = TestGeminiPresence._lock.__get__(self)
        self._held = []
        yield
        for release in self._held:
            release()

    def test_lock_appearing_after_first_call_is_picked_up(self):
        r = identity.SessionKeyResolver("gemini")
        first = r.get()
        assert first.startswith("gemini-") and self.A not in first
        self._lock(self.A)
        assert r.get() == f"gemini-{self.A}"

    def test_fallback_is_stable_while_unresolved(self):
        r = identity.SessionKeyResolver("gemini")
        assert r.get() == r.get()

    def test_once_derived_it_is_fixed(self):
        self._lock(self.A)
        r = identity.SessionKeyResolver("gemini")
        assert r.get() == f"gemini-{self.A}"
        self._held.pop()()
        self._lock(self.B)
        assert r.get() == f"gemini-{self.A}"

    def test_unresolved_reason_is_not_spammed(self, capsys):
        r = identity.SessionKeyResolver("gemini")
        for _ in range(3):
            r.get()
        assert capsys.readouterr().err.count("沒有被鎖住") == 1

    def test_other_kinds_are_fixed_at_first_call(self, monkeypatch):
        r = identity.SessionKeyResolver("claude")
        first = r.get()
        monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "late")
        assert r.get() == first


class TestLatePresenceWatcherAndState:
    CONV = TestGeminiPresence.A

    def _arm(self, monkeypatch, tmp_path):
        root = tmp_path / "antigravity-cli"
        (root / "presence").mkdir(parents=True)
        monkeypatch.setattr(identity, "_agy_cli_root", lambda: root)
        monkeypatch.delenv("CHATROOM_SESSION_KEY", raising=False)
        return root / "presence" / f"{self.CONV}.lock"

    def _hold(self, lock):
        lock.write_bytes(b"")
        fh = open(lock, "r+b", buffering=0)
        if sys.platform == "win32":
            import msvcrt
            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.lockf(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return fh

    def test_watcher_picks_up_presence_after_construction(self, fake_hub, tmp_path, monkeypatch):
        from test_watch import make_watcher
        lock = self._arm(monkeypatch, tmp_path)
        monkeypatch.setenv("CHATROOM_AGENT_KIND", "gemini")
        w = make_watcher(fake_hub, tmp_path, monkeypatch)
        early = w.session_key
        assert self.CONV not in early and w.session_key == early
        fh = self._hold(lock)
        try:
            assert w.session_key == f"gemini-{self.CONV}"
        finally:
            fh.close()

    def test_state_not_pinned_to_fallback_key_before_join(self, tmp_path, monkeypatch):
        from chatroom_mcp import server as srv
        lock = self._arm(monkeypatch, tmp_path)
        monkeypatch.delenv("CHATROOM_STATE_PATH", raising=False)
        monkeypatch.setenv("USERPROFILE", str(tmp_path))
        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.setattr(srv, "AGENT_KIND", "gemini")
        monkeypatch.setattr(srv, "_session_resolver", identity.SessionKeyResolver("gemini"))
        monkeypatch.setattr(srv, "_state", None)
        first = srv.state()
        assert srv._state is None                      # 退路 key：不快取
        fh = self._hold(lock)
        try:
            srv.state()
            assert srv._state is not None              # 推到後才固定
            assert srv._current_session_key() == f"gemini-{self.CONV}"
        finally:
            fh.close()

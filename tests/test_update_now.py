""" "Simdi guncelle` really asks the providers, and says what it did."""

import subprocess
import threading
import time
from typing import Any

import pytest

from berkut_token_report import cli, collector, i18n, quotas, tray
from berkut_token_report.config import Settings, load_settings
from berkut_token_report.dashboard import build
from berkut_token_report.storage import db
from conftest import Env


def agy_answer() -> dict[str, dict[str, Any]]:
    return {"antigravity": {"secondary": quotas.window(40, 10080, time.time() + 3600)}}


def test_manual_update_ignores_the_long_interval_but_not_a_second_click(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    env.collect()
    calls: list[int] = []

    def query(dropped: list[str] | None = None) -> dict[str, dict[str, Any]]:
        calls.append(1)
        return agy_answer()

    monkeypatch.setattr(quotas, "query_agy", query)
    settings = Settings()
    settings.raw["agy_quota_command"] = True
    with env.db() as conn:
        assert quotas.refresh(conn, env.paths, settings) == {"antigravity": "asked"}
        assert quotas.refresh(conn, env.paths, settings, manual=True) == {"antigravity": "skipped"}  # seconds later
        conn.execute("UPDATE meta SET value=? WHERE key='agy_checked'", (str(time.time() - 90),))
        conn.commit()
        assert quotas.refresh(conn, env.paths, settings) == {"antigravity": "skipped"}  # the scheduled pace is kept
        assert quotas.refresh(conn, env.paths, settings, manual=True) == {"antigravity": "asked"}
        settings.raw["agy_quota_command"] = False
        assert quotas.refresh(conn, env.paths, settings, manual=True) == {}
        settings.raw.update(agy_quota_command=True, providers={"antigravity": False})
        assert quotas.refresh(conn, env.paths, settings, manual=True) == {}
    assert len(calls) == 2


def test_collect_now_prints_the_outcome(
    env: Env, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    asked: list[bool] = []

    def refresh(conn: object, paths: object, settings: object, *, manual: bool = False) -> dict[str, str]:
        asked.append(manual)
        return {"codex": "asked", "claude": "error"}

    monkeypatch.setattr(quotas, "refresh", refresh)
    home = str(env.paths.home)
    assert cli.main(["--home", home, "collect"]) == 0
    assert "kota" not in capsys.readouterr().out
    assert cli.main(["--home", home, "collect", "--now"]) == 0
    assert asked == [False, True] and capsys.readouterr().out.startswith("kota codex: soruldu\nkota claude: hata\n")


def test_manual_update_waits_for_a_running_collector(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    env.collect()
    held, release = threading.Event(), threading.Event()

    def other() -> None:
        with collector.single_instance(env.paths.lock):
            held.set()
            release.wait(20)

    thread = threading.Thread(target=other)
    thread.start()
    held.wait(5)
    assert env.collect() == collector.EXIT_BUSY  # the scheduled run steps aside, as before
    threading.Timer(1, release.set).start()
    assert env.collect(manual=True) == 0
    thread.join()


def test_paused_tracking_asks_nobody(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    env.collect()
    env.paths.pause_flag.touch()
    monkeypatch.setattr(quotas, "refresh", lambda *args, **kw: pytest.fail("paused"))
    assert env.collect(manual=True) == collector.EXIT_PAUSED


@pytest.mark.parametrize(
    "code, out, expected",
    [
        (0, "kota codex: soruldu\nkota claude: soruldu\n", "Güncellendi. Kota soruldu: Codex, Claude."),
        (0, "kota codex: atlandı\n", "Güncellendi. Bir dakika içinde sorulduğu için yeniden sorulmadı: Codex."),
        (
            0,
            "kota antigravity: hata\nkota codex: soruldu\n",
            "Güncellendi. Kota soruldu: Codex. Kota okunamadı, son ölçüm duruyor: AGY.",
        ),
        (
            0,
            "kota claude: beklemede\n",
            "Güncellendi. Sağlayıcı çok sık sorulduğu için bekletiyor, son ölçüm duruyor: Claude.",
        ),
        (0, "", "Güncellendi. Kota sorgusu kapalı."),
        (1, "kota codex: soruldu\n", "Güncelleme eksik bitti; ayrıntı Tanılama'da. Kota soruldu: Codex."),
        (2, "", "Güncelleme başarısız; ayrıntı Tanılama'da."),
        (3, "", "Başka bir güncelleme hâlâ sürüyor; istek yapılamadı. Biraz sonra yeniden deneyin."),
        (4, "", "Takip duraklatılmış; hiçbir şey sorulmadı. Önce Takibi sürdür'ü seçin."),
    ],
)
def test_the_tray_says_what_happened(monkeypatch: pytest.MonkeyPatch, code: int, out: str, expected: str) -> None:
    commands: list[list[str]] = []

    def run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        commands.append(cmd)
        return subprocess.CompletedProcess(cmd, code, out, "")

    monkeypatch.setattr(subprocess, "run", run)
    assert tray.update_now() == expected
    assert commands[0][-2:] == ["collect", "--now"]


def test_the_overview_card_and_the_quota_tab_share_the_age_limit(env: Env) -> None:
    env.collect()
    page = env.paths.report_html.read_text(encoding="utf-8")
    assert quotas.FRESH_SECONDS == Settings().quota_fresh_seconds == 2700
    assert page.count("2700") == 1 and "X.ST.quota_fresh_seconds) || 2700;" in page
    assert "const quota = quotaCard();" in page


def test_the_page_says_that_it_does_not_ask_providers(env: Env) -> None:
    env.collect()
    page = env.paths.report_html.read_text(encoding="utf-8")
    assert "Sağlayıcıya sormaz" in page and "Şimdi güncelle" in page
    conn = db.connect(env.paths.db)
    try:
        shown = build.collect_data(conn, env.paths, load_settings(env.paths))["settings"]
    finally:
        conn.close()
    assert shown["codex_quota_command"] is True and shown["claude_quota_command"] is True


def test_a_changed_setting_rewrites_the_dashboard_before_it_collects(monkeypatch: pytest.MonkeyPatch) -> None:
    ran: list[str] = []

    def run(argv: list[str], **_kwargs: object) -> subprocess.CompletedProcess[bytes]:
        ran.append(argv[-1])
        return subprocess.CompletedProcess(argv, 2 if argv[-1] == "report" else 0)

    monkeypatch.setattr(subprocess, "run", run)
    tray.apply_settings()
    assert ran == ["report", "collect"]  # the collection also runs when the rewrite fails


def test_the_new_language_reaches_the_page_while_tracking_is_paused(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(i18n.ENV_LANGUAGE)
    env.collect()
    env.paths.pause_flag.touch()
    for language in ("en", "tr"):
        env.paths.settings.write_text(f'{{"language": "{language}"}}', encoding="utf-8")
        assert cli.main(["--home", str(env.paths.home), "report"]) == 0
        assert f'"lang": "{language}"' in env.paths.report_html.read_text(encoding="utf-8")

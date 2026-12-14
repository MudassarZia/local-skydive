"""Unit tests for safe Windows Start App launcher (shell:AppsFolder, aliases, security blocks)."""

from __future__ import annotations

from local_skydive.control.app_launcher import (
    InstalledApp,
    enumerate_installed_apps,
    has_unsafe_launch_syntax,
    launch_windows_app,
    resolve_installed_app,
    sanitize_app_query,
)

SAMPLE_CATALOG = [
    InstalledApp(name="Google Chrome", app_id="Chrome"),
    InstalledApp(name="Microsoft Edge", app_id="MSEdge"),
    InstalledApp(name="Notepad", app_id="Microsoft.WindowsNotepad_8wekyb3d8bbwe!App"),
    InstalledApp(
        name="Outlook",
        app_id="Microsoft.OutlookForWindows_8wekyb3d8bbwe!Microsoft.OutlookforWindows",
    ),
    InstalledApp(name="Calculator", app_id="Microsoft.WindowsCalculator_8wekyb3d8bbwe!App"),
    InstalledApp(
        name="Settings",
        app_id="windows.immersivecontrolpanel_cw5n1h2txyewy!microsoft.windows.immersivecontrolpanel",
    ),
    InstalledApp(name="File Explorer", app_id="Microsoft.Windows.Explorer"),
    InstalledApp(name="Terminal", app_id="Microsoft.WindowsTerminal_8wekyb3d8bbwe!App"),
    InstalledApp(
        name="Windows PowerShell 5.1",
        app_id="{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\\WindowsPowerShell\\v1.0\\powershell.exe",
    ),
    InstalledApp(
        name="Command Prompt",
        app_id="{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\\cmd.exe",
    ),
]


def test_sanitize_and_semantic_aliases_resolve_mail_notepad_chrome_and_settings() -> None:
    assert sanitize_app_query("  open my mail app! ") == "mail"
    assert sanitize_app_query("the Notepad application") == "Notepad"

    # "my mail" / "mail" / "email" resolve cleanly to Outlook on Windows 11
    for q in ("my mail", "mail", "email", "inbox", "Outlook"):
        app = resolve_installed_app(q, SAMPLE_CATALOG, block_terminals=True)
        assert app is not None and app.name == "Outlook"

    assert resolve_installed_app("notepad", SAMPLE_CATALOG).name == "Notepad"  # type: ignore[union-attr]
    assert resolve_installed_app("chrome", SAMPLE_CATALOG).name == "Google Chrome"  # type: ignore[union-attr]
    assert resolve_installed_app("calc", SAMPLE_CATALOG).name == "Calculator"  # type: ignore[union-attr]
    assert resolve_installed_app("files", SAMPLE_CATALOG).name == "File Explorer"  # type: ignore[union-attr]
    assert resolve_installed_app("windows settings", SAMPLE_CATALOG).name == "Settings"  # type: ignore[union-attr]


def test_app_launcher_blocks_terminals_security_tools_and_shell_injection() -> None:
    executed: list[str] = []

    def fake_exec(target: str) -> bool:
        executed.append(target)
        return True

    # Shell injection / CLI flags / empty queries always rejected
    for bad in ("", "notepad & calc", "notepad; dir", "cmd /c whoami", "powershell -enc AAA", "a|b", "regedit", "diskpart"):
        res = launch_windows_app(bad, block_terminals=True, catalog_provider=lambda: SAMPLE_CATALOG, executor=fake_exec)
        assert res.launched is False
    assert executed == []
    assert has_unsafe_launch_syntax("notepad & calc") is True

    # Terminals blocked when block_terminals=True
    for term_q in ("powershell", "Windows PowerShell 5.1", "cmd", "Command Prompt", "Terminal", "wt"):
        res = launch_windows_app(term_q, block_terminals=True, catalog_provider=lambda: SAMPLE_CATALOG, executor=fake_exec)
        assert res.launched is False
    assert executed == []

    # Terminals allowed when explicitly opted out (block_terminals=False)
    res_term_ok = launch_windows_app(
        "Terminal",
        block_terminals=False,
        catalog_provider=lambda: SAMPLE_CATALOG,
        executor=fake_exec,
    )
    assert res_term_ok.launched is True
    assert res_term_ok.app_name == "Terminal"
    assert executed[-1] == "shell:AppsFolder\\Microsoft.WindowsTerminal_8wekyb3d8bbwe!App"

    # Normal app launch uses shell:AppsFolder cleanly
    res_mail = launch_windows_app(
        "my mail",
        block_terminals=True,
        catalog_provider=lambda: SAMPLE_CATALOG,
        executor=fake_exec,
    )
    assert res_mail.launched is True
    assert res_mail.app_name == "Outlook"
    assert executed[-1].startswith("shell:AppsFolder\\Microsoft.OutlookForWindows")


def test_builtin_exe_fallback_and_live_windows_catalog_enumeration() -> None:
    executed: list[str] = []
    res = launch_windows_app(
        "Notepad",
        block_terminals=True,
        catalog_provider=lambda: [],
        executor=lambda target: (executed.append(target), True)[1],
    )
    assert res.launched is True
    assert executed and executed[0].lower().endswith("notepad.exe")

    # Real Windows shell:AppsFolder COM enumeration works without spawning any shell
    live_apps = enumerate_installed_apps(force_refresh=True)
    assert len(live_apps) > 0
    names_lower = {a.name.lower() for a in live_apps}
    assert "notepad" in names_lower or "settings" in names_lower or "file explorer" in names_lower

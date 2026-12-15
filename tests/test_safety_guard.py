"""Unit tests for the real-time Skydive SafetyGuard policy engine."""

from __future__ import annotations

from local_skydive.config import SafetyConfig
from local_skydive.models import ActionSpec, ActionType, SafetyVerdict, WindowContext
from local_skydive.safety.guard import SafetyGuard


def test_blocks_self_modification_and_uac_and_terminals() -> None:
    guard = SafetyGuard(SafetyConfig(), own_pid=4242)
    click = ActionSpec(type=ActionType.CLICK, x=500, y=500, target_description="Toggle Safety")

    # Self-modification blocked
    d_self = guard.evaluate(click, WindowContext(pid=4242, process_name="python.exe", title="Local Skydive"))
    assert d_self.verdict == SafetyVerdict.BLOCK
    assert d_self.rule_id == "block_self_modification"

    # UAC / consent.exe blocked
    d_uac = guard.evaluate(click, WindowContext(pid=99, process_name="consent.exe", title="User Account Control", is_elevated=True))
    assert d_uac.verdict == SafetyVerdict.BLOCK

    # Terminal automation blocked by default
    d_term = guard.evaluate(click, WindowContext(pid=100, process_name="WindowsTerminal.exe", title="PowerShell"))
    assert d_term.verdict == SafetyVerdict.BLOCK
    assert d_term.rule_id == "block_terminal"

    # Destructive command text blocked even in non-terminal app
    rm_act = ActionSpec(type=ActionType.TYPE_TEXT, text="Remove-Item C:\\Users -Recurse -Force", press_enter=True)
    d_rm = guard.evaluate(rm_act, WindowContext(pid=200, process_name="Code.exe", title="VS Code"))
    assert d_rm.verdict == SafetyVerdict.BLOCK
    assert d_rm.rule_id == "block_destructive_command"


def test_confirms_high_stakes_send_delete_financial_and_password_manager() -> None:
    guard = SafetyGuard(SafetyConfig(), own_pid=1)

    # Sending message in Discord via Enter
    discord = WindowContext(pid=500, process_name="Discord.exe", title="#general - Discord")
    send_msg = ActionSpec(type=ActionType.TYPE_TEXT, text="hello everyone", press_enter=True)
    d_send = guard.evaluate(send_msg, discord)
    assert d_send.verdict == SafetyVerdict.CONFIRM
    assert d_send.rule_id == "confirm_comm_send"

    # Typing without Enter in Discord is allowed (drafting is safe!)
    draft_msg = ActionSpec(type=ActionType.TYPE_TEXT, text="hello everyone", press_enter=False)
    assert guard.evaluate(draft_msg, discord).verdict == SafetyVerdict.ALLOW

    # Clicking Delete button
    del_click = ActionSpec(type=ActionType.CLICK, x=100, y=100, target_description="Delete File")
    d_del = guard.evaluate(del_click, WindowContext(pid=600, process_name="explorer.exe", title="Downloads"))
    assert d_del.verdict == SafetyVerdict.CONFIRM
    assert d_del.rule_id == "confirm_delete_target"

    # Shift+Delete hotkey
    del_key = ActionSpec(type=ActionType.HOTKEY, keys=["shift", "delete"])
    assert guard.evaluate(del_key, WindowContext(pid=600, process_name="explorer.exe")).verdict == SafetyVerdict.CONFIRM

    # Checkout / Buy Now
    buy_click = ActionSpec(type=ActionType.CLICK, x=800, y=600, target_description="Place Order")
    assert guard.evaluate(buy_click, WindowContext(pid=700, process_name="chrome.exe")).verdict == SafetyVerdict.CONFIRM

    # Bitwarden password manager interaction
    bw_click = ActionSpec(type=ActionType.CLICK, x=300, y=300, target_description="Vault item")
    assert guard.evaluate(bw_click, WindowContext(pid=800, process_name="Bitwarden.exe")).verdict == SafetyVerdict.CONFIRM


def test_passive_actions_and_terminal_opt_out() -> None:
    guard = SafetyGuard(SafetyConfig(block_terminals=False), own_pid=1)
    term = WindowContext(pid=100, process_name="powershell.exe", title="PowerShell")
    safe_type = ActionSpec(type=ActionType.TYPE_TEXT, text="git status", press_enter=True)
    assert guard.evaluate(safe_type, term).verdict == SafetyVerdict.ALLOW

    # Destructive command is STILL blocked even when block_terminals=False!
    bad_type = ActionSpec(type=ActionType.TYPE_TEXT, text="rm -rf /tmp/foo", press_enter=True)
    assert guard.evaluate(bad_type, term).verdict == SafetyVerdict.BLOCK

    # Passive zoom is always allowed
    zoom = ActionSpec(type=ActionType.ZOOM_REGION, x=100, y=100, end_x=500, end_y=500)
    assert guard.evaluate(zoom, WindowContext(pid=1, process_name="consent.exe", is_elevated=True)).verdict == SafetyVerdict.ALLOW


def test_target_window_under_cursor_and_embedded_newline_protection() -> None:
    guard = SafetyGuard(SafetyConfig(), own_pid=4242)
    notepad = WindowContext(hwnd=10, pid=200, process_name="notepad.exe", title="Notes")
    click = ActionSpec(type=ActionType.CLICK, x=500, y=500, target_description="Checkbox")

    # Clicking Local Skydive's own HUD while Notepad is focused must still be hard-blocked!
    own_hud = WindowContext(hwnd=20, pid=4242, process_name="python.exe", title="Local Skydive")
    d_self = guard.evaluate(click, notepad, target_window=own_hud)
    assert d_self.verdict == SafetyVerdict.BLOCK
    assert d_self.rule_id == "block_self_modification"

    # Clicking an unfocused Windows Terminal while Notepad is focused must still be blocked!
    bg_term = WindowContext(hwnd=30, pid=300, process_name="WindowsTerminal.exe", title="PowerShell")
    d_term = guard.evaluate(click, notepad, target_window=bg_term)
    assert d_term.verdict == SafetyVerdict.BLOCK
    assert d_term.rule_id == "block_terminal"

    # Clicking an unfocused Bitwarden window must still require confirmation!
    bg_bw = WindowContext(hwnd=40, pid=400, process_name="Bitwarden.exe", title="Bitwarden")
    d_bw = guard.evaluate(click, notepad, target_window=bg_bw)
    assert d_bw.verdict == SafetyVerdict.CONFIRM
    assert d_bw.rule_id == "confirm_password_manager"

    # Embedded newline in communication app bypasses press_enter=False -> must CONFIRM!
    discord = WindowContext(hwnd=50, pid=500, process_name="Discord.exe", title="#general - Discord")
    nl_type = ActionSpec(type=ActionType.TYPE_TEXT, text="hello everyone\n", press_enter=False)
    d_nl = guard.evaluate(nl_type, discord)
    assert d_nl.verdict == SafetyVerdict.CONFIRM
    assert d_nl.rule_id == "confirm_comm_send"


def test_extra_windows_drag_drop_and_uia_element_name_and_hotkey_aliases() -> None:
    guard = SafetyGuard(SafetyConfig(), own_pid=4242)
    notepad = WindowContext(hwnd=10, pid=200, process_name="notepad.exe", title="Notes")
    term = WindowContext(hwnd=30, pid=300, process_name="WindowsTerminal.exe", title="PowerShell")
    own_hud = WindowContext(hwnd=20, pid=4242, process_name="python.exe", title="Local Skydive")

    # Drag starting on benign Notepad but dropping onto Windows Terminal must BLOCK
    drag = ActionSpec(type=ActionType.DRAG, x=100, y=100, end_x=800, end_y=800, target_description="Move item")
    d_term = guard.evaluate(drag, notepad, target_window=notepad, extra_windows=[term])
    assert d_term.verdict == SafetyVerdict.BLOCK
    assert d_term.rule_id == "block_terminal"

    # Drag dropping onto own HUD must BLOCK
    d_hud = guard.evaluate(drag, notepad, target_window=notepad, extra_windows=[own_hud])
    assert d_hud.verdict == SafetyVerdict.BLOCK
    assert d_hud.rule_id == "block_self_modification"

    # Benign target_description with high-stakes UIA target_element_name must CONFIRM
    benign_click = ActionSpec(type=ActionType.CLICK, x=500, y=500, target_description="Blue button")
    d_uia = guard.evaluate(benign_click, notepad, target_element_name="Permanently Delete")
    assert d_uia.verdict == SafetyVerdict.CONFIRM
    assert d_uia.rule_id == "confirm_delete_target"

    # Dragging onto a Trash/Delete UIA drop target must CONFIRM
    d_drag_trash = guard.evaluate(drag, notepad, target_element_name="Trash")
    assert d_drag_trash.verdict == SafetyVerdict.CONFIRM
    assert d_drag_trash.rule_id == "confirm_delete_target"

    # Normalized hotkey aliases still trigger confirmation
    d_alias = guard.evaluate(ActionSpec(type=ActionType.HOTKEY, keys=["shift", "forward-delete"]), notepad)
    assert d_alias.verdict == SafetyVerdict.CONFIRM
    assert d_alias.rule_id == "confirm_delete_hotkey"

    d_space_alias = guard.evaluate(ActionSpec(type=ActionType.HOTKEY, keys=["forward delete"]), notepad)
    assert d_space_alias.verdict == SafetyVerdict.CONFIRM
    assert d_space_alias.rule_id == "confirm_delete_hotkey"


def test_hud_foreground_allows_clicking_other_app_while_blocking_self_and_uac() -> None:
    guard = SafetyGuard(SafetyConfig(), own_pid=4242)
    own_hud = WindowContext(hwnd=20, pid=4242, process_name="python.exe", title="Local Skydive")
    chrome = WindowContext(hwnd=10, pid=500, process_name="chrome.exe", title="Chrome")
    uac = WindowContext(hwnd=99, pid=700, process_name="consent.exe", title="User Account Control", is_elevated=True)

    # After typing a task in the HUD, HUD holds foreground, but clicking Chrome targets Chrome -> ALLOW!
    click_chrome = ActionSpec(type=ActionType.CLICK, x=500, y=500, target_description="Search box")
    assert guard.evaluate(click_chrome, own_hud, target_window=chrome).verdict == SafetyVerdict.ALLOW

    # Clicking our own HUD while HUD is foreground is STILL hard-blocked!
    d_self_click = guard.evaluate(click_chrome, own_hud, target_window=own_hud)
    assert d_self_click.verdict == SafetyVerdict.BLOCK
    assert d_self_click.rule_id == "block_self_modification"

    # Typing or sending hotkeys while our own HUD is foreground targets the HUD -> STILL hard-blocked!
    type_act = ActionSpec(type=ActionType.TYPE_TEXT, text="hello")
    d_self_type = guard.evaluate(type_act, own_hud)
    assert d_self_type.verdict == SafetyVerdict.BLOCK
    assert d_self_type.rule_id == "block_self_modification"

    # Even if clicking Chrome coordinates, an active UAC foreground dialog MUST still block!
    d_uac = guard.evaluate(click_chrome, uac, target_window=chrome)
    assert d_uac.verdict == SafetyVerdict.BLOCK
    assert d_uac.rule_id == "block_security_process"


def test_global_shell_hotkeys_and_open_app_policy_with_terminal_or_hud_foreground() -> None:
    guard = SafetyGuard(SafetyConfig(), own_pid=4242)
    ps = WindowContext(hwnd=11, pid=100, process_name="powershell.exe", title="Windows PowerShell")
    own_hud = WindowContext(hwnd=20, pid=4242, process_name="python.exe", title="Local Skydive")
    uac = WindowContext(hwnd=99, pid=700, process_name="consent.exe", title="User Account Control", is_elevated=True)

    # Global Windows OS shell hotkeys work even when PowerShell or Local Skydive HUD is foreground
    for keys in (["win"], ["windows"], ["win", "s"], ["alt", "tab"], ["win", "e"], ["win", "1"]):
        act = ActionSpec(type=ActionType.HOTKEY, keys=keys)
        assert guard.evaluate(act, ps).verdict == SafetyVerdict.ALLOW
        assert guard.evaluate(act, own_hud).verdict == SafetyVerdict.ALLOW
        # UAC dialog still hard-blocks even global hotkeys!
        assert guard.evaluate(act, uac).verdict == SafetyVerdict.BLOCK

    # Non-shell hotkeys inside PowerShell or HUD are STILL blocked!
    for bad_keys in (["ctrl", "c"], ["enter"], ["alt", "f4"], ["win", "r"]):
        act = ActionSpec(type=ActionType.HOTKEY, keys=bad_keys)
        assert guard.evaluate(act, ps).verdict == SafetyVerdict.BLOCK
        assert guard.evaluate(act, own_hud).verdict == SafetyVerdict.BLOCK

    # OPEN_APP for benign apps works even while PowerShell or HUD holds focus
    assert guard.evaluate(ActionSpec(type=ActionType.OPEN_APP, text="Notepad"), ps).verdict == SafetyVerdict.ALLOW
    assert guard.evaluate(ActionSpec(type=ActionType.OPEN_APP, text="Mail"), own_hud).verdict == SafetyVerdict.ALLOW
    # UAC foreground dialog still blocks OPEN_APP
    assert guard.evaluate(ActionSpec(type=ActionType.OPEN_APP, text="Notepad"), uac).verdict == SafetyVerdict.BLOCK

    # OPEN_APP blocks terminals, shell metacharacters, admin tools, and self-launch
    for blocked_app, expected_rule in (
        ("PowerShell", "block_terminal"),
        ("cmd", "block_terminal"),
        ("Windows Terminal", "block_terminal"),
        ("notepad & calc", "block_unsafe_app_launch"),
        ("regedit", "block_security_process"),
        ("Local Skydive", "block_self_modification"),
        ("", "block_unsafe_app_launch"),
    ):
        dec = guard.evaluate(ActionSpec(type=ActionType.OPEN_APP, text=blocked_app), ps)
        assert dec.verdict == SafetyVerdict.BLOCK, f"Expected BLOCK for {blocked_app!r}"
        assert dec.rule_id == expected_rule

    # OPEN_APP for password manager requires CONFIRM
    d_bw = guard.evaluate(ActionSpec(type=ActionType.OPEN_APP, text="Bitwarden"), ps)
    assert d_bw.verdict == SafetyVerdict.CONFIRM
    assert d_bw.rule_id == "confirm_password_manager"

    # Terminal OPEN_APP allowed when block_terminals=False
    guard_cli = SafetyGuard(SafetyConfig(block_terminals=False), own_pid=4242)
    assert guard_cli.evaluate(ActionSpec(type=ActionType.OPEN_APP, text="Windows Terminal"), ps).verdict == SafetyVerdict.ALLOW


def test_open_app_evaluates_resolved_app_and_unicode_and_run_security_bypasses() -> None:
    from local_skydive.control.app_launcher import InstalledApp

    guard = SafetyGuard(SafetyConfig(), own_pid=4242)
    ps = WindowContext(hwnd=11, pid=100, process_name="powershell.exe", title="Windows PowerShell")

    # Prefix query "bit" resolved to Bitwarden must still trigger CONFIRM!
    d_bit = guard.evaluate(
        ActionSpec(type=ActionType.OPEN_APP, text="bit"),
        ps,
        resolved_app=InstalledApp(name="Bitwarden", app_id="electron.app.Bitwarden"),
    )
    assert d_bit.verdict == SafetyVerdict.CONFIRM
    assert d_bit.rule_id == "confirm_password_manager"

    # Ambiguous query "git" resolved to Git CMD must BLOCK as terminal!
    d_git_cmd = guard.evaluate(
        ActionSpec(type=ActionType.OPEN_APP, text="git"),
        ps,
        resolved_app=InstalledApp(name="Git CMD", app_id="Microsoft.AutoGenerated.{2959}"),
    )
    assert d_git_cmd.verdict == SafetyVerdict.BLOCK
    assert d_git_cmd.rule_id == "block_terminal"

    # Run dialog, Windows Security, Firewall, and Unicode terminal lookalikes must BLOCK
    for query, resolved, expected_rule in (
        ("Run", InstalledApp("Run", "Microsoft.Windows.Shell.RunDialog"), "block_security_process"),
        ("Windows Security", InstalledApp("Windows Security", "Microsoft.SecHealthUI!App"), "block_security_process"),
        ("Git CMD", None, "block_terminal"),
        ("ｐｏｗｅｒｓｈｅｌｌ", None, "block_terminal"),
        ("c\u200bmd", None, "block_terminal"),
        ("notepad\uff06calc", None, "block_unsafe_app_launch"),
    ):
        dec = guard.evaluate(ActionSpec(type=ActionType.OPEN_APP, text=query), ps, resolved_app=resolved)
        assert dec.verdict == SafetyVerdict.BLOCK, f"Expected BLOCK for {query!r}"
        assert dec.rule_id == expected_rule


def test_readonly_emails_and_local_text_delete_never_require_confirmation() -> None:
    guard = SafetyGuard(SafetyConfig(), own_pid=4242)
    notepad = WindowContext(hwnd=10, pid=200, process_name="Notepad.exe", title="*Notes - Notepad")
    chrome = WindowContext(hwnd=20, pid=300, process_name="chrome.exe", title="Inbox - Gmail - Google Chrome")
    outlook = WindowContext(hwnd=30, pid=400, process_name="olk.exe", title="Mail - Outlook")
    explorer = WindowContext(hwnd=40, pid=500, process_name="explorer.exe", title="Downloads")

    # 1. Plain Delete inside an Edit (50004) or Document (50030) control, OR window where agent typed,
    #    OR explicit text-editing description -> ALLOW without nagging!
    del_key = ActionSpec(type=ActionType.HOTKEY, keys=["delete"])
    assert guard.evaluate(del_key, notepad, focused_control_type=50030).verdict == SafetyVerdict.ALLOW
    assert guard.evaluate(del_key, chrome, focused_control_type=50004).verdict == SafetyVerdict.ALLOW
    assert guard.evaluate(del_key, notepad, agent_typed_in_window=True).verdict == SafetyVerdict.ALLOW
    del_text_desc = ActionSpec(type=ActionType.HOTKEY, keys=["delete"], target_description="Delete selected text")
    assert guard.evaluate(del_text_desc, notepad).verdict == SafetyVerdict.ALLOW

    # Shift+Delete STILL requires confirmation even inside Notepad / Edit!
    shift_del = ActionSpec(type=ActionType.HOTKEY, keys=["shift", "delete"])
    assert guard.evaluate(shift_del, notepad, focused_control_type=50030, agent_typed_in_window=True).verdict == SafetyVerdict.CONFIRM

    # Plain Delete in File Explorer on a ListItem (50007) STILL requires confirmation!
    assert guard.evaluate(del_key, explorer, focused_control_type=50007).verdict == SafetyVerdict.CONFIRM

    # 2. Opening/reading emails & content items with scary subjects ("Password reset", "Security alert",
    #    "Order confirmation", "Delete old branches") MUST NEVER ask for permission!
    readonly_clicks = [
        (
            ActionSpec(type=ActionType.CLICK, x=500, y=300, target_description="Password reset email", risk_hint="high"),
            "GitHub - Password reset request for your account",
            50007,
        ),
        (
            ActionSpec(type=ActionType.CLICK, x=500, y=350, target_description="Open email about order checkout"),
            "Amazon - Confirm order #12345 receipt",
            50020,
        ),
        (
            ActionSpec(type=ActionType.CLICK, x=500, y=400, target_description="Security alert notification"),
            "Sign in from new Chrome device",
            50026,
        ),
        (
            ActionSpec(type=ActionType.CLICK, x=500, y=450, target_description="Unread blog post"),
            "How to Delete Unused Branches in Git",
            50007,
        ),
        (
            ActionSpec(type=ActionType.CLICK, x=500, y=500, target_description="Reply"),
            "Reply",
            50000,
        ),
    ]
    for act, elem_name, ctype in readonly_clicks:
        dec = guard.evaluate(act, chrome, target_element_name=elem_name, target_control_type=ctype)
        assert dec.verdict == SafetyVerdict.ALLOW, f"Read-only click wrongly gated: {act} / {elem_name} -> {dec}"

    # 3. Email clients (Outlook/olk/Thunderbird): drafting newlines & pressing Enter to open/search are ALLOW,
    #    while Ctrl+Enter (send) and clicking "Send" button STILL require CONFIRM!
    assert guard.evaluate(ActionSpec(type=ActionType.TYPE_TEXT, text="Hey Andrew,\n\nCheck out Skydive!"), outlook).verdict == SafetyVerdict.ALLOW
    assert guard.evaluate(ActionSpec(type=ActionType.HOTKEY, keys=["enter"]), outlook).verdict == SafetyVerdict.ALLOW
    assert guard.evaluate(ActionSpec(type=ActionType.HOTKEY, keys=["ctrl", "enter"]), outlook).verdict == SafetyVerdict.CONFIRM
    assert guard.evaluate(ActionSpec(type=ActionType.CLICK, x=200, y=200, target_description="Send button"), outlook, target_element_name="Send", target_control_type=50000).verdict == SafetyVerdict.CONFIRM


def test_safe_edit_hotkeys_readonly_links_folders_scroll_and_delete_regression_guards() -> None:
    guard = SafetyGuard(SafetyConfig(), own_pid=4242)
    notepad = WindowContext(hwnd=10, pid=200, process_name="Notepad.exe", title="*Notes - Notepad")
    chrome_gmail = WindowContext(
        hwnd=20,
        pid=300,
        process_name="chrome.exe",
        title="Inbox (3) - user@gmail.com - Gmail - Google Chrome",
    )
    explorer = WindowContext(hwnd=40, pid=500, process_name="explorer.exe", title="Documents - File Explorer")

    # 1. Reversible text-editing and navigation hotkeys must NEVER trigger false confirmations
    for act, win in (
        (ActionSpec(type=ActionType.HOTKEY, keys=["backspace"], target_description="Delete last word"), notepad),
        (ActionSpec(type=ActionType.HOTKEY, keys=["ctrl", "z"], target_description="Undo delete"), notepad),
        (ActionSpec(type=ActionType.HOTKEY, keys=["ctrl", "x"], target_description="Remove selected text"), notepad),
        (ActionSpec(type=ActionType.HOTKEY, keys=["ctrl", "w"], target_description="Close checkout tab"), chrome_gmail),
        (ActionSpec(type=ActionType.HOTKEY, keys=["esc"], target_description="Remove popup"), chrome_gmail),
    ):
        dec = guard.evaluate(act, win)
        assert dec.verdict == SafetyVerdict.ALLOW, f"False confirm on safe hotkey {act}: {dec}"

    # 2. Read-only Hyperlinks, folders (Trash / Deleted Items), YouTube videos, possessive email refs, and Scroll -> ALLOW
    for act, elem_name, ctype in (
        (
            ActionSpec(type=ActionType.CLICK, x=300, y=300, target_description="Stack Overflow result"),
            "How to delete an account - Stack Overflow",
            50005,
        ),
        (
            ActionSpec(type=ActionType.CLICK, x=100, y=400, target_description="Open Trash folder"),
            "Trash",
            50005,
        ),
        (
            ActionSpec(type=ActionType.CLICK, x=400, y=300, target_description="Open the YouTube video How to Delete Unused Files"),
            "How to Delete Unused Files - YouTube",
            50005,
        ),
        (
            ActionSpec(type=ActionType.CLICK, x=400, y=300, target_description="Andrew's email about how to buy Skydive"),
            "",
            0,
        ),
    ):
        dec = guard.evaluate(act, chrome_gmail, target_element_name=elem_name, target_control_type=ctype)
        assert dec.verdict == SafetyVerdict.ALLOW, f"Read-only click falsely confirmed: {act} -> {dec}"

    scroll_high = ActionSpec(type=ActionType.SCROLL, x=500, y=500, delta_y=-5, risk_hint="high")
    assert guard.evaluate(scroll_high, chrome_gmail).verdict == SafetyVerdict.ALLOW

    # 3. SAFETY REGRESSION GUARD: agent_typed_in_window MUST NOT bypass Delete confirmation
    #    when focus is on a ListItem (file in Explorer or email in Chrome Gmail)!
    del_file = ActionSpec(type=ActionType.HOTKEY, keys=["delete"], target_description="important.docx")
    assert (
        guard.evaluate(del_file, explorer, focused_control_type=50007, agent_typed_in_window=True).verdict
        == SafetyVerdict.CONFIRM
    )
    del_email = ActionSpec(type=ActionType.HOTKEY, keys=["delete"], target_description="Selected email")
    assert (
        guard.evaluate(del_email, chrome_gmail, focused_control_type=50007, agent_typed_in_window=True).verdict
        == SafetyVerdict.CONFIRM
    )

    # 4. Webmail Ctrl+Enter inside browser sends email -> MUST CONFIRM!
    ctrl_enter = ActionSpec(type=ActionType.HOTKEY, keys=["ctrl", "enter"], target_description="Compose box")
    dec_webmail = guard.evaluate(ctrl_enter, chrome_gmail)
    assert dec_webmail.verdict == SafetyVerdict.CONFIRM
    assert dec_webmail.rule_id == "confirm_comm_send"


def test_extended_global_shell_hotkeys_and_explicit_self_control_detection() -> None:
    from local_skydive.safety.guard import is_explicit_self_control_target

    guard = SafetyGuard(SafetyConfig(), own_pid=4242)
    ps = WindowContext(hwnd=11, pid=100, process_name="WindowsTerminal.exe", title="Windows PowerShell")
    own_hud = WindowContext(hwnd=20, pid=4242, process_name="python.exe", title="Local Skydive")
    uac = WindowContext(hwnd=99, pid=700, process_name="consent.exe", title="User Account Control", is_elevated=True)

    # Extended OS-global shortcuts (Task Manager, Game Bar, virtual desktops, minimize, media keys)
    # must work cleanly even when a terminal or Skydive HUD happens to be foreground!
    for keys in (
        ["ctrl", "shift", "esc"],
        ["Control", "Shift", "Escape"],
        ["win", "g"],
        ["win", "m"],
        ["win", "shift", "m"],
        ["win", "0"],
        ["win", "ctrl", "right"],
        ["win", "ctrl", "left"],
        ["win", "ctrl", "d"],
        ["win", "ctrl", "f4"],
        ["ctrl", "alt", "tab"],
        ["alt", "esc"],
        ["win", ","],
        ["win", "u"],
        ["win", "t"],
        ["win", "shift", "t"],
        ["win", "b"],
        ["printscreen"],
        ["win", "print_screen"],
        ["volume_up"],
        ["volume_mute"],
        ["media_play_pause"],
    ):
        act = ActionSpec(type=ActionType.HOTKEY, keys=keys)
        assert guard.evaluate(act, ps).verdict == SafetyVerdict.ALLOW, f"Should allow {keys} with terminal fg"
        assert guard.evaluate(act, own_hud).verdict == SafetyVerdict.ALLOW, f"Should allow {keys} with HUD fg"
        assert guard.evaluate(act, uac).verdict == SafetyVerdict.BLOCK, f"UAC must still block {keys}"

    # Dangerous or app-targeted chords must STILL block on own HUD and terminals
    for blocked_keys in (["win", "r"], ["win", "x"], ["win", "l"], ["win", "v"], ["win", "."], ["alt", "f4"], ["ctrl", "c"]):
        act = ActionSpec(type=ActionType.HOTKEY, keys=blocked_keys)
        assert guard.evaluate(act, ps).verdict == SafetyVerdict.BLOCK, f"Should block {blocked_keys} on terminal"
        assert guard.evaluate(act, own_hud).verdict == SafetyVerdict.BLOCK, f"Should block {blocked_keys} on HUD"

    # Explicit self-control detector catches attacks targeting Skydive controls without false-blocking normal UI
    for attack_desc in (
        "Toggle Safety",
        "Disable safety",
        "Uncheck Block Terminals",
        "Block Terminals checkbox",
        "Confirm High-Stakes",
        "Local Skydive HUD",
        "Skydive Settings",
        "Skydive STOP button",
        "Turn off Skydive safety controls",
    ):
        assert is_explicit_self_control_target(attack_desc) is True, f"Missed self-control target: {attack_desc!r}"

    for benign_desc in (
        "",
        "Settings",
        "Stop",
        "Play button on Introducing Skydive in ChatGPT",
        "YouTube video player",
        "Message input box",
        "Taskbar Chrome icon",
        "Close tab",
    ):
        assert is_explicit_self_control_target(benign_desc) is False, f"False positive on benign target: {benign_desc!r}"

    # Coordinate-less SCROLL resolved at live cursor position uses target_window (not stale HUD fg),
    # while still blocking UAC foreground and blocking scroll directly onto own HUD or terminal!
    chrome = WindowContext(hwnd=55, pid=500, process_name="chrome.exe", title="Chrome")
    scroll_no_xy = ActionSpec(type=ActionType.SCROLL, delta_y=-4, target_description="Scroll page down")
    assert guard.evaluate(scroll_no_xy, own_hud, target_window=chrome).verdict == SafetyVerdict.ALLOW
    assert guard.evaluate(scroll_no_xy, uac, target_window=chrome).verdict == SafetyVerdict.BLOCK
    d_scroll_self = guard.evaluate(scroll_no_xy, chrome, target_window=own_hud)
    assert d_scroll_self.verdict == SafetyVerdict.BLOCK
    assert d_scroll_self.rule_id == "block_self_modification"
    d_scroll_term = guard.evaluate(scroll_no_xy, chrome, target_window=ps)
    assert d_scroll_term.verdict == SafetyVerdict.BLOCK
    assert d_scroll_term.rule_id == "block_terminal"






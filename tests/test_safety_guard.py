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

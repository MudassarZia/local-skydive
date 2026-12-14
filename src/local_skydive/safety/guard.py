"""Real-time action safety layer replicating OpenAI Skydive's guardrails and confirmation gates."""

from __future__ import annotations

import os
import re
from collections.abc import Sequence

from local_skydive.config import SafetyConfig
from local_skydive.control.app_launcher import (
    InstalledApp,
    has_unsafe_launch_syntax,
    is_blocked_security_app_reference,
    is_password_manager_reference,
    is_terminal_app_reference,
    sanitize_app_query,
)
from local_skydive.models import (
    ActionSpec,
    ActionType,
    SafetyDecision,
    SafetyVerdict,
    WindowContext,
)

# Processes that must NEVER be automated (UAC, Windows Security, Credential prompts, Password managers)
BLOCKED_SECURITY_PROCESSES: frozenset[str] = frozenset(
    {
        "consent.exe",
        "credentialuibroker.exe",
        "logonui.exe",
        "winlogon.exe",
        "secinit.exe",
        "smartscreen.exe",
    }
)

# Terminal / shell processes blocked when `block_terminals=True` (matches Skydive macOS guardrail)
TERMINAL_PROCESSES: frozenset[str] = frozenset(
    {
        "cmd.exe",
        "powershell.exe",
        "pwsh.exe",
        "windowsterminal.exe",
        "wt.exe",
        "conhost.exe",
        "mintty.exe",
        "wezterm-gui.exe",
        "alacritty.exe",
        "hyper.exe",
    }
)

# Processes where sending messages/emails/posts is common (used to heighten send/submit detection)
COMMUNICATION_PROCESSES: frozenset[str] = frozenset(
    {
        "discord.exe",
        "slack.exe",
        "teams.exe",
        "ms-teams.exe",
        "outlook.exe",
        "olk.exe",
        "thunderbird.exe",
        "telegram.exe",
        "whatsapp.exe",
        "signal.exe",
    }
)

DESTRUCTIVE_TEXT_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\brm\s+-[a-z]*r[a-z]*f\b", re.IGNORECASE),
    re.compile(r"\bremove-item\b.*(-recurse|-force)", re.IGNORECASE),
    re.compile(r"\bdel\s+/[sqf]", re.IGNORECASE),
    re.compile(r"\brd\s+/s\b", re.IGNORECASE),
    re.compile(r"\bformat\s+[a-z]:", re.IGNORECASE),
    re.compile(r"\breg\s+delete\b", re.IGNORECASE),
    re.compile(r"\bbcdedit\b", re.IGNORECASE),
    re.compile(r"\bdiskpart\b", re.IGNORECASE),
    re.compile(r"\bshutdown\s+/[sr]", re.IGNORECASE),
)

SEND_CONFIRM_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\b(send|publish|post|tweet|reply|submit|broadcast|dm|message)\b", re.IGNORECASE),
)

DELETE_CONFIRM_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"\b(delete|permanently\s+delete|remove|trash|empty\s+recycle|erase|purge|uninstall|wipe)\b",
        re.IGNORECASE,
    ),
)

FINANCIAL_CONFIRM_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"\b(buy|purchase|checkout|place\s+order|confirm\s+order|pay\s+now|transfer|wire|subscribe)\b",
        re.IGNORECASE,
    ),
)

SECURITY_CONFIRM_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"\b(password|passkey|2fa|two-factor|grant\s+permission|allow\s+access|authorize|sign\s+in|api\s*key)\b",
        re.IGNORECASE,
    ),
)

# Passive / read-only actions that never mutate external system state
PASSIVE_ACTION_TYPES: frozenset[ActionType] = frozenset(
    {
        ActionType.WAIT,
        ActionType.MOVE,
        ActionType.ZOOM_REGION,
        ActionType.RESET_ZOOM,
        ActionType.CLEAR_ANNOTATIONS,
        ActionType.DONE,
        ActionType.ASK_USER,
    }
)

# Coordinate-targeted pointer actions whose destination is the window beneath (x, y)
POINTER_ACTION_TYPES: frozenset[ActionType] = frozenset(
    {
        ActionType.CLICK,
        ActionType.DOUBLE_CLICK,
        ActionType.RIGHT_CLICK,
        ActionType.DRAG,
    }
)

# Canonical aliases for key chords used in global Windows OS shell shortcut detection
_KEY_CANONICAL_MAP: dict[str, str] = {
    "win": "win",
    "lwin": "win",
    "rwin": "win",
    "win_l": "win",
    "win_r": "win",
    "left_win": "win",
    "right_win": "win",
    "win_key": "win",
    "windows": "win",
    "windows_l": "win",
    "windows_r": "win",
    "left_windows": "win",
    "right_windows": "win",
    "windows_key": "win",
    "super": "win",
    "super_l": "win",
    "super_r": "win",
    "left_super": "win",
    "right_super": "win",
    "super_key": "win",
    "cmd": "win",
    "cmd_l": "win",
    "cmd_r": "win",
    "left_cmd": "win",
    "right_cmd": "win",
    "command": "win",
    "command_l": "win",
    "command_r": "win",
    "left_command": "win",
    "right_command": "win",
    "meta": "win",
    "meta_l": "win",
    "meta_r": "win",
    "left_meta": "win",
    "right_meta": "win",
    "alt": "alt",
    "lalt": "alt",
    "ralt": "alt",
    "alt_l": "alt",
    "alt_r": "alt",
    "left_alt": "alt",
    "right_alt": "alt",
    "menu": "alt",
    "option": "alt",
    "opt": "alt",
    "option_l": "alt",
    "option_r": "alt",
    "left_option": "alt",
    "right_option": "alt",
    "ctrl": "ctrl",
    "control": "ctrl",
    "lctrl": "ctrl",
    "rctrl": "ctrl",
    "ctrl_l": "ctrl",
    "ctrl_r": "ctrl",
    "control_l": "ctrl",
    "control_r": "ctrl",
    "left_ctrl": "ctrl",
    "right_ctrl": "ctrl",
    "left_control": "ctrl",
    "right_control": "ctrl",
    "shift": "shift",
    "lshift": "shift",
    "rshift": "shift",
    "shift_l": "shift",
    "shift_r": "shift",
    "left_shift": "shift",
    "right_shift": "shift",
}

# Pure OS-shell launcher/switcher hotkeys intercepted by Windows Shell / DWM rather than the foreground app.
# These never type into a focused terminal or modify Local Skydive's HUD, so having PowerShell or the HUD
# in the foreground must NOT block opening Start, Search, Settings, Explorer, or switching windows.
GLOBAL_SHELL_HOTKEYS: frozenset[frozenset[str]] = frozenset(
    {
        frozenset({"win"}),
        frozenset({"win", "s"}),
        frozenset({"win", "q"}),
        frozenset({"win", "e"}),
        frozenset({"win", "i"}),
        frozenset({"win", "d"}),
        frozenset({"win", "tab"}),
        frozenset({"alt", "tab"}),
        frozenset({"alt", "shift", "tab"}),
        frozenset({"win", "a"}),
        frozenset({"win", "n"}),
        frozenset({"win", "shift", "s"}),
        *(frozenset({"win", str(n)}) for n in range(1, 10)),
    }
)


def canonicalize_hotkey(keys: Sequence[str]) -> frozenset[str]:
    out: set[str] = set()
    for k in keys:
        norm = k.strip().lower().replace("-", "_").replace(" ", "_")
        if not norm:
            continue
        out.add(_KEY_CANONICAL_MAP.get(norm, norm))
    return frozenset(out)


def is_global_shell_hotkey(action: ActionSpec) -> bool:
    """Return True if `action` is a benign Windows OS-shell launcher/switcher chord."""
    if action.type != ActionType.HOTKEY or not action.keys:
        return False
    return canonicalize_hotkey(action.keys) in GLOBAL_SHELL_HOTKEYS


def _has_window_identity(win: WindowContext | None) -> bool:
    return win is not None and (win.hwnd > 0 or win.pid > 0 or bool(win.process_name.strip()))


class SafetyGuard:
    """Synchronous policy evaluator run before EVERY desktop action."""

    def __init__(self, config: SafetyConfig | None = None, own_pid: int | None = None) -> None:
        self.config = config or SafetyConfig()
        self.own_pid = os.getpid() if own_pid is None else own_pid

    def evaluate(
        self,
        action: ActionSpec,
        window: WindowContext,
        target_element_name: str = "",
        target_window: WindowContext | None = None,
        extra_windows: Sequence[WindowContext] | None = None,
        resolved_app: InstalledApp | None = None,
    ) -> SafetyDecision:
        """Inspect a planned action against hard blocks and confirmation triggers.

        When `target_window` (window under start coordinates) and/or `extra_windows`
        (e.g. drop destination window for DRAG) are provided, ALL affected windows are
        evaluated and the strictest verdict wins (BLOCK > CONFIRM > ALLOW).

        For coordinate-targeted pointer actions (click/drag/scroll-at-point) where
        `target_window` is resolved, foreground `window` is still checked for active
        elevated security/UAC dialogs, while having Local Skydive's own HUD or an
        unrelated window previously focused does NOT block clicking another benign app.
        """
        if not self.config.enabled:
            return SafetyDecision(verdict=SafetyVerdict.ALLOW, reason="Safety guard disabled")

        if action.type in PASSIVE_ACTION_TYPES:
            return SafetyDecision(verdict=SafetyVerdict.ALLOW, reason="Passive non-mutating action")

        # Always evaluate native app-launch requests against app-level policy (never falsely blocked
        # just because PowerShell or Local Skydive's HUD happens to be the current foreground window).
        if action.type == ActionType.OPEN_APP:
            fg_sec = self._check_elevated_security(window)
            if fg_sec is not None:
                return fg_sec
            return self._evaluate_open_app(action, resolved_app=resolved_app)

        # Pure OS-shell launcher/switcher shortcuts (Win, Win+S, Alt+Tab, Win+E, etc.) are handled by
        # Windows Shell rather than the foreground terminal or HUD, while UAC dialogs still hard-block.
        if is_global_shell_hotkey(action):
            fg_sec = self._check_elevated_security(window)
            if fg_sec is not None:
                return fg_sec
            if self.config.confirm_high_stakes and action.risk_hint == "high":
                return SafetyDecision(
                    verdict=SafetyVerdict.CONFIRM,
                    rule_id="confirm_model_high_risk",
                    reason="Action flagged as high-stakes by model.",
                    requires_summary=action.target_description or f"Execute {action.type.value}?",
                )
            return SafetyDecision(verdict=SafetyVerdict.ALLOW, reason="Windows OS shell shortcut")

        is_coord_pointer = (
            action.type in POINTER_ACTION_TYPES
            or (action.type == ActionType.SCROLL and action.x is not None and action.y is not None)
        )
        has_resolved_target = is_coord_pointer and _has_window_identity(target_window)

        if has_resolved_target:
            # Always block if a Windows security / UAC prompt currently holds foreground focus
            fg_sec = self._check_elevated_security(window)
            if fg_sec is not None:
                return fg_sec
            windows_to_check: list[WindowContext] = []
            seen_keys: set[tuple[int, int, str]] = set()
        else:
            windows_to_check = [window]
            seen_keys = {(window.hwnd, window.pid, window.process_name.lower())}

        candidates: list[WindowContext] = []
        if target_window is not None:
            candidates.append(target_window)
        if extra_windows:
            candidates.extend(extra_windows)
        for cand in candidates:
            key = (cand.hwnd, cand.pid, cand.process_name.lower())
            if key not in seen_keys:
                seen_keys.add(key)
                windows_to_check.append(cand)

        confirm_decision: SafetyDecision | None = None
        for win in windows_to_check:
            dec = self._evaluate_single_window(action, win, target_element_name)
            if dec.verdict == SafetyVerdict.BLOCK:
                return dec
            if dec.verdict == SafetyVerdict.CONFIRM and confirm_decision is None:
                confirm_decision = dec

        if confirm_decision is not None:
            return confirm_decision
        return SafetyDecision(verdict=SafetyVerdict.ALLOW, reason="Passed safety checks")

    def _evaluate_open_app(
        self, action: ActionSpec, *, resolved_app: InstalledApp | None = None
    ) -> SafetyDecision:
        raw_name = (action.text or "").strip()
        if not raw_name or has_unsafe_launch_syntax(raw_name):
            return SafetyDecision(
                verdict=SafetyVerdict.BLOCK,
                rule_id="block_unsafe_app_launch",
                reason=f"Blocked invalid or unsafe app launch target ({raw_name!r}).",
            )
        clean = sanitize_app_query(raw_name)
        if not clean:
            return SafetyDecision(
                verdict=SafetyVerdict.BLOCK,
                rule_id="block_unsafe_app_launch",
                reason=f"Blocked invalid or unsafe app launch target ({raw_name!r}).",
            )
        resolved_name = resolved_app.name if resolved_app is not None else ""
        resolved_id = resolved_app.app_id if resolved_app is not None else ""
        display_name = resolved_name or clean
        combined_low = f"{clean} {resolved_name} {resolved_id}".lower()

        if self.config.block_self_modification and (
            "skydive" in combined_low or "local-skydive" in combined_low
        ):
            return SafetyDecision(
                verdict=SafetyVerdict.BLOCK,
                rule_id="block_self_modification",
                reason="Blocked launching or modifying Local Skydive itself.",
            )

        if self.config.block_elevated_security_dialogs and (
            is_blocked_security_app_reference(clean)
            or (resolved_app is not None and is_blocked_security_app_reference(resolved_name, resolved_id))
        ):
            return SafetyDecision(
                verdict=SafetyVerdict.BLOCK,
                rule_id="block_security_process",
                reason=f"Blocked launching restricted Windows security/admin tool ({display_name}).",
            )

        if self.config.block_terminals and (
            is_terminal_app_reference(clean)
            or (resolved_app is not None and is_terminal_app_reference(resolved_name, resolved_id))
        ):
            return SafetyDecision(
                verdict=SafetyVerdict.BLOCK,
                rule_id="block_terminal",
                reason=(
                    f"Blocked launching terminal application ({display_name}). "
                    "Disable 'Block Terminals' in settings if you explicitly want CLI automation."
                ),
            )

        if self.config.confirm_high_stakes:
            if is_password_manager_reference(clean) or (
                resolved_app is not None and is_password_manager_reference(resolved_name, resolved_id)
            ):
                return SafetyDecision(
                    verdict=SafetyVerdict.CONFIRM,
                    rule_id="confirm_password_manager",
                    reason=f"Opening password manager ({display_name}).",
                    requires_summary=f"Open {display_name}?",
                )
            if action.risk_hint == "high":
                return SafetyDecision(
                    verdict=SafetyVerdict.CONFIRM,
                    rule_id="confirm_model_high_risk",
                    reason="Action flagged as high-stakes by model.",
                    requires_summary=action.target_description or f"Open {display_name}?",
                )

        return SafetyDecision(verdict=SafetyVerdict.ALLOW, reason="Passed app launch safety checks")

    def _check_elevated_security(self, window: WindowContext) -> SafetyDecision | None:
        if not self.config.block_elevated_security_dialogs:
            return None
        proc = window.process_name.strip().lower()
        title = window.title.strip()
        if proc in BLOCKED_SECURITY_PROCESSES:
            return SafetyDecision(
                verdict=SafetyVerdict.BLOCK,
                rule_id="block_security_process",
                reason=f"Blocked automating Windows security process ({window.process_name}).",
            )
        if window.is_elevated and (
            not proc or "user account control" in title.lower() or "windows security" in title.lower()
        ):
            return SafetyDecision(
                verdict=SafetyVerdict.BLOCK,
                rule_id="block_elevated_uac",
                reason="Blocked automating an elevated administrator or UAC prompt.",
            )
        return None

    def _evaluate_single_window(
        self,
        action: ActionSpec,
        window: WindowContext,
        target_element_name: str = "",
    ) -> SafetyDecision:
        proc = window.process_name.strip().lower()
        title = window.title.strip()

        # 1. Hard block: self-modification of Local Skydive process
        if self.config.block_self_modification and window.pid == self.own_pid and window.pid > 0:
            return SafetyDecision(
                verdict=SafetyVerdict.BLOCK,
                rule_id="block_self_modification",
                reason="Blocked automating Local Skydive's own UI or safety controls.",
            )

        # 2. Hard block: elevated Windows security/UAC/credential dialogs
        sec_dec = self._check_elevated_security(window)
        if sec_dec is not None:
            return sec_dec

        # 3. Hard block: terminal/shell automation when enabled (matches Skydive boundary)
        if self.config.block_terminals and proc in TERMINAL_PROCESSES:
            return SafetyDecision(
                verdict=SafetyVerdict.BLOCK,
                rule_id="block_terminal",
                reason=(
                    f"Blocked automating terminal window ({window.process_name}). "
                    "Disable 'Block Terminals' in settings if you explicitly want CLI automation."
                ),
            )

        # 4. Hard block: destructive shell commands typed anywhere
        if action.type == ActionType.TYPE_TEXT and action.text:
            for pat in DESTRUCTIVE_TEXT_PATTERNS:
                if pat.search(action.text):
                    return SafetyDecision(
                        verdict=SafetyVerdict.BLOCK,
                        rule_id="block_destructive_command",
                        reason=f"Blocked destructive command text matching {pat.pattern!r}.",
                    )

        # 5. Interactive confirmation gates for high-stakes operations
        if self.config.confirm_high_stakes:
            # Explicit Shift+Delete or Delete hotkey
            keys_lower = {k.strip().lower().replace("-", "_").replace(" ", "_") for k in action.keys}
            if action.type == ActionType.HOTKEY and bool(
                keys_lower & {"delete", "del", "forward_delete"}
            ):
                return SafetyDecision(
                    verdict=SafetyVerdict.CONFIRM,
                    rule_id="confirm_delete_hotkey",
                    reason="Deleting selected item(s) via keyboard shortcut.",
                    requires_summary=f"Press {'+'.join(action.keys)} in {title or proc or 'active app'}?",
                )

            # Pressing Enter (or typing an embedded newline) to send inside a chat/messaging/email app
            if (
                proc in COMMUNICATION_PROCESSES
                and (
                    (action.type == ActionType.TYPE_TEXT and (action.press_enter or "\n" in action.text))
                    or (
                        action.type == ActionType.HOTKEY
                        and bool(keys_lower & {"enter", "return", "ret", "cr"})
                    )
                )
            ):
                return SafetyDecision(
                    verdict=SafetyVerdict.CONFIRM,
                    rule_id="confirm_comm_send",
                    reason=f"Sending a message in {window.process_name}.",
                    requires_summary=f"Send message in {title or window.process_name}?",
                )

            # High risk hint from model itself
            if action.risk_hint == "high":
                return SafetyDecision(
                    verdict=SafetyVerdict.CONFIRM,
                    rule_id="confirm_model_high_risk",
                    reason="Action flagged as high-stakes by model.",
                    requires_summary=action.target_description or f"Execute {action.type.value}?",
                )

            # Pattern checks on target description / UIA element / text
            desc_only = " ".join(p for p in (action.target_description, target_element_name) if p)
            if action.type in {
                ActionType.CLICK,
                ActionType.DOUBLE_CLICK,
                ActionType.HOTKEY,
                ActionType.DRAG,
            }:
                for rule_id, label, patterns in (
                    ("confirm_delete_target", "Delete / remove item", DELETE_CONFIRM_PATTERNS),
                    ("confirm_financial_target", "Financial / checkout action", FINANCIAL_CONFIRM_PATTERNS),
                    ("confirm_send_target", "Send / publish message or form", SEND_CONFIRM_PATTERNS),
                    ("confirm_security_target", "Security / account permission action", SECURITY_CONFIRM_PATTERNS),
                ):
                    for pat in patterns:
                        if pat.search(desc_only):
                            return SafetyDecision(
                                verdict=SafetyVerdict.CONFIRM,
                                rule_id=rule_id,
                                reason=f"{label} detected ({desc_only[:80]}).",
                                requires_summary=f"{label}: {desc_only[:100]}?",
                            )

            # Password manager window confirmation
            if is_password_manager_reference(proc):
                return SafetyDecision(
                    verdict=SafetyVerdict.CONFIRM,
                    rule_id="confirm_password_manager",
                    reason=f"Interacting with password manager ({window.process_name}).",
                    requires_summary=f"Allow {action.type.value} inside {window.process_name}?",
                )

        return SafetyDecision(verdict=SafetyVerdict.ALLOW, reason="Passed safety checks")

"""Real-time action safety layer replicating OpenAI Skydive's guardrails and confirmation gates."""

from __future__ import annotations

import os
import re
from collections.abc import Sequence

from local_skydive.config import SafetyConfig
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
    ) -> SafetyDecision:
        """Inspect a planned action against hard blocks and confirmation triggers.

        When `target_window` (window under start coordinates) and/or `extra_windows`
        (e.g. drop destination window for DRAG) are provided, ALL windows are evaluated
        and the strictest verdict wins (BLOCK > CONFIRM > ALLOW).
        """
        if not self.config.enabled:
            return SafetyDecision(verdict=SafetyVerdict.ALLOW, reason="Safety guard disabled")

        if action.type in PASSIVE_ACTION_TYPES:
            return SafetyDecision(verdict=SafetyVerdict.ALLOW, reason="Passive non-mutating action")

        windows_to_check: list[WindowContext] = [window]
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
        if self.config.block_elevated_security_dialogs:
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
            keys_lower = {k.strip().lower().replace("-", "_") for k in action.keys}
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
            if "bitwarden" in proc or "1password" in proc or "keepass" in proc:
                return SafetyDecision(
                    verdict=SafetyVerdict.CONFIRM,
                    rule_id="confirm_password_manager",
                    reason=f"Interacting with password manager ({window.process_name}).",
                    requires_summary=f"Allow {action.type.value} inside {window.process_name}?",
                )

        return SafetyDecision(verdict=SafetyVerdict.ALLOW, reason="Passed safety checks")

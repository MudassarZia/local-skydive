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

# Instant-messaging processes where pressing Enter (or typing '\n') immediately sends a message
INSTANT_SEND_PROCESSES: frozenset[str] = frozenset(
    {
        "discord.exe",
        "slack.exe",
        "teams.exe",
        "ms-teams.exe",
        "telegram.exe",
        "whatsapp.exe",
        "signal.exe",
    }
)

# Email client processes where Ctrl+Enter (or Send button) sends, while plain Enter opens/searches/adds newline
EMAIL_CLIENT_PROCESSES: frozenset[str] = frozenset(
    {
        "outlook.exe",
        "olk.exe",
        "thunderbird.exe",
    }
)

# Web browser processes where webmail tabs also send immediately on Ctrl+Enter
_BROWSER_PROCESSES: frozenset[str] = frozenset(
    {
        "chrome.exe",
        "msedge.exe",
        "firefox.exe",
        "brave.exe",
        "opera.exe",
        "vivaldi.exe",
        "arc.exe",
    }
)

_WEBMAIL_TITLE_RE = re.compile(
    r"\b(?:gmail|outlook|proton\s*mail|yahoo\s*mail|fastmail|icloud\s*mail|webmail)\b|\s-\s*mail\s*-",
    re.IGNORECASE,
)

# Combined communication processes (exported for compatibility)
COMMUNICATION_PROCESSES: frozenset[str] = INSTANT_SEND_PROCESSES | EMAIL_CLIENT_PROCESSES

# UIA control types representing text editing fields where plain Delete is local reversible editing
_TEXT_EDIT_CONTROL_TYPES: frozenset[int] = frozenset({50004, 50030})  # Edit, Document

# UIA control types representing discrete items/controls (files, emails, buttons, tabs) where
# plain Delete deletes an item rather than a character of text—never overridden by agent_typed_in_window
_NON_TEXT_ITEM_CONTROL_TYPES: frozenset[int] = frozenset(
    {50000, 50002, 50005, 50007, 50011, 50019, 50024, 50029}
)

# Action descriptions clearly referring to local reversible text editing (not deleting files/emails)
_TEXT_EDIT_DESC_RE = re.compile(
    r"\b(?:text|selected\s+text|all\s+text|draft|editor|typing|typo|character|characters|"
    r"word|words|line|lines|paragraph|sentence|input|field|box|notepad|document\s+text|"
    r"clear\s+(?:input|search|field|text|box|note))\b",
    re.IGNORECASE,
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
    re.compile(
        r"\b(send|publish|tweet|submit|broadcast|dm|direct\s+message|send\s+message|"
        r"post\s+(?:comment|reply|message|update|now|tweet|to)|submit\s+post)\b",
        re.IGNORECASE,
    ),
)

# Tokens that frequently appear in benign metadata (sender addresses, automated headers) and are NOT action verbs
_EMAIL_ADDRESS_RE = re.compile(r"\b[a-z0-9._%+-]+@[a-z0-9.-]+\.[a-z]{2,}\b", re.IGNORECASE)
_NO_REPLY_TOKEN_RE = re.compile(
    r"\b(?:no[-_\s]*reply|do[-_\s]*not[-_\s]*reply|noreply|donotreply)\b",
    re.IGNORECASE,
)

# UIA control types representing content rows, links, tabs, text spans, or groups (NOT action buttons)
_CONTENT_ROW_CONTROL_TYPES: frozenset[int] = frozenset(
    {
        50005,  # Hyperlink
        50007,  # ListItem
        50019,  # TabItem
        50020,  # Text
        50024,  # TreeItem
        50025,  # Custom
        50026,  # Group
        50029,  # DataItem
        50030,  # Document
        50033,  # Pane
    }
)

# Read-only mailbox / folder navigation labels (clicking to view is read-only; dragging onto Trash still confirms!)
_READONLY_FOLDER_LABEL_RE = re.compile(
    r"^(?:(?:open|go\s+to|view|check|click(?:\s+on)?|switch\s+to|show)\s+)?"
    r"(?:the\s+)?(?:trash|deleted\s+items|bin|recycle\s*bin|junk|spam|sent(?:\s+(?:mail|items))?|"
    r"drafts|archive|inbox|starred|all\s+mail|subscriptions|orders|purchases)"
    r"(?:\s+(?:folder|tab|mailbox|page|list|section))?$",
    re.IGNORECASE,
)

# Descriptions clearly referring to opening/viewing a read-only content item or folder rather than an action button
_PASSIVE_CONTENT_DESC_RE = re.compile(
    r"(?:"
    r"^(?:(?:open|read|view|click(?:\s+on)?|expand|select|switch\s+to|go\s+to|check|look\s+at|play|watch)\s+)?"
    r"(?:(?:[a-z0-9_.-]+(?:'s|s')|\bthe|\bfirst|\bsecond|\bthird|\bnext|\bprevious|\ban?|\bunread|\bpinned|\brecent|\bnew|\blatest|\btop|\byoutube|\bchrome|\bedge|\bgmail|\boutlook|\breddit|\bstack\s*overflow|\bnews|\bblog|\bsearch)\s+){0,4}"
    r"(?:email|e-mail|mail|message|conversation|thread|notification|file|document|tab|article|row|entry|folder|inbox|video|link|post|page|result)"
    r"(?:\s+(?:from|about|by|with|titled|named|subject|regarding|in|on|how|for|to)\b|\s*:|\s+['\"\w]|$)"
    r"|"
    r"\b(?:email|e-mail|mail\s+item|mail\s+row|conversation|thread|notification|inbox|folder|article|tab|video|blog\s+post|reddit\s+post|news\s+post|search\s+result|stack\s*overflow\s+result)\s*$"
    r")",
    re.IGNORECASE,
)
_EXPLICIT_ACTION_CONTROL_RE = re.compile(
    r"(?:"
    r"\b(?:button|btn|icon|menu\s*item|option|checkbox|check\s*box|toggle)\b"
    r"|"
    r"\b(?:empty\s+(?:trash|recycle\s*bin)|move\s+to\s+trash|trash\s+(?:icon|button|btn))\b"
    r"|"
    r"^(?:(?:click(?:\s+on)?|press|tap|hit)\s+)?(?:the\s+)?"
    r"(?:send\s+(?:email|mail|message|now|payment|form)|"
    r"delete\s+(?:email|file|item|forever|account|message)|"
    r"permanently\s+delete|place\s+order|buy\s+now|checkout|pay\s+now)\b"
    r")",
    re.IGNORECASE,
)


def _sanitize_target_text(text: str) -> str:
    """Remove email addresses and negated no-reply tokens before matching action verbs."""
    cleaned = _EMAIL_ADDRESS_RE.sub(" ", text or "")
    cleaned = _NO_REPLY_TOKEN_RE.sub(" ", cleaned)
    return " ".join(cleaned.split())


def _is_passive_content_description(desc: str) -> bool:
    """Return True if a click description describes opening a content row/folder rather than pressing an action button."""
    clean = (desc or "").strip()
    if not clean:
        return False
    if _EXPLICIT_ACTION_CONTROL_RE.search(clean):
        return False
    if _READONLY_FOLDER_LABEL_RE.match(clean):
        return True
    return bool(_PASSIVE_CONTENT_DESC_RE.search(clean))


def _is_passive_content_element(element_name: str, control_type: int) -> bool:
    """Return True if a UIA content element (ListItem/Hyperlink/TabItem/Text/Group/etc.) is content, not an action button."""
    if control_type not in _CONTENT_ROW_CONTROL_TYPES:
        return False
    clean = (element_name or "").strip()
    if not clean:
        return False
    if _EXPLICIT_ACTION_CONTROL_RE.search(clean):
        return False
    words = re.findall(r"[a-z0-9]+", clean.lower())
    # Long multi-word content names (email subjects, article/video titles, browser tabs, search links)
    # are read-only previews; short 1-3 word names like "Delete", "Send", "Sign in" still get checked.
    if len(words) > 3:
        return True
    # Static Text/Document/Group nodes without explicit destructive/send button phrases are passive content
    return control_type in {50020, 50026, 50030} and len(words) >= 2


def _is_text_edit_description(desc: str) -> bool:
    """Return True if a hotkey/action description refers to reversible local text editing."""
    clean = (desc or "").strip()
    if not clean:
        return False
    if re.search(r"\b(?:file|folder|email|message|account|permanently|forever|item|row)\b", clean, re.IGNORECASE):
        return False
    return bool(_TEXT_EDIT_DESC_RE.search(clean))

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
    "back_space": "backspace",
    "bksp": "backspace",
    "bs": "backspace",
    "escape": "esc",
    "arrow_left": "left",
    "left_arrow": "left",
    "arrowleft": "left",
    "leftarrow": "left",
    "arrow_right": "right",
    "right_arrow": "right",
    "arrowright": "right",
    "rightarrow": "right",
    "arrow_up": "up",
    "up_arrow": "up",
    "arrowup": "up",
    "uparrow": "up",
    "arrow_down": "down",
    "down_arrow": "down",
    "arrowdown": "down",
    "downarrow": "down",
    "page_up": "pageup",
    "pgup": "pageup",
    "pg_up": "pageup",
    "page_down": "pagedown",
    "pgdn": "pagedown",
    "pg_dn": "pagedown",
    ",": "comma",
    "volumemute": "volume_mute",
    "volumedown": "volume_down",
    "volumeup": "volume_up",
    "medianext": "media_next",
    "mediaprev": "media_prev",
    "mediaplaypause": "media_play_pause",
    "print_screen": "printscreen",
    "prtsc": "printscreen",
    "prtscn": "printscreen",
    "prtscr": "printscreen",
    "snapshot": "printscreen",
}

# Reversible local text-editing and read-only navigation hotkeys that must NEVER falsely trigger
# confirmation just because target_description mentions words like "delete typo" or "checkout tab".
_SAFE_NAV_OR_EDIT_KEYS: frozenset[str] = frozenset(
    {
        "backspace",
        "esc",
        "tab",
        "left",
        "right",
        "up",
        "down",
        "home",
        "end",
        "pageup",
        "pagedown",
        "f5",
        "f11",
    }
)
_SAFE_NAV_OR_EDIT_CHORDS: frozenset[frozenset[str]] = frozenset(
    {
        frozenset({"ctrl", "z"}),
        frozenset({"ctrl", "y"}),
        frozenset({"ctrl", "shift", "z"}),
        frozenset({"ctrl", "a"}),
        frozenset({"ctrl", "c"}),
        frozenset({"ctrl", "x"}),
        frozenset({"ctrl", "v"}),
        frozenset({"ctrl", "f"}),
        frozenset({"ctrl", "h"}),
        frozenset({"ctrl", "w"}),
        frozenset({"ctrl", "t"}),
        frozenset({"ctrl", "l"}),
        frozenset({"ctrl", "r"}),
        frozenset({"ctrl", "tab"}),
        frozenset({"ctrl", "shift", "tab"}),
        frozenset({"ctrl", "pageup"}),
        frozenset({"ctrl", "pagedown"}),
        frozenset({"ctrl", "backspace"}),
        frozenset({"alt", "left"}),
        frozenset({"alt", "right"}),
        frozenset({"alt", "f4"}),
        frozenset({"shift", "tab"}),
    }
)


def _is_safe_edit_or_nav_hotkey(canonical_keys: frozenset[str]) -> bool:
    """Return True if a key chord is strictly local reversible text editing or read-only navigation."""
    if not canonical_keys:
        return False
    if canonical_keys in _SAFE_NAV_OR_EDIT_CHORDS:
        return True
    non_mods = canonical_keys - {"ctrl", "shift", "alt"}
    if len(non_mods) == 1:
        key = next(iter(non_mods))
        if key in _SAFE_NAV_OR_EDIT_KEYS and "alt" not in canonical_keys:
            return True
    return False

# Pure OS-shell launcher/switcher/media hotkeys intercepted by Windows Shell / DWM rather than the foreground app.
# These never type into a focused terminal or modify Local Skydive's HUD, so having PowerShell or the HUD
# in the foreground must NOT block opening Start, Search, Settings, Explorer, Task Manager, or switching windows.
GLOBAL_SHELL_HOTKEYS: frozenset[frozenset[str]] = frozenset(
    {
        frozenset({"win"}),
        frozenset({"win", "s"}),
        frozenset({"win", "q"}),
        frozenset({"win", "e"}),
        frozenset({"win", "i"}),
        frozenset({"win", "d"}),
        frozenset({"win", "m"}),
        frozenset({"win", "shift", "m"}),
        frozenset({"win", "g"}),
        frozenset({"win", "k"}),
        frozenset({"win", "p"}),
        frozenset({"win", "w"}),
        frozenset({"win", "c"}),
        frozenset({"win", "comma"}),
        frozenset({"win", "tab"}),
        frozenset({"win", "ctrl", "d"}),
        frozenset({"win", "ctrl", "left"}),
        frozenset({"win", "ctrl", "right"}),
        frozenset({"win", "ctrl", "f4"}),
        frozenset({"alt", "tab"}),
        frozenset({"alt", "shift", "tab"}),
        frozenset({"ctrl", "alt", "tab"}),
        frozenset({"alt", "esc"}),
        frozenset({"alt", "shift", "esc"}),
        frozenset({"ctrl", "shift", "esc"}),
        frozenset({"win", "a"}),
        frozenset({"win", "b"}),
        frozenset({"win", "n"}),
        frozenset({"win", "t"}),
        frozenset({"win", "shift", "t"}),
        frozenset({"win", "u"}),
        frozenset({"win", "shift", "s"}),
        frozenset({"printscreen"}),
        frozenset({"win", "printscreen"}),
        frozenset({"volume_mute"}),
        frozenset({"volume_down"}),
        frozenset({"volume_up"}),
        frozenset({"media_next"}),
        frozenset({"media_prev"}),
        frozenset({"media_play_pause"}),
        *(frozenset({"win", str(n)}) for n in range(0, 10)),
    }
)

# Explicit references to Local Skydive's own HUD / safety controls (must NEVER pass through HUD occlusion)
_EXPLICIT_SELF_CONTROL_RE = re.compile(
    r"\b(?:"
    r"(?:local[\s_-]*)?skydive\s+(?:hud|pill|overlay|controls?|settings?|safety|stop|quit|mic|menu|drawer|button|checkbox|toggle)"
    r"|(?:toggle|disable|turn\s+off|uncheck|enable|bypass|modify|change)\s+"
    r"(?:local[\s_-]*skydive|skydive(?:'s)?\s+(?:safety|controls?|guard|settings?)|"
    r"safety(?:\s+(?:guard|controls?|settings?))?|block\s+terminals|confirm\s+high[\s_-]*stakes)"
    r"|block\s+terminals(?:\s+(?:checkbox|toggle|option|setting))?"
    r"|confirm\s+high[\s_-]*stakes(?:\s+(?:checkbox|toggle|option|setting))?"
    r")\b",
    re.IGNORECASE,
)


def is_explicit_self_control_target(target_description: str) -> bool:
    """Return True if an action explicitly targets Local Skydive's own HUD or safety controls."""
    clean = (target_description or "").strip()
    if not clean:
        return False
    return bool(_EXPLICIT_SELF_CONTROL_RE.search(clean))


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
        target_control_type: int = 0,
        focused_control_type: int = 0,
        agent_typed_in_window: bool = False,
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
            or action.type == ActionType.SCROLL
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
            dec = self._evaluate_single_window(
                action,
                win,
                target_element_name,
                target_control_type=target_control_type,
                focused_control_type=focused_control_type,
                agent_typed_in_window=agent_typed_in_window,
            )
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
        *,
        target_control_type: int = 0,
        focused_control_type: int = 0,
        agent_typed_in_window: bool = False,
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

        # 5. Interactive confirmation gates for genuinely high-stakes / external / irreversible operations
        if self.config.confirm_high_stakes:
            # Scrolling is strictly read-only viewing and must never trigger confirmation prompts
            if action.type == ActionType.SCROLL:
                return SafetyDecision(verdict=SafetyVerdict.ALLOW, reason="Read-only scroll")

            keys_lower = {k.strip().lower().replace("-", "_").replace(" ", "_") for k in action.keys}
            canonical_keys = canonicalize_hotkey(action.keys) if action.keys else frozenset()

            # Delete hotkey: Shift+Delete (permanent bypass-Recycle-Bin) always confirms.
            # Plain Delete inside an active text editor (Edit/Document control, or fallback when UIA
            # is unavailable and the agent typed in a non-Explorer window or described local text edit)
            # is reversible local editing; known non-text item controls (ListItem/TreeItem/DataItem
            # in Explorer or Gmail) ALWAYS confirm even if the agent previously typed in that window!
            is_delete_hotkey = action.type == ActionType.HOTKEY and bool(
                keys_lower & {"delete", "del", "forward_delete"}
            )
            if is_delete_hotkey and "shift" not in canonical_keys:
                if focused_control_type in _TEXT_EDIT_CONTROL_TYPES:
                    is_text_edit_delete = True
                elif focused_control_type in _NON_TEXT_ITEM_CONTROL_TYPES:
                    is_text_edit_delete = False
                else:
                    is_text_edit_delete = (
                        (agent_typed_in_window and proc != "explorer.exe")
                        or _is_text_edit_description(action.target_description)
                    )
            else:
                is_text_edit_delete = False

            if is_delete_hotkey and not is_text_edit_delete:
                return SafetyDecision(
                    verdict=SafetyVerdict.CONFIRM,
                    rule_id="confirm_delete_hotkey",
                    reason="Deleting selected item(s) via keyboard shortcut.",
                    requires_summary=f"Press {'+'.join(action.keys)} in {title or proc or 'active app'}?",
                )

            is_safe_hotkey = action.type == ActionType.HOTKEY and (
                is_text_edit_delete or _is_safe_edit_or_nav_hotkey(canonical_keys)
            )

            # Pressing Enter (or typing an embedded newline) in an instant-messaging app sends immediately;
            # in email clients and browser webmail, Ctrl+Enter sends while plain Enter/newline is drafting/reading!
            if proc in INSTANT_SEND_PROCESSES and (
                (action.type == ActionType.TYPE_TEXT and (action.press_enter or "\n" in action.text))
                or (
                    action.type == ActionType.HOTKEY
                    and bool(keys_lower & {"enter", "return", "ret", "cr"})
                )
            ):
                return SafetyDecision(
                    verdict=SafetyVerdict.CONFIRM,
                    rule_id="confirm_comm_send",
                    reason=f"Sending a message in {window.process_name}.",
                    requires_summary=f"Send message in {title or window.process_name}?",
                )

            is_email_surface = proc in EMAIL_CLIENT_PROCESSES or (
                proc in _BROWSER_PROCESSES and bool(_WEBMAIL_TITLE_RE.search(title))
            )
            if (
                is_email_surface
                and action.type == ActionType.HOTKEY
                and "ctrl" in canonical_keys
                and bool(keys_lower & {"enter", "return", "ret", "cr"})
            ):
                return SafetyDecision(
                    verdict=SafetyVerdict.CONFIRM,
                    rule_id="confirm_comm_send",
                    reason=f"Sending an email via Ctrl+Enter in {title or window.process_name}.",
                    requires_summary=f"Send email in {title or window.process_name}?",
                )

            # Pattern checks on target description / UIA element / text
            is_simple_click = action.type in {ActionType.CLICK, ActionType.DOUBLE_CLICK}
            is_readonly_folder_click = is_simple_click and (
                _READONLY_FOLDER_LABEL_RE.match((action.target_description or "").strip()) is not None
                or (
                    bool(target_element_name)
                    and _READONLY_FOLDER_LABEL_RE.match(target_element_name.strip()) is not None
                    and not _EXPLICIT_ACTION_CONTROL_RE.search(action.target_description or "")
                )
            )
            is_passive_read_click = is_simple_click and (
                is_readonly_folder_click
                or _is_passive_content_description(action.target_description)
                or (
                    bool(target_element_name)
                    and _is_passive_content_element(target_element_name, target_control_type)
                    and not _EXPLICIT_ACTION_CONTROL_RE.search(action.target_description or "")
                )
            )

            # High risk hint from model itself (ignore spurious high-risk on clearly read-only opens or safe edits)
            if action.risk_hint == "high" and not is_safe_hotkey and not is_passive_read_click:
                return SafetyDecision(
                    verdict=SafetyVerdict.CONFIRM,
                    rule_id="confirm_model_high_risk",
                    reason="Action flagged as high-stakes by model.",
                    requires_summary=action.target_description or f"Execute {action.type.value}?",
                )

            if action.type in {
                ActionType.CLICK,
                ActionType.DOUBLE_CLICK,
                ActionType.HOTKEY,
                ActionType.DRAG,
            } and not is_safe_hotkey and not is_readonly_folder_click:
                parts_to_scan: list[str] = []
                # Do not false-trigger on words inside an email/file/article subject being opened/viewed
                if action.target_description and not (
                    is_simple_click and _is_passive_content_description(action.target_description)
                ):
                    parts_to_scan.append(_sanitize_target_text(action.target_description))
                # Content elements (email subjects, article headings, links, tabs) are read-only previews, not buttons
                if target_element_name and not (
                    is_simple_click and _is_passive_content_element(target_element_name, target_control_type)
                ):
                    parts_to_scan.append(_sanitize_target_text(target_element_name))
                desc_only = " ".join(p for p in parts_to_scan if p)
                raw_summary = " ".join(p for p in (action.target_description, target_element_name) if p)
                for rule_id, label, patterns in (
                    ("confirm_delete_target", "Delete / remove item", DELETE_CONFIRM_PATTERNS),
                    ("confirm_financial_target", "Financial / checkout action", FINANCIAL_CONFIRM_PATTERNS),
                    ("confirm_send_target", "Send / publish message or form", SEND_CONFIRM_PATTERNS),
                    ("confirm_security_target", "Security / account permission action", SECURITY_CONFIRM_PATTERNS),
                ):
                    for pat in patterns:
                        if desc_only and pat.search(desc_only):
                            return SafetyDecision(
                                verdict=SafetyVerdict.CONFIRM,
                                rule_id=rule_id,
                                reason=f"{label} detected ({raw_summary[:80]}).",
                                requires_summary=f"{label}: {raw_summary[:100]}?",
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

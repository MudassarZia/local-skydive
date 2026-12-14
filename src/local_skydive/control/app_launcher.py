"""Safe native Windows application launcher via shell:AppsFolder (zero shell execution)."""

from __future__ import annotations

import ctypes
import re
import shutil
import threading
import time
import unicodedata
from collections.abc import Callable, Sequence
from ctypes import wintypes
from dataclasses import dataclass

SW_SHOWNORMAL = 1
_CATALOG_TTL_S = 60.0

# Semantic app aliases so natural phrases like "open my mail" resolve to Outlook/Mail/Thunderbird
APP_ALIASES: dict[str, tuple[str, ...]] = {
    "mail": (
        "mail",
        "outlook",
        "outlook (new)",
        "outlook (classic)",
        "thunderbird",
        "proton mail",
        "spark",
        "em client",
        "mailspring",
    ),
    "email": (
        "mail",
        "outlook",
        "outlook (new)",
        "outlook (classic)",
        "thunderbird",
        "proton mail",
    ),
    "e-mail": ("mail", "outlook", "thunderbird"),
    "inbox": ("mail", "outlook", "thunderbird"),
    "notepad": ("notepad",),
    "notes": ("notepad", "sticky notes", "onenote"),
    "text editor": ("notepad",),
    "calc": ("calculator",),
    "calculator": ("calculator",),
    "files": ("file explorer",),
    "explorer": ("file explorer",),
    "file explorer": ("file explorer",),
    "settings": ("settings",),
    "windows settings": ("settings",),
    "system settings": ("settings",),
    "chrome": ("google chrome", "chrome"),
    "edge": ("microsoft edge", "edge"),
    "firefox": ("firefox", "mozilla firefox"),
    "brave": ("brave",),
    "browser": ("google chrome", "microsoft edge", "firefox", "brave"),
    "web browser": ("google chrome", "microsoft edge", "firefox", "brave"),
    "paint": ("paint",),
    "calendar": ("calendar", "outlook"),
    "vscode": ("visual studio code",),
    "vs code": ("visual studio code",),
    "code": ("visual studio code",),
    "word": ("word", "microsoft word"),
    "excel": ("excel", "microsoft excel"),
    "powerpoint": ("powerpoint", "microsoft powerpoint"),
    "onenote": ("onenote",),
    "teams": ("microsoft teams", "teams"),
    "discord": ("discord",),
    "slack": ("slack",),
    "spotify": ("spotify",),
    "snipping tool": ("snipping tool",),
    "photos": ("photos",),
    "clock": ("clock",),
    "weather": ("weather",),
    "store": ("microsoft store",),
}

# Safe direct executable fallbacks if shell:AppsFolder COM enumeration is unavailable
SAFE_FALLBACK_EXES: dict[str, str] = {
    "notepad": "notepad.exe",
    "calculator": "calc.exe",
    "calc": "calc.exe",
    "paint": "mspaint.exe",
    "file explorer": "explorer.exe",
    "explorer": "explorer.exe",
}

# Defense-in-depth patterns for terminal/shell and privileged admin apps
TERMINAL_APP_KEYWORDS: tuple[str, ...] = (
    "powershell",
    "pwsh",
    "command prompt",
    "anaconda prompt",
    "developer prompt",
    "cmd.exe",
    "windowsterminal",
    "windows terminal",
    "conhost",
    "git bash",
    "git cmd",
    "mintty",
    "alacritty",
    "wezterm",
    "hyper",
    "cygwin",
    "msys2",
    "cmder",
    "conemu",
    "tabby",
)

TERMINAL_NAME_WORD_RE = re.compile(
    r"\b(?:cmd|wt|terminal|bash|sh|zsh|wsl|powershell|pwsh|conhost|mintty|alacritty|wezterm|hyper|cygwin|msys2|cmder|conemu|kitty|tabby)\b",
    re.IGNORECASE,
)

TERMINAL_APPID_KEYWORDS: tuple[str, ...] = (
    "cmd.exe",
    "powershell.exe",
    "powershell_ise.exe",
    "pwsh.exe",
    "windowsterminal",
    "wt.exe",
    "conhost.exe",
    "bash.exe",
    "wsl.exe",
    "mintty",
    "alacritty",
    "wezterm",
)

BLOCKED_SECURITY_APP_KEYWORDS: tuple[str, ...] = (
    "consent.exe",
    "credentialuibroker",
    "regedit",
    "registry editor",
    "diskpart",
    "bcdedit",
    "smartscreen",
    "winlogon",
    "logonui",
    "secpol",
    "gpedit",
    "windows security",
    "sechealthui",
    "windows defender",
    "wf.msc",
    "microsoft.windows.shell.rundialog",
    "msconfig",
    "system configuration",
    "services.msc",
    "task scheduler",
    "computer management",
    "recoverydrive",
    "recovery drive",
)

BLOCKED_SECURITY_EXACT_NAMES: frozenset[str] = frozenset({"run", "services", "run dialog"})

PASSWORD_MANAGER_KEYWORDS: tuple[str, ...] = (
    "bitwarden",
    "1password",
    "keepass",
    "dashlane",
    "lastpass",
    "proton pass",
    "nordpass",
    "enpass",
    "roboform",
)

NON_APP_DOC_SUFFIXES: tuple[str, ...] = (".url", ".html", ".htm", ".pdf", ".txt", ".chm")

UNSAFE_LAUNCH_CHARS_RE = re.compile(r"[&|;<>`$\r\n%]")
UNSAFE_CLI_FLAG_RE = re.compile(r"(?:^|\s)(?:/[ck]|-enc(?:odedcommand)?|-command|-exec)\b", re.IGNORECASE)


@dataclass(frozen=True)
class InstalledApp:
    name: str
    app_id: str


@dataclass(frozen=True)
class LaunchResult:
    launched: bool
    app_name: str = ""
    app_id: str = ""
    reason: str = ""


_catalog_lock = threading.Lock()
_catalog_cache: list[InstalledApp] = []
_catalog_loaded_at: float = -1e9


def _normalize_unicode_text(raw: str) -> str:
    """Apply NFKC compatibility folding and strip invisible control/format chars (e.g. ZWSP)."""
    nfkc = unicodedata.normalize("NFKC", raw or "")
    return "".join(
        ch for ch in nfkc if ch in ("\r", "\n", "\t") or unicodedata.category(ch) not in {"Cc", "Cf"}
    )


def sanitize_app_query(raw: str) -> str:
    """Normalize natural language app names (e.g. 'open my mail app!' -> 'mail')."""
    text = " ".join(_normalize_unicode_text(raw).strip().split()).strip(" .!?'\"")
    changed = True
    while changed and text:
        changed = False
        low = text.lower()
        for prefix in ("open ", "launch ", "start ", "the ", "my "):
            if low.startswith(prefix) and len(text) > len(prefix):
                text = text[len(prefix) :].strip(" .!?'\"")
                changed = True
                break
        if changed:
            continue
        for suffix in (" application", " app"):
            if low.endswith(suffix) and len(text) > len(suffix):
                text = text[: -len(suffix)].strip(" .!?'\"")
                changed = True
                break
    return text


def is_terminal_app_reference(name: str, app_id: str = "") -> bool:
    """Return True if an app query, catalog name, or AppID refers to a terminal/shell."""
    norm_name = sanitize_app_query(name).lower()
    norm_id = _normalize_unicode_text(app_id).lower()
    if TERMINAL_NAME_WORD_RE.search(norm_name):
        return True
    if any(kw in norm_name for kw in TERMINAL_APP_KEYWORDS):
        return True
    return any(kw in norm_id for kw in TERMINAL_APPID_KEYWORDS)


def is_blocked_security_app_reference(name: str, app_id: str = "") -> bool:
    """Return True if an app query, catalog name, or AppID refers to a blocked admin/security tool."""
    norm_name = sanitize_app_query(name).lower()
    norm_id = _normalize_unicode_text(app_id).lower()
    if norm_name in BLOCKED_SECURITY_EXACT_NAMES:
        return True
    combined = f"{norm_name} {norm_id}"
    return any(kw in combined for kw in BLOCKED_SECURITY_APP_KEYWORDS)


def is_password_manager_reference(name: str, app_id: str = "") -> bool:
    """Return True if an app name, process, or AppID refers to a password manager."""
    combined = f"{sanitize_app_query(name).lower()} {_normalize_unicode_text(app_id).lower()}"
    return any(kw in combined for kw in PASSWORD_MANAGER_KEYWORDS)


def has_unsafe_launch_syntax(raw: str) -> bool:
    """Reject shell metacharacters, command chaining, and CLI execution flags."""
    text = _normalize_unicode_text(raw).strip()
    if not text or len(text) > 120:
        return True
    if UNSAFE_LAUNCH_CHARS_RE.search(text):
        return True
    return bool(UNSAFE_CLI_FLAG_RE.search(text))


def _default_browser_candidates() -> list[str]:
    """Inspect HKCU default https ProgId to prefer the user's configured browser."""
    try:
        import winreg

        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\Shell\Associations\UrlAssociations\https\UserChoice",
        ) as key:
            prog_id = str(winreg.QueryValueEx(key, "ProgId")[0] or "").lower()
        if "chrome" in prog_id:
            return ["google chrome", "chrome"]
        if "edge" in prog_id:
            return ["microsoft edge", "edge"]
        if "firefox" in prog_id:
            return ["firefox", "mozilla firefox"]
        if "brave" in prog_id:
            return ["brave"]
    except Exception:
        pass
    return []


def enumerate_installed_apps(*, force_refresh: bool = False) -> list[InstalledApp]:
    """Enumerate Windows Start Apps from shell:AppsFolder via COM (cached in RAM, no subprocess)."""
    global _catalog_loaded_at
    now = time.monotonic()
    with _catalog_lock:
        if not force_refresh and _catalog_cache and (now - _catalog_loaded_at) < _CATALOG_TTL_S:
            return list(_catalog_cache)

    items: list[InstalledApp] = []
    try:
        import comtypes
        import comtypes.client

        comtypes.CoInitialize()
        try:
            shell = comtypes.client.CreateObject("Shell.Application")
            folder = shell.NameSpace("shell:AppsFolder")
            if folder is not None:
                for item in folder.Items():
                    name = str(getattr(item, "Name", "") or "").strip()
                    app_id = str(getattr(item, "Path", "") or "").strip()
                    if name and app_id:
                        items.append(InstalledApp(name=name, app_id=app_id))
        finally:
            comtypes.CoUninitialize()
    except Exception:
        return list(_catalog_cache)

    with _catalog_lock:
        _catalog_cache.clear()
        _catalog_cache.extend(items)
        _catalog_loaded_at = time.monotonic()
    return items


def _is_non_app_shortcut(app: InstalledApp) -> bool:
    """Ignore web links and documentation files indexed inside shell:AppsFolder."""
    aid = app.app_id.strip().lower()
    if aid.startswith(("http://", "https://")):
        return True
    return aid.endswith(NON_APP_DOC_SUFFIXES)


def _match_catalog_candidates(
    query: str,
    eligible: Sequence[InstalledApp],
) -> InstalledApp | None:
    clean = sanitize_app_query(query)
    if not clean or has_unsafe_launch_syntax(query):
        return None
    low = clean.lower()

    candidates: list[str] = []
    if low in ("browser", "web browser"):
        candidates.extend(_default_browser_candidates())
    if low in APP_ALIASES:
        candidates.extend(APP_ALIASES[low])
    if low not in candidates:
        candidates.append(low)

    # Try each semantic candidate in priority order: exact > whole-word > word-prefix (>=3 chars)
    for cand in candidates:
        cand_low = cand.lower()
        for app in eligible:
            if app.name.lower() == cand_low:
                return app

        word_re = re.compile(rf"\b{re.escape(cand_low)}\b")
        word_matches = [app for app in eligible if word_re.search(app.name.lower())]
        if word_matches:
            word_matches.sort(key=lambda a: (not a.name.lower().startswith(cand_low), len(a.name)))
            return word_matches[0]

        if len(cand_low) >= 3:
            prefix_re = re.compile(rf"\b{re.escape(cand_low)}")
            prefix_matches = [app for app in eligible if prefix_re.search(app.name.lower())]
            if prefix_matches:
                prefix_matches.sort(
                    key=lambda a: (not a.name.lower().startswith(cand_low), len(a.name))
                )
                return prefix_matches[0]

    return None


def resolve_app_target(
    query: str,
    catalog: Sequence[InstalledApp] | None = None,
) -> InstalledApp | None:
    """Resolve an app query against the full Start Apps catalog (before policy filtering) for SafetyGuard."""
    if not query or has_unsafe_launch_syntax(query):
        return None
    items = list(catalog) if catalog is not None else enumerate_installed_apps()
    apps_only = [app for app in items if not _is_non_app_shortcut(app)]
    return _match_catalog_candidates(query, apps_only)


def resolve_installed_app(
    query: str,
    catalog: Sequence[InstalledApp],
    *,
    block_terminals: bool = True,
) -> InstalledApp | None:
    """Resolve a user/model app name against installed Windows Start apps using aliases and scoring."""
    clean = sanitize_app_query(query)
    if not clean or has_unsafe_launch_syntax(query):
        return None

    def _allowed(app: InstalledApp) -> bool:
        if _is_non_app_shortcut(app):
            return False
        if is_blocked_security_app_reference(app.name, app.app_id):
            return False
        return not (block_terminals and is_terminal_app_reference(app.name, app.app_id))

    eligible = [app for app in catalog if _allowed(app)]
    return _match_catalog_candidates(clean, eligible)


def _shell_execute_open(target: str) -> bool:
    """Launch a resolved shell:AppsFolder target or safe executable via Win32 ShellExecuteW."""
    shell32 = ctypes.windll.shell32
    shell32.ShellExecuteW.argtypes = [
        wintypes.HWND,
        wintypes.LPCWSTR,
        wintypes.LPCWSTR,
        wintypes.LPCWSTR,
        wintypes.LPCWSTR,
        ctypes.c_int,
    ]
    shell32.ShellExecuteW.restype = ctypes.c_void_p
    res = shell32.ShellExecuteW(None, "open", target, None, None, SW_SHOWNORMAL)
    return int(res or 0) > 32


def launch_windows_app(
    query: str,
    *,
    block_terminals: bool = True,
    catalog_provider: Callable[[], Sequence[InstalledApp]] | None = None,
    executor: Callable[[str], bool] | None = None,
) -> LaunchResult:
    """Safely resolve and launch a Windows application by natural name without invoking a shell."""
    clean = sanitize_app_query(query)
    if not clean or has_unsafe_launch_syntax(query):
        return LaunchResult(launched=False, reason=f"Invalid or unsafe app name: {query!r}")
    if is_blocked_security_app_reference(clean):
        return LaunchResult(launched=False, reason=f"Blocked security/admin app: {clean!r}")
    if block_terminals and is_terminal_app_reference(clean):
        return LaunchResult(launched=False, reason=f"Blocked terminal app: {clean!r}")

    catalog = list(catalog_provider()) if catalog_provider is not None else enumerate_installed_apps()
    exec_fn = executor or _shell_execute_open

    matched = resolve_installed_app(clean, catalog, block_terminals=block_terminals)
    if matched is not None:
        ok = exec_fn(f"shell:AppsFolder\\{matched.app_id}")
        return LaunchResult(
            launched=ok,
            app_name=matched.name,
            app_id=matched.app_id,
            reason="" if ok else f"Windows failed to launch {matched.name!r}",
        )

    # Safe fallback for core Windows built-in GUI tools if COM catalog was empty/unavailable
    low = clean.lower()
    if low in SAFE_FALLBACK_EXES:
        exe_name = SAFE_FALLBACK_EXES[low]
        exe_path = shutil.which(exe_name) or exe_name
        ok = exec_fn(exe_path)
        return LaunchResult(
            launched=ok,
            app_name=clean,
            app_id=exe_path,
            reason="" if ok else f"Windows failed to launch {exe_name!r}",
        )

    return LaunchResult(launched=False, reason=f"No installed Windows app matched {clean!r}")

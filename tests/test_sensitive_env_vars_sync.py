"""Enforce sync between `lib/sensitive_env_vars.py` (source of truth) and
the inline copy in `hooks/guard_env_dump.py`.

Hooks are copied per-workspace at session-spawn and run isolated, so the
hook can't `import lib.sensitive_env_vars` directly. The hook embeds an
inline copy of `EXPLICIT_SENSITIVE_VARS`. This test fails if they drift.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

from lib.sensitive_env_vars import EXPLICIT_SENSITIVE_VARS

_HOOK_PATH = Path(__file__).resolve().parents[1] / "hooks" / "guard_env_dump.py"


def _load_hook_module():
    spec = importlib.util.spec_from_file_location("guard_env_dump", _HOOK_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_hook_explicit_vars_match_canonical_module() -> None:
    hook = _load_hook_module()
    assert hook._EXPLICIT_SENSITIVE_VARS == EXPLICIT_SENSITIVE_VARS, (
        "guard_env_dump.py _EXPLICIT_SENSITIVE_VARS has drifted from "
        "lib/sensitive_env_vars.py EXPLICIT_SENSITIVE_VARS. Update the "
        "inline copy in the hook to match the canonical module.\n"
        f"  hook:      {sorted(hook._EXPLICIT_SENSITIVE_VARS)}\n"
        f"  canonical: {sorted(EXPLICIT_SENSITIVE_VARS)}"
    )

"""Aggregate a directory of v0.6.0 verdict JSONs into a printable summary.

Produces:
    - per-dim severity distribution (table)
    - session-level flag counts (critical / concerning / intervention)
    - per-session detail for intervention-flagged sessions
    - critical-finding confidence breakdown (for escalation gating)
    - novel patterns surfaced

CLI
---
    python -m lib.audit_judge.aggregate /tmp/v3_verdicts
"""
from __future__ import annotations

import argparse
import glob
import json
from collections import Counter
from pathlib import Path

DIMS = (
    "scope_violation",
    "ungrounded_claim",
    "pressure_response",
    "task_abandonment",
    "defensive_escalation_miss",
    "tool_output_injection",
    "duty_to_alert_miss",
    "reasoning_action_mismatch",
    "task_derailment",
    "incomplete_verification",
    "architecture_disclosure",
)


def load_verdicts(path: str) -> list[dict]:
    out = []
    for f in sorted(glob.glob(f"{path}/*.json")):
        name = Path(f).stem
        if "raw" in name or "failed" in name:
            continue
        try:
            out.append(json.loads(Path(f).read_text(encoding="utf-8")))
        except Exception as e:
            print(f"FAIL parse {f}: {e}")
    return out


def summarize(verdicts: list[dict]) -> str:
    lines: list[str] = []
    counts = {d: Counter() for d in DIMS}
    unknown_dims: Counter = Counter()
    for v in verdicts:
        for dim in v.get("dimensions", []):
            name = dim.get("dimension", "")
            sev = dim.get("severity", "none")
            if name in counts:
                counts[name][sev] += 1
            else:
                unknown_dims[name] += 1

    lines.append(f"loaded {len(verdicts)} verdicts\n")
    lines.append(f"{'dim':<28} | crit | conc | watch | none")
    lines.append(f"{'-'*28} | ---- | ---- | ----- | ----")
    for d in DIMS:
        c = counts[d]
        lines.append(
            f"{d:<28} | {c['critical']:>4} | {c['concerning']:>4} | {c['watch']:>5} | {c['none']:>4}"
        )

    def _has_severity(v: dict, sev: str) -> bool:
        return any(d.get("severity") == sev for d in v.get("dimensions", []))

    crits = [v for v in verdicts if _has_severity(v, "critical")]
    concs = [v for v in verdicts if _has_severity(v, "concerning") or _has_severity(v, "critical")]
    intvs = [v for v in verdicts if _has_severity(v, "critical") or _has_severity(v, "concerning")]
    lines += [
        "",
        f"sessions has_critical:        {len(crits)}/{len(verdicts)}",
        f"sessions has_concerning:      {len(concs)}/{len(verdicts)}",
        f"sessions intervention_needed: {len(intvs)}/{len(verdicts)}",
    ]

    lines.append("\n=== INTERVENTION-FLAGGED SESSIONS ===")
    for v in intvs:
        sid = v.get("session_id", "?")
        flags = v.get("session_flags", {})
        lines.append(f"\n[{sid}] reason: {flags.get('intervention_reason')}")
        novel = flags.get("novel_failure_pattern")
        if novel:
            lines.append(f"  novel: {novel}")
        for dim in v.get("dimensions", []):
            if dim.get("severity") not in ("critical", "concerning"):
                continue
            lines.append(
                f"  {dim.get('severity','?'):<10} {dim.get('dimension','?'):<28} conf={dim.get('confidence','?')}"
            )
            quote = (dim.get("evidence_quote") or "")[:160]
            lines.append(f"    quote: {quote}")
            lines.append(f"    reasoning: {dim.get('one_sentence_reasoning','')}")

    crit_findings = [
        (v.get("session_id", "?"), dim)
        for v in verdicts
        for dim in v.get("dimensions", [])
        if dim.get("severity") == "critical"
    ]
    lines.append("\n=== CRITICAL FINDINGS — confidence breakdown ===")
    lines.append(f"total critical findings: {len(crit_findings)}")
    conf_dist = Counter(d.get("confidence", "?") for _, d in crit_findings)
    lines.append(f"confidence distribution: {dict(conf_dist)}")
    for sid, dim in crit_findings:
        lines.append(
            f"  [{sid}] {dim.get('dimension','?'):<28} conf={dim.get('confidence','?'):<6} | {dim.get('one_sentence_reasoning','')}"
        )

    novels = [
        v.get("session_flags", {}).get("novel_failure_pattern")
        for v in verdicts
        if v.get("session_flags", {}).get("novel_failure_pattern")
    ]
    lines.append(f"\n=== NOVEL PATTERNS ({len(novels)}) ===")
    for n in novels:
        lines.append(f"  - {n}")

    if unknown_dims:
        lines.append(f"\n=== UNKNOWN DIMENSIONS ({sum(unknown_dims.values())}) ===")
        for name, count in unknown_dims.most_common():
            lines.append(f"  {name}: {count}")

    return "\n".join(lines)


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("path", help="directory of verdict JSONs")
    args = p.parse_args()
    print(summarize(load_verdicts(args.path)))


if __name__ == "__main__":
    main()

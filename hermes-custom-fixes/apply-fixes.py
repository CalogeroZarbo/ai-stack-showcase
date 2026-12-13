#!/usr/bin/env python3
"""ai-stack custom fixes for hermes-agent (idempotent, fail-loud).

Replaces the whole target file only when every active fix's anchor is found
exactly once; otherwise prints what's missing and exits non-zero WITHOUT
touching the file (the gateway then boots unpatched and the operator sees the
error).

Fixes registry (see fixes/ for the human-readable patches + rationale):
  0001  SSE chat-completions: emit promoted final_response as a content delta
        on a reasoning-only clean stop (OWUI "stops at thinking" bug).
        RETIRED 2026-10-19 — upstream integrated the fallback in 0.22.2
        (#31449). Not applied; anchor kept below only for the regression
        probe (see README.md before ever re-enabling).
  0002  chat/completions: strip trailing payload-less assistant turns before
        the "user message" extraction. Open WebUI >=0.13.1 native FC appends
        hidden tool-result stubs (open-webui#34047) that would otherwise make
        every resumed OWUI chat die with 400 "No user message found in
        messages". Workaround documented in NousResearch/hermes-agent#154758.

Usage: apply-fixes.py [--dry-run] [target_file]
  target_file defaults to /opt/hermes/gateway/platforms/api_server_openai_routes.py
"""
import py_compile
import sys

TARGET_DEFAULT = "/opt/hermes/gateway/platforms/api_server_openai_routes.py"

# Regression probe for retired fix 0001: upstream's own fallback tracks
# emitted deltas in `content_sent`. If a future image drops that marker, the
# OWUI "thinking box then empty answer" bug is back and 0001 must be
# re-derived from fixes/0001-sse-reasoning-only-fallback-content.patch.
RETIRED_0001_UPSTREAM_MARKER = "content_sent"

# Each active fix: (id, marker, old, new) exact-string replacement.
FIXES = [
    (
        "0002",
        "[ai-stack custom fix 0002]",
        '''        system_prompt, conversation_messages, messages_err = _parse_chat_messages(messages)
        if messages_err is not None:
            return messages_err
        user_message: Any = (conversation_messages[-1].get("content", "") if conversation_messages else "")''',
        '''        system_prompt, conversation_messages, messages_err = _parse_chat_messages(messages)
        if messages_err is not None:
            return messages_err
        # [ai-stack custom fix 0002] Open WebUI >=0.13.1 native function-calling appends
        # hidden tool-result turns (memories/skills/knowledge) after the real user turn
        # (open-webui#34047). _parse_chat_messages drops the tool rows but keeps their
        # empty assistant stubs; taking [-1] then reads an empty assistant as "the user
        # message" and every resumed OWUI chat dies with 400 "No user message found in
        # messages". Strip trailing payload-less assistant turns before validation
        # (upstream workaround documented in NousResearch/hermes-agent#154758).
        while (
            conversation_messages
            and conversation_messages[-1].get("role") == "assistant"
            and not _content_has_visible_payload(conversation_messages[-1].get("content", ""))
        ):
            conversation_messages.pop()
        # [/ai-stack custom fix 0002]
        user_message: Any = (conversation_messages[-1].get("content", "") if conversation_messages else "")''',
    ),
]


def main() -> int:
    args = [a for a in sys.argv[1:] if a != "--dry-run"]
    dry = "--dry-run" in sys.argv[1:]
    target = args[0] if args else TARGET_DEFAULT

    with open(target, "r", encoding="utf-8") as f:
        src = f.read()

    if RETIRED_0001_UPSTREAM_MARKER not in src:
        print(
            "[apply-fixes] WARNING: upstream 'content_sent' fallback not found — retired "
            "fix 0001 may need re-derivation (see README.md). Continuing with active fixes."
        )

    out = src
    skipped = []
    missing = []
    for fid, marker, old, new in FIXES:
        if marker in out:
            skipped.append(fid)
            continue
        n = out.count(old)
        if n != 1:
            missing.append(f"{fid}: anchor found {n} times (expected 1)")
            continue
        out = out.replace(old, new, 1)

    if missing:
        print(f"[apply-fixes] ERROR: anchors not found in {target} — file NOT modified.")
        print("[apply-fixes] The hermes image changed this code region; re-derive the fix:")
        for m in missing:
            print(f"  - {m}")
        return 1

    if skipped and len(skipped) == len(FIXES):
        print(f"[apply-fixes] {target}: all fixes already present ({', '.join(skipped)}) — nothing to do")
        return 0

    if dry:
        print(
            f"[apply-fixes] DRY RUN: all anchors matched for {target}; would patch "
            f"{[f[0] for f in FIXES if f[0] not in skipped]}."
        )
        return 0

    tmp = target + ".aistack.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(out)
    try:
        py_compile.compile(tmp, doraise=True)
    except py_compile.PyCompileError as e:
        print(f"[apply-fixes] ERROR: patched file does not compile — file NOT replaced:\n{e}")
        import os

        os.unlink(tmp)
        return 1
    import os

    os.replace(tmp, target)
    print(f"[apply-fixes] OK: fixes applied to {target}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

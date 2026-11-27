You are starting (or resuming) work in this workspace. It contains a build kit for a local cognitive assistant: `SPEC.md` (requirements), `AGENTS.md` (working rules), `docs/PLAN.md` (work packets), `docs/HANDOFF.md` (session log).

Do exactly this:

1. Read `AGENTS.md`, `docs/PLAN.md`, and the last 3 entries of `docs/HANDOFF.md`. Do not read the rest of `SPEC.md` yet.
2. Follow the "Session start" steps in `AGENTS.md`: verify real state, pick or claim one packet, read only its listed SPEC sections plus SPEC sections 1, 2.1 and 13.
3. Complete that packet to its exit command, with evidence, then write the HANDOFF entry. Continue to the next eligible packet only while your context allows a clean stop; otherwise stop after the entry.

If this is a fresh workspace, start with WP-00. Native only (Windows primary, Linux where practical); no Docker, WSL, containers or virtual machines. Do not claim anything is done without running its exit command in this session.

[Optional, set by the operator: "You are agent <name>. Work on WP-xx." For parallel work, also: "Use git worktree wp-xx on branch wp-xx."]

# Project Rules for AI Agents

## Git Commit After Completing a Plan

Whenever you finish implementing a plan (e.g. a file under `docs/plans/*.md` or any explicit multi-step implementation plan):

1. **Verify first:** Ensure all tasks in the plan are complete, tick `[x]` on completed checklist items in the plan file, and run the relevant `pytest` test suite to confirm 100% pass with no regressions.
2. **Stage scoped files only:** Stage the modified/added files belonging to that plan (including tests and the updated plan file). Do **not** blindly stage unrelated dirty changes that were already in the working tree.
3. **Commit immediately:** Create a git commit right away using a clear Conventional Commit message (e.g. `feat(realism): ...` or `fix(...): ...`) without waiting to be asked.
4. **Do not push:** Never run `git push` automatically unless the user explicitly asks to push.

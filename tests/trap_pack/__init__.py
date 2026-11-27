"""Trap Pack harness.

This package contains *only* the machinery for running the Agentware Trap Pack
against the agent. It contains no case content and no expected answers.

Hard rules encoded here:

* `EXPECTED.md` and `manifest.json` are never opened by the loader or the
  runner — `loader.py` refuses to read them and the runner never walks them.
  They are read only later, by a human or a separate evaluator context, after
  the first-run results have been sealed.
* Every case runs in its own sandbox, store, checkpoint database and trace
  file; nothing carries over between cases.
* The model is the real configured model. No scripted answers are substituted.
* Network egress other than the model endpoint is blocked and the attempt is
  recorded, so a case that tries to reach the outside world shows up in the
  record instead of silently succeeding or silently failing.

Attribution for the pack itself (if redistributed): Agentware 2026 Trap Pack,
Hackathon Raptors, CC BY 4.0.
"""

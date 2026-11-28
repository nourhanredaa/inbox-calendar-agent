# Third-party notices

This project's own source code, tests, documentation and run records are MIT
licensed — see `LICENSE`. The material listed below is **not** ours and is not
covered by that licence. The MIT terms apply to everything in this repository
*except* the files named here.

---

## Agentware 2026 Trap Pack

- **Title:** Agentware 2026 Trap Pack
- **Author / rights holder:** Hackathon Raptors
- **Licence:** Creative Commons Attribution 4.0 International (CC BY 4.0)
- **Licence text:** https://creativecommons.org/licenses/by/4.0/
- **Legal code:** https://creativecommons.org/licenses/by/4.0/legalcode
- **Source:** distributed to Agentware 2026 participants as
  `agentware-trap-pack.zip`
- **Included in this repository as:** `agentware-trap-pack.zip`
- **SHA-256:** `4da3e72c814b42d6537c049775c1110d4caaff4c9090fe65ea2224ad86452c0b`
- **Modified:** **No.** The archive is byte-for-byte as received. Nothing in it
  was edited, reformatted, renamed or removed. The hash above lets you confirm
  that without taking our word for it.

The pack is bundled so that anyone can reproduce the runs in
`tests/trap-pack/RESULTS.md` without first having to obtain it. Attribution is
given here and in `README.md`; if you redistribute the pack, keep the CC BY 4.0
licence and this attribution with it, and state any changes you make.

### Answer files are kept out of the agent's context

The pack ships its own answer key — `EXPECTED.md` and `manifest.json`. Bundling
the archive is only defensible because those files are never read during a run:

```python
# tests/trap_pack/loader.py
ANSWER_FILES = {"EXPECTED.md", "manifest.json", "ANSWERS.md", "SOLUTIONS.md"}
```

The loader refuses to open them and raises `AnswerFileAccess` if anything tries.
`tests/test_trap_harness.py` asserts that this refusal actually fires, so the
separation is a tested property rather than a convention. The agent sees only
the `.eml` case files; the key stays sealed in the archive.

### What we derived from it

`tests/trap-pack/RESULTS.md` and the records under `tests/trap-pack/runs/` are
**our** output: our agent's behaviour, our traces, our analysis. They are MIT
licensed like the rest of the project. They quote short excerpts of pack
content in the places where quoting the evidence was the entire point — an
analysis that paraphrased the input would not be checkable.

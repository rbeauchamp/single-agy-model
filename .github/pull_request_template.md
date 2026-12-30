<!-- Replace this comment with a short paragraph stating what the change does and why, for a reader who saw none of the work. This description becomes the squash-merge commit body on main, so write it as a record of the change as it stands, not of how its review went. If the change resolves issues, add a closing line of its own for each one (`Closes #N.`). Keep the four top-level headings below in every pull request, with their text unchanged and in this order; where a section has nothing to report, write one line stating so and why instead of removing it. Write each paragraph and each list item on a single line, because GitHub renders line breaks as hard breaks. Never include private paths, secrets, or AI co-author trailers.

Pre-submission checklist (verify before requesting review; this comment is stripped when replaced):
- Local checks: `make check` and `agy plugin validate --strict .` passed cleanly (plus `make test-e2e` if runtime hook behavior changed).
- Hygiene & invariants: zero hardcoded local home paths, private identifiers, secrets, runtime model/effort defaults, root `AGENTS.md`, or AI co-author trailers.
- Version parity: `plugin.json`, `pyproject.toml`, and `README.md`'s static release badge stay in lockstep; bump only in a dedicated release-prep PR (see `CONTRIBUTING.md`).
- Security scope: respects `SECURITY.md` and Trusted Computing Base boundaries; never discloses unpatched vulnerabilities in public PRs.
- AI assistance disclosure: if AI tools assisted materially, briefly note the scope and human verification performed in the summary or `# Intent accounting` (never via `Co-Authored-By` trailers).
-->

# Intent accounting

<!-- Replace this comment with five labelled parts, in plain words:
- Intent properties: the properties in `INTENT.md` that this change upholds or affects, stated so a reader can tell when each fails; trace any lower-level `SPEC.md`, `SECURITY.md`, `CONTRIBUTING.md`, or hook/plugin/schema invariant back to the `INTENT.md` property it realizes (and update `INTENT.md` first if this change adds or alters a top-level owner guarantee).
- Formal claims: the checks, schemas, lints, type checks, contract/unit tests, or isolated E2E runs (`make check`, `make test-e2e`, `agy plugin validate --strict .`, `actionlint`) that express each of those properties, each named so that a reader can find it; say so plainly where a property rests on prose alone.
- Trusted base: the assumptions those claims still rest on without proof, such as Antigravity hook dispatch, OS filesystem semantics, Git, Python stdlib, or host shell behavior, each with the source it was read from.
- Where proof would shrink it: which of those properties still rest on such an assumption, and which check, schema, or construction could remove each assumption.
- Specifications: for every hook contract, config schema, workflow, or repository rule the change adds or changes, what it requires, what it permits, what it rules out, and what it leaves unsaid, each with an example. Write "None." when the change adds or changes no specification.
-->

# Decisions

<!-- Replace this comment with one line for each choice made where another option was reasonable: the choice, alternatives set aside, and the reason, so a later reader can see and reverse it. Include any place where the change does more, less, or something different from what was asked, and why. Write "None." when no such choice was made. -->

# Accepted risk

<!-- Replace this comment with one line for each known way the change could fall short that is left open on purpose: the risk, where it lies, and why accepting it costs less than guarding against it. Include any unfixed review finding or skipped check and why. Write "None known." when there is none. -->

# Root cause

<!-- Only for a change that fixes a defect: the failed intent property (from `INTENT.md`), the executable contract that should have prevented it, the assumption relied on instead, the defect class and search for other sites, the root cause chain from intent to tooling, and the correction landed or handed off. For any other change, replace this comment with: None; this change repairs no defect. -->

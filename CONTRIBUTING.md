# Contributing to HDRI Editor

Thanks for helping! Bug reports, ideas and pull requests are all welcome.

## Reporting a bug or suggesting a feature

Open an [issue](https://github.com/mttfntn/hdri-editor-blender/issues/new/choose) and pick a form:

- **Bug report:** say which Blender version, which extension (HDRI Editor or HDRI Editor for Octane) and which version you use, your operating system (and your OctaneBlender version for the Octane one), and the steps to reproduce.
- **Feature request:** describe what you're trying to do, not only the solution you have in mind.

First, check whether someone has already opened an issue for the same thing. Security problems go through [SECURITY.md](SECURITY.md), not public issues.

## Changing the code

[HANDOVER.md](HANDOVER.md) explains how the code is organised and the pitfalls already found. Read it before a larger change. The most important rule:

- **Edit only `hdri_editor/__init__.py`.** The Octane version, `hdri_editor_octane/__init__.py`, is generated from it: run `python tools/make_octane.py` after every change (HANDOVER.md, "How to make a change").

1. **Fork** the repository and create a branch for your change.
2. You need **Blender 5.3** (the only supported version) and Python 3.11 or newer. OctaneBlender is optional (needed only for the Octane world tests).
3. Run the tests from the repo root. They run in a separate, headless Blender with a throwaway profile, so your own add-ons and preferences stay out of it:

   ```
   python tests/run.py
   python tests/run.py --octane "<your OctaneBlender add-on folder>"
   ```

   HANDOVER.md ("How to run the tests") has the details and the expected result. Never run the tests inside the Blender session you work in.
4. **If you fix a bug,** add a test that fails without your fix.
5. **If you change behaviour on purpose,** compare with the previous version (`python tests/compare_behaviour.py --ref <commit>`, see HANDOVER.md) and explain every difference in the pull request.
6. **Open a pull request.** The template has a short checklist, and CI runs the tests and checks that the Octane version was regenerated.

### Style

- Comments must say what the code does; check them when you change the code.
- No docstrings on Blender Operator, Panel or UIList classes (Blender shows them as tooltips): use `#` comments.
- Keep commits small, with messages that explain what changed and how you checked it.

## License

HDRI Editor is GPL-3.0-or-later. By contributing, you agree that your contribution is released under the same license.

# Repository Guidelines

## Purpose & Subtree Ownership

This repository provides shared GN build infrastructure embedded at `//build/`
through Git subtrees. The parent project tracks these files, and consumers are
expected to customize them. Shared fixes reach consumers through subtree updates.

The coding conventions below are defaults for this repository. When embedded,
the consuming project's documented conventions take precedence wherever they
conflict, including formatting, naming, and tooling rules. Check the parent's
contributor guidance before applying these defaults; retain rules it does not
override.

Preserve consumer modifications when merging updates and follow the parent's
subtree workflow. Keep upstream changes focused; avoid unnecessary file moves
or broad rewrites that complicate downstream merges. Application sources belong
outside `build/`; build configuration here remains editable by consumers.

## Project Structure

- `config/BUILDCONFIG.gn`: build arguments and default toolchain selection.
- `config/platforms.gni`: platform identifiers and flags.
- `config/compiler/BUILD.gn`: compiler configurations and baseline settings.
- `config/gnu/` and `config/win/`: GNU-style and Windows-specific configurations.
- `toolchains/`: GNU-style and Windows compiler templates and concrete toolchains.
- `tools/`: GN helpers for compilation databases, Linux package discovery,
  patching, file downloads, archive unpacking, and Rust integration.
- `bin/`: Python implementations invoked by GN helpers and toolchains.

## GN References & Verification

**Consult local `gn help` first for GN semantics.** It matches the installed
version, avoids network overhead, and may be more current than online docs.
Examples: `gn help tool`, `gn help template`, and `gn help exec_script`.
Use web documentation when local help is unavailable or insufficient.

For implementation references, prioritize Chromium's `build/` and other Google
GN projects. Much of this code originates from Chromium. Prefer upstream source
to third-party explanations, while preserving this repository's intentional
customizations and style.

Keep identical settings in `config/compiler/`; put toolchain-specific flags in
`config/gnu/` or `config/win/`. Shared configs compose platform implementations
where both exist. A shared config can also include common settings and select
the one platform implementation it needs. The shared `baseline` selects a
platform's `compiler` config; do not create platform-specific `baseline`
configs or empty platform implementations. Preserve existing public labels.
Chromium's `config/compiler/`, `config/gcc/`, and `config/win/` are useful
references when available, not required files in a consumer checkout.

**Test uncertain claims instead of trusting model memory or documentation
silence.** Before declaring a construct invalid or changing it on that basis,
make a minimal reproduction in the gitignored `out/` directory or outside this
repository. Run `gn gen`, inspect the Ninja rules, and run Ninja when execution
matters. Record the GN version, result, and limitations. If verification is
unavailable, state the uncertainty.

Shared fields such as `rspfile` intentionally live inside `toolchain()` and
apply to nested `tool()` blocks. Do not duplicate or underscore-prefix these
functional fields merely because they appear in an outer scope. Preserve the
pattern unless a reproduction demonstrates a problem.

## Development & Validation

The missing root `.gn` is intentional. Consumers own their entry points,
targets, and output directories. **Keep temporary `.gn` files, test projects,
and build output directories under the gitignored `out/` directory or outside
this repository.** Do not create them elsewhere in this shared build tree.

Validate through an existing consumer or a temporary workspace, preferably
under `out/`, or outside this repository, for example one created with `mktemp -d`.
A temporary consumer may have its own `.gn` and test targets, expose this
repository as `build/`, and run `gn gen` and Ninja. Keep harness files, logs,
and generated outputs in that workspace; follow an existing consumer's
instructions when using it.

Files under `out/` may be retained between tests for inspection and reuse;
cleanup is not required. Use separate subdirectories when tests need isolation.

Use source inspection and static checks here. For functional changes, exercise
affected helpers and representative consumer targets, configurations, and
platforms as applicable. No dedicated test suite or coverage threshold is
currently configured. Report checks, results, and validation not performed.
Formatting-only edits must preserve non-whitespace content.

Inspect helper arguments with `python3 bin/compile_db.py --help` or
`python3 bin/linux/pkg_config.py --help`.

## GN Style

- Use two-space indentation and a 120-column limit, following `.editorconfig`.
- **Never run `gn format`.** Format manually without imposing an 80-column limit.
- Remove trailing whitespace and retain final newlines.
- Use snake_case names. Prefix every private helper or temporary variable with
  `_` at every scope, including file, template, toolchain, and rule scope.
- Keep exported variables, public arguments, template inputs, and functional GN
  fields unprefixed. For example, `_object_directory` is a helper; `outputs`
  and `rspfile` control tool behavior.
- Always use `${var}` interpolation, never `$var`.
- `config/BUILDCONFIG.gn` and the defined toolchains determine which target
  platforms can be selected. GN rejects a build with no default toolchain or
  with a selected toolchain that is not defined, so guards for such impossible
  targets are dead code. Apply platform-independent settings without redundant
  platform checks; use platform guards when behavior or flag support differs
  between selectable targets.
- Document each template in a short Doxygen-style block: a one-line summary,
  a blank `#` line, then one `# name: description` line per input, marking
  optional inputs and their defaults. Do not narrate code; add inline comments
  only for non-obvious reasons.
- Build long argument lists in an `_args` variable before calling a function
  such as `exec_script`, instead of aligning continuation lines.
- Assert in templates that required inputs are defined, required lists are
  non-empty, and simple bounds hold, using messages such as
  `name(${target_name}) must specify field`.
- Forward `visibility` into targets a template declares with
  `forward_variables_from(invoker, [ "visibility" ])`.

## Python Style & Tooling

Follow the helpers in `bin/`:

- Use four spaces, snake_case names, top-level imports, and small typed functions.
  Prefer modern annotations such as `list[str]` and `collections.abc.Sequence`.
- Keep argparse setup and `sys.exit(main(...))` under the `__main__` guard.
  Pass explicit typed values to `main`, not an argparse namespace. Imports must
  not execute the CLI or launch subprocesses.
- Prefer standard-library modules and straightforward functions.
- Give each script a one-line module docstring. Document non-trivial functions
  with a short docstring and `Args:`, `Returns:`, or `Raises:` sections only
  where they add information. Skip trivial helpers and `main`.
- Validate arguments and filesystem state before doing work, since scripts can
  run outside GN. On invalid input, print a `tool: message` diagnostic to
  stderr, exit nonzero, and leave no side effects.
- Pass argument lists to subprocesses without a shell. Handle failures through
  `check=True` or return-code inspection. Catch specific expected exceptions,
  preserve useful diagnostics on stderr, and exit nonzero on failure. Reserve
  stdout for intended output, including machine-readable JSON.
- Use `shlex.split` for shell-quoted flags, `shlex.join` for diagnostic commands,
  and context managers for files. Choose text or binary I/O deliberately.
- Keep invoked binaries configurable through GN arguments and the script's
  `--binary` option. Both `ninja_bin` and `pkg_config_bin` follow this convention.
  Allow defaults and explicit paths; never silently replace the supplied binary.
  Preserve this customization when adapting upstream code.

Check changed Python files with available Pylance diagnostics or Ruff, for
example `ruff check bin/compile_db.py`. Discover available tooling and follow
consumer configuration; do not assume any contributor's editor or tools.

If unavailable, report that linting was not run and why. Do not automatically
install or download tools. An available runner such as `uv` may be appropriate;
assess cache access and downloads case by case and request required elevated
permissions before those operations. Report the tool used and its results.

## Commits & Pull Requests

Use concise, imperative commit subjects, such as `Fix Linux linker flags`.
Describe the problem, resulting behavior, validation, and consumer impact in
PRs; link relevant issues. Treat `//build/...` paths, GN arguments, and template
inputs as shared interfaces. Document breaking changes and consumer updates.

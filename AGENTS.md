# Repository Guidelines

## Subtree ownership

This repository provides shared GN build infrastructure. Consumers embed it at
`//build/` through Git subtrees and own their root `.gn`, application targets,
and output directories. `misc/.gn` is a consumer example.

Follow the parent project's documented conventions and subtree workflow where
they differ from these defaults. Preserve consumer customizations during subtree
updates. Keep shared changes focused so they merge cleanly. Treat
`//build/...` labels, public GN arguments, and template inputs as shared
interfaces. Document breaking changes and any steps consumers need to take.

## Where things live

- `config/BUILDCONFIG.gn` defines shared build arguments, platform flags, host
  and target triples, and default toolchain selection.
- `config/compiler/BUILD.gn` defines shared compiler configs. Its `baseline`
  includes the shared `compiler` config, which selects the platform compiler
  config. Keep common settings here, GNU and MSVC settings in `config/gnu/`
  and `config/win/`, and Rust settings in `config/rust/`. Keep `baseline`
  shared and compose platform configs where flags differ. Preserve public
  config labels.
- `toolchains/BUILD.gn` declares the shipped Linux and Windows toolchains.
  `toolchains/gnu.gni` and `toolchains/cl.gni` implement the GNU-style and
  MSVC-style templates. The LLVM templates find LLVM executables on `PATH`
  by default. Consumers can supply a non-empty `llvm_bin_dir` for an explicit
  installation, including a Conan-staged one.
- `tools/` contains GN helpers for compilation databases, Linux package
  discovery, and Rust integration. `bin/` contains the Python implementations
  invoked by GN helpers and toolchains.
- `conan/` contains the LLVM and Python recipes and the shared `build_helpers`
  Python requirement. Recipes use `conandata.yml` for platform-specific archive
  names and SHA-256 checksums.

## GN conventions

- Use two spaces, a 120-column limit, and manual formatting. **Never run
  `gn format`.** Remove trailing whitespace and keep final newlines.
  Preserve non-whitespace content in formatting-only changes.
- Use snake_case and `${var}` interpolation. Prefix private variables with
  `_` at every scope. Public arguments, template inputs, exported variables,
  and functional GN fields such as `outputs` and `rspfile` keep their names.
- Keep shared fields such as `rspfile` at `toolchain()` scope when nested
  `tool()` blocks inherit them. Verify inheritance before moving these fields.
- Use platform guards where selectable targets differ in behavior or flag
  support. Check `config/BUILDCONFIG.gn` and the declared toolchains before
  adding a guard for a platform the build cannot select.
- Keep template comments brief. Explain defaults, path bases, or caller
  constraints when the declaration alone leaves them unclear. Assert required
  inputs, non-empty required lists, and simple bounds. Include the template
  and target name in diagnostics.
- Forward `visibility` to declared targets that support it. Build long
  argument lists in an `_args` variable before passing them to `exec_script`
  or similar functions.

## Python and Conan conventions

- Match nearby code. Use four spaces, snake_case, top-level imports, and
  small typed functions. Prefer the standard library for standalone helpers.
- Give standalone scripts a one-line module docstring. Document non-obvious
  behavior in short function docstrings. Keep argparse setup and
  `sys.exit(main(...))` under the `__main__` guard. Pass typed arguments to
  `main` and keep imports free of CLI and subprocess side effects.
- Validate arguments and filesystem state before writing. Send
  `tool: message` diagnostics to stderr, exit nonzero on failure, and reserve
  stdout for intended output. Use context managers for I/O.
- Run subprocesses with argument lists and check their status. Catch specific
  expected exceptions and preserve useful diagnostics. Use `shlex.split` for
  shell-quoted flags and `shlex.join` for diagnostic commands.
- Preserve explicit executable overrides. Follow the `ninja_bin` and
  `pkg_config_bin` pattern where GN passes the chosen binary to the helper's
  `--binary` option.
- Reuse the Conan helpers for checksummed downloads. `Binary` and
  `Repository` replace their destination when the checksum marker is missing
  or differs. Give each archive its own extraction directory when combining
  components.

## Validation

Consult local `gn help` first for GN semantics. It matches the installed GN.
Use upstream GN documentation if local help is insufficient. When looking for
implementation examples, prefer Chromium's build files or other Google GN
projects and preserve intentional differences in this repository.

Validate through a consumer checkout or a temporary consumer that exposes
this repository as `build/`. Keep temporary `.gn` files, harnesses, logs, and
generated outputs under the ignored `out/` directory or outside this
repository. Follow the consumer's instructions when validating there.

- For uncertain GN behavior, make a minimal reproduction, run `gn gen`,
  inspect the Ninja rules, and run Ninja when execution matters. Record the GN
  version and what was verified.
- For functional changes, exercise the affected helpers and representative
  targets, configurations, and platforms. For Rust sysroot changes, verify
  both the Rust build and the sysroot paths in `gn gen --export-rust-project`.
- For changed Python files, use available Pylance diagnostics or Ruff and
  respect the consumer's tooling configuration. Use the scripts' `--help`
  output to check CLI arguments. If lint tooling is unavailable, report that
  limitation and avoid installing it automatically.

There is no dedicated test suite or coverage threshold. Report what passed
and any relevant checks you could not run.

## Commits and pull requests

Use concise, imperative subjects. In a pull request, explain the problem,
the behavior change, validation, and consumer impact. Link relevant issues.

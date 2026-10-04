# Vendored Valmer wheel

`valmer_connectors-0.1.47-py3-none-any.whl` is an unmodified build of
`valmer-connectors` tag `v0.1.47` (commit `3a8d75b`). Its metadata requires
`mainsequence>=9.0.5,<10`, `mainsequence-metatable>=0.1.18,<0.2` and
`ms-markets>=2.2.2,<3`, matching this project's pins. It installs only the
`valmer_connectors` package; 0.1.46 also installed top-level `migrations`,
`banxico`, `fred` and `agents` packages, which this project never imported.

Wheel SHA-256:
`624786d2e2515ac2ff7aa399ce3297cae243c8c3a3d6e8e53351d6a5abeb8c70`.

It was built from a `git archive` of the tag, with the zip timestamps fixed to
the tagged commit's time, so the same commands reproduce the same SHA-256 while
the build backend (setuptools 84.0.0) is unchanged:

```bash
mkdir valmer-v0.1.47
git -C /path/to/valmer-connectors archive v0.1.47 | tar -x -C valmer-v0.1.47
cd valmer-v0.1.47
SOURCE_DATE_EPOCH="$(git -C /path/to/valmer-connectors log -1 --format=%ct v0.1.47)" \
  uv build --wheel --out-dir dist
shasum -a 256 dist/valmer_connectors-0.1.47-py3-none-any.whl
```

To update it, build a wheel the same way from a newer Valmer release tag,
replace this file, update the `[tool.uv.sources]` path and the
`valmer-connectors>=` floor in `pyproject.toml` to that wheel's version, run
`uv lock --upgrade-package valmer-connectors` and `uv sync`, and regenerate
`requirements.txt` with the command in its header. Record the new tag, commit
and SHA-256 here.

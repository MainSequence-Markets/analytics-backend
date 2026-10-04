# Vendored Valmer wheel

`valmer_connectors-0.1.47-py3-none-any.whl` is an unmodified build of the
`valmer-connectors` 0.1.47 release, commit
`bb7b5b0631d875b76bd2cbc6af72970dad1dcd0a` (tag `v0.1.47`). Its metadata requires
`mainsequence>=9.0.6,<10`, `mainsequence-metatable>=0.1.20,<0.2` and
`ms-markets>=2.2.5,<3`, matching this project's pins. It installs only the
`valmer_connectors` package.

Wheel SHA-256:
`2be6b9f4a4af1bf508a529c4f5e5db3d0ac085cfb20363b3c86bd115756f6ab9`.

It was built from a `git archive` of that commit, with the zip timestamps fixed
to the commit's time, so the same commands reproduce the same SHA-256 while the
build backend (setuptools 84.0.0) is unchanged:

```bash
COMMIT=bb7b5b0631d875b76bd2cbc6af72970dad1dcd0a
mkdir valmer-0.1.47
git -C /path/to/valmer-connectors archive "$COMMIT" | tar -x -C valmer-0.1.47
cd valmer-0.1.47
SOURCE_DATE_EPOCH="$(git -C /path/to/valmer-connectors log -1 --format=%ct "$COMMIT")" \
  uv build --wheel --out-dir dist
shasum -a 256 dist/valmer_connectors-0.1.47-py3-none-any.whl
```

To update it, build a wheel the same way from a newer Valmer release commit,
replace this file, update the `[tool.uv.sources]` path and the
`valmer-connectors>=` floor in `pyproject.toml` to that wheel's version, run
`uv lock --upgrade-package valmer-connectors` and
`uv sync --reinstall-package valmer-connectors` (a rebuilt wheel can keep its
version number), and regenerate `requirements.txt` with the command in its
header. Record the new commit, tag and SHA-256 here;
`tests/test_vendored_valmer_wheel.py` checks that this file, `uv.lock` and the
wheel agree.

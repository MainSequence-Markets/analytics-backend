# Vendored Valmer wheel

`valmer_connectors-0.1.47-py3-none-any.whl` is an unmodified build of the
`valmer-connectors` 0.1.47 release, commit
`45c661955eca9fac49f7f752c2f60514ff585320` (tag `v0.1.47`). Its metadata requires
`mainsequence>=9.0.6,<10`, `mainsequence-metatable>=0.1.20,<0.2` and
`ms-markets>=2.2.5,<3`, matching this project's pins. It installs only the
`valmer_connectors` package.

Wheel SHA-256:
`2b8ef51d729033e1fe7ae0ae45bf31e92aa41804019ffe81a9d12f0ef63adb73`.

It was built from a `git archive` of that commit, with the zip timestamps fixed
to the commit's time, so the same commands reproduce the same SHA-256 while the
build backend (setuptools 84.0.0) is unchanged:

```bash
COMMIT=45c661955eca9fac49f7f752c2f60514ff585320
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

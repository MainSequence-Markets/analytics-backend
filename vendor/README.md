# Vendored Valmer wheel

`valmer_connectors-0.1.48-py3-none-any.whl` is an unmodified build of `valmer-connectors` 0.1.48,
release commit `c55fc4e06c32e2965f31fc0a064b97835f93e9e7`. Valmer's push tags that release; the
tag must point at this commit. The wheel's metadata requires `mainsequence>=9.0.24,<10`,
`mainsequence-metatable>=0.1.34,<0.2` and `ms-markets==2.2.10`. The project now requires
`mainsequence>=9.0.29,<10`, `mainsequence-metatable>=0.1.57,<0.2` and `ms-markets==3.0.0`
(ms-markets ADR 0047), so this wheel no longer resolves with it: vendor a Valmer build that
requires ms-markets 3.0.0 before regenerating `uv.lock` and `requirements.txt`.
`tests/test_vendored_valmer_wheel.py` marks the specifier check as an expected failure until
then. It installs only the `valmer_connectors` package, byte-identical to
`src/valmer_connectors` at that commit.

Wheel SHA-256:
`294c32578de0415435f47fcf4714f2439a5516cd427fb60eb7375b0d84341708`.

It was built from a `git archive` of that commit, with `SOURCE_DATE_EPOCH` set to the commit's
time (`1791984363`) and the build backend pinned to setuptools 84.0.0 and wheel 0.48.0, so the
same commands reproduce the same SHA-256:

```bash
COMMIT=c55fc4e06c32e2965f31fc0a064b97835f93e9e7
mkdir -p valmer-0.1.48/src valmer-0.1.48/dist
git -C /path/to/valmer-connectors archive "$COMMIT" | tar -x -C valmer-0.1.48/src
printf 'setuptools==84.0.0\nwheel==0.48.0\n' > valmer-0.1.48/build-constraints.txt
SOURCE_DATE_EPOCH="$(git -C /path/to/valmer-connectors log -1 --format=%ct "$COMMIT")" \
  uv build --wheel --out-dir valmer-0.1.48/dist \
  --build-constraints valmer-0.1.48/build-constraints.txt valmer-0.1.48/src
shasum -a 256 valmer-0.1.48/dist/valmer_connectors-0.1.48-py3-none-any.whl
```

To update it, build a wheel the same way from a newer Valmer release commit, replace this file,
update the `[tool.uv.sources]` path and the `valmer-connectors>=` floor in `pyproject.toml` to
that wheel's version, run `uv lock --upgrade-package valmer-connectors` and
`uv sync --reinstall-package valmer-connectors` (a rebuilt wheel can keep its version number),
and regenerate `requirements.txt` with the command in its header. Record the new commit and
SHA-256 here; `tests/test_vendored_valmer_wheel.py` checks that this file, `uv.lock` and the
wheel agree, and that the wheel requires exactly the project's mainsequence, MetaTables and
ms-markets specifiers.

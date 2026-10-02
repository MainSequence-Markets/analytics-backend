# Vendored Valmer wheel

`valmer_connectors-0.1.46-py3-none-any.whl` is an unmodified build of
`valmer-connectors` tag `v0.1.46` (commit `926dce6`), the first release migrated
to MainSequence SDK 9. Its metadata requires `mainsequence>=9.0.2,<10`,
`mainsequence-metatable>=0.1.6,<0.2` and `ms-markets>=2,<3`, matching this
project's pins.

Wheel SHA-256:
`6359a8ffc1885beb806f5fa5ac52dff1561922c126c27f1f65162d50cacb8894`.

To update it, build a wheel from a newer Valmer release tag, replace this file,
and update the `[tool.uv.sources]` path and the `valmer-connectors>=` floor in
`pyproject.toml` to that wheel's version.

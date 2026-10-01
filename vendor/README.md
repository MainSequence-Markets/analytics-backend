# Vendored Valmer wheel

`valmer_connectors-0.1.25-py3-none-any.whl` is built from upstream commit
`237a16b60e53c326710dfe4b7d285d3c2025ca47` (tag `v0.1.25`). The wheel metadata replaces the obsolete
`ms-markets==0.0.110` requirement with `ms-markets>=1.0.2,<2`, the first
MS Markets release line that declares MainSequence SDK 8 compatibility.

The wheel also carries one SDK-8 runtime compatibility patch in
`configure_valmer_discount_curves_cadence`: it replaces the removed private
`DiscountCurvesNode._required_storage_table()` lookup with the public
`DiscountCurvesStorage` class that the function already returns and configures.

Patched wheel SHA-256:
`db5a3ecd2597534d446ad731b71a97a7e4ba98561ea88daf9a5f3256c3b9edb0`.

Remove this wheel and restore the upstream source dependency when Valmer
publishes an SDK-8-compatible release.

## Pending replacement for SDK 9

The project now requires `mainsequence>=9.0.2,<10`, `mainsequence-metatable>=0.1.6,<0.2`
and `ms-markets[portfolios]>=2,<3`. This 0.1.25 wheel still requires `ms-markets<2`
and imports the retired `mainsequence.meta_tables`, so it cannot resolve or run
against those pins. Before `uv.lock` and `requirements.txt` are regenerated,
replace it with a wheel built from the released, SDK-9-migrated
`valmer-connectors`, and update the `[tool.uv.sources]` path and the
`valmer-connectors>=` floor in `pyproject.toml` to that wheel's version.

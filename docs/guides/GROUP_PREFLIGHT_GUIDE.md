# Check model groups before deployment

Which model takes over if a key loses access to its preferred model? Check
every [named group](MODEL_GROUPS_GUIDE.md) before deploying a changed policy.
Unlike a [runtime failover test](https://docs.litellm.ai/docs/proxy/reliability),
this check needs neither a running gateway nor an issued key.

![The two-provider group falls back to Kimi, then has no route under a Gemini-only policy.](../../assets/demo/group-preflight.gif)

## Reproduce the recording

From the repository root with Python 3.11 or newer:

```bash
python -m venv .venv
. .venv/bin/activate
python -m pip install -e ".[dev]"
python scripts/group_preflight_demo.py
```

The [recorder](../../scripts/group_preflight_demo.py) runs the CLI in a
temporary directory with synthetic settings, checks exit codes, prints the
transcript and regenerates the GIF. To try it by hand in a clean checkout:

```bash
(
  export NEXUS_MODEL_GROUPS='{"support":["gpt-6.3-astra","kimi-k3.1-pro"]}'
  export OPENAI_API_KEY=demo MOONSHOT_API_KEY=demo
  python -m api.group_preflight
  python -m api.group_preflight --models '["kimi-k3.1-pro"]' || echo "exit=$?"
  python -m api.group_preflight --models '["gemini-4-carbon"]' || echo "exit=$?"
)
```

```text
group:support READY primary=gpt-6.3-astra fallbacks=kimi-k3.1-pro
group:support DEGRADED primary=kimi-k3.1-pro fallbacks=- denied=1
exit=1
group:support NO_ROUTE primary=- fallbacks=- denied=2
exit=3
```

## Check a deployment

Install the package (`python -m pip install -e .` without the recorder).
Run from the gateway's working directory with its environment and `.env`.
Environment variables take precedence. All normal settings must validate,
including the master key in `virtual_keys` mode. Pass **only** the [virtual
key's](VIRTUAL_KEYS_GUIDE.md) `models` array, never a key or an API response.
Omit the flag or use `[]` for unrestricted access. Run once per policy.
The array may name [embedding models](EMBEDDINGS_API_GUIDE.md), which no group uses.

1. Set `NEXUS_MODEL_GROUPS` to a JSON object mapping names to one to four
   distinct IDs in the [built-in catalog](../../README.md#current-model-stack).
   Every member must exist even if the policy excludes it.
2. The key narrows the group without changing order. `denied` counts exclusions.
3. A model needs a nonblank `OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, `GOOGLE_API_KEY`
   or `MOONSHOT_API_KEY` for its provider. `missing` lists unconfigured providers.
   The first remaining model is `primary`; the rest are ordered `fallbacks`.
   A dash means none.

## Gate a rollout

Use the command directly in CI to require full redundancy. The worst group
determines the exit status; configuration errors stop the check before routing.

| Exit | Meaning | Action |
| --- | --- | --- |
| 0 | `READY`: every group retains all members across at least two providers. | Proceed to runtime checks. |
| 1 | `DEGRADED`: a member was removed or only one provider remains. | Inspect `missing` and `denied`; check whether reduced redundancy is intentional. |
| 2 | Invalid arguments, settings, IDs or no groups. | Check JSON, catalog and required settings. |
| 3 | `NO_ROUTE`: at least one group has no usable model. | Restore configuration or choose an approved group. |

For intentionally single-provider configurations, accept only 0 and 1:

```bash
python -m api.group_preflight --models '["kimi-k3.1-pro"]' || {
  code=$?
  if [ "$code" -ne 1 ]; then exit "$code"; fi
}
```

Rerun after edits. Don't widen permissions to silence a warning. Deploy or
restore settings and restart workers as described in the group guide.

**Limits:** A placeholder counts as configured. This check does not validate
credentials, open databases, write audit records or call providers. Live key
status, tenant restrictions, budgets, rate limits, capabilities and circuits
can still prevent dispatch. Group names and reachable IDs appear in output;
keep group names non-sensitive.

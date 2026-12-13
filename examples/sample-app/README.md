# Sample application: migrating by configuration only

Illustrative. `app.py` summarizes a support ticket with the OpenAI SDK. Its endpoint, key name, model and default headers come from a configuration file, the way most applications are written.

| File | What it points at |
|---|---|
| `config.direct.yaml` | A provider, directly |
| `config.router.yaml` | The local gateway, with the task and data-class headers |

The migration is the difference between the two files: a base URL, a key name, two default headers and `max_retries: 1`. The code doesn't change. `tests/test_migration.py` runs the same `app.py` against a stand-in provider and against the router and checks both answer, which is the batch 6 acceptance criterion (framework section 13).

To try it against the local gateway:

```bash
docker compose run --rm router router keys issue t-demo   # copy the key it prints
docker compose up -d
export ROUTER_API_KEY=<the key>
uv run python examples/sample-app/app.py examples/sample-app/config.router.yaml "The export button does nothing"
```

See [docs/migration.md](../../docs/migration.md) for what changes in responses and errors.

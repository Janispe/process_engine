# Process Engine

Generic process workflow engine for Frappe (DocTypes, DAG, task handlers,
optional Temporal backend).

Apps register their process definitions via hook:

```python
# in consumer_app/hooks.py
process_engine_runtimes = [
    "consumer_app.process_definitions.my_process.get_my_process_runtime",
]
```

## License

MIT

### Plugin selection and version lifecycle

Plugin selection belongs to the process type. Changing that selection can affect
running instances. Keep the required registrations available for their lifetime.
An explicitly configured validator, update hook, completion blocker, custom handler
or tag builder must be registered. A step with a handler key requires a handler
selected for that type or a built-in key. Only an empty key uses the task default.

Starting an instance requires an active version of its type within the inclusive
validity window. Replacing or expiring a version does not move or stop existing
instances. They still require the plugins of their current type.

### Automatic Python calculations

Local instances start as saved drafts. Use **Starten** or the existing
`dispatch_workflow_action` with action `start`. The server locks the draft,
checks the active user and write access, and records the starter. Saving a
status directly cannot start a process. Existing instances are never backfilled.

A version step can opt in with `automatisch = 1` (default off) for
`python_action` only. Register a `PythonActionTaskHandler` subclass on its
process type. Set `supports_background_execution = True`, declare inputs and
outputs with `declared_inputs(config)` and `declared_outputs(config)`, and
implement `calculate(inputs, config)`. For example, a checksum calculation
can declare a Data input and return a dictionary with a single Data output.
Supported scalar types are Data, Small Text, Long Text, Int, Float, Currency
and Check. All declared inputs must be present. The engine owns output fields,
checks the exact output keys and types, and saves completion atomically.

Calculations must be deterministic and repeatable. They receive detached data.
No database access, commits, identity changes, network calls or other side
effects are allowed. The active database connection is guarded during
calculation. Plugins are trusted application code and run in the worker
process without sandbox isolation. The engine alone releases successors.
Synchronous derive steps keep their existing lifecycle.

Run the Frappe scheduler and a default queue worker. After commit, ready steps
run under the starter's current permissions, even when another user released
the step. The KI-Agent role blocks start, execution and takeover. A five-minute
sweep recovers lost jobs, expired 15-minute claims and due retries. A job has
a five-minute timeout. Transient errors allow three attempts total, with two
and four minutes of backoff. A stale claim cannot publish results. Access
failures require human intervention. A user with write access can explicitly
retry a failed step or take it over with a reason. The task audit retains the
original and replacement actors, triggers, attempts and timestamps.

The worker and handler interface adapt the claim and recovery pattern from
[process_engine PR #2](https://github.com/Janispe/process_engine/pull/2),
commit `473def8373f52cd7b488630071e8b218c7830819`. This interface covers
calculations only. No external action handler is invoked or changed.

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

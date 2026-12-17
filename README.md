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

## Portable process definitions

On a development site, export a type and its versions into an installed
consumer app as a System Manager with read and export permission.

```sh
bench --site demo.local execute process_engine.process_engine.definitions.export.export_type \
  --kwargs '{"app":"demo","name1":"editorial","initial_version_key":"demo_editorial_v1"}'
```

Use simple identifiers (letters, digits, underscores and hyphens) and globally
unique version keys starting with the app name and an underscore. Review the
files before committing. The exporter leaves identical files alone and refuses
to overwrite different content. Move old files aside before regenerating them.
Keep the same optional initial key for a byte-identical round trip.

- `demo/process_definitions/editorial/type.json` holds the type, triggers and plugin selection.
- `demo/process_definitions/editorial/versions/demo_editorial_v1.json` holds the ordered
  steps, roles, deadlines, conditions, payload fields and explicit I/O.

Schema 1 stores JSON settings as objects. SHA-256 covers the UTF-8 encoding of
`{"definition": ..., "schema_version": 1}` with sorted object keys, compact
separators and unescaped Unicode. Array order matters. Source app, relative path
and the optional initial designation are file metadata. They are checked on
import and supplied again on export. Child identifiers, timestamps, instance
data and version lifecycle flags are excluded. An absent `automatisch` means
off. An enabled flag requires a compatible step schema.

Register a wrapper in the consumer app. Include the JSON files in its distribution.

```python
# demo/hooks.py
after_migrate = "demo.setup.load_definitions"

# demo/setup.py
def load_definitions():
    from process_engine.process_engine.definitions.loader import import_definitions

    import_definitions("demo")
```

After schema migration the loader checks the entire package before inserting
documents. All imported versions remain inactive, including an initial version.
Review and activate manually in Desk. Import never starts a process. A matching
site definition is left untouched. A changed or disabled site type defers its
versions. A conflicting version key preserves the local document. Other keys
can still be imported. Removing files never deletes site data. Inspect the
site's `logs/process_definitions.log` for conflicts and failures. Invalid packages
fail migration and roll back the whole import. Fix the source and retry.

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

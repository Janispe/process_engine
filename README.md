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

## Local dates and repeatable waits

For a step in a Prozess Instanz, keep `deadline_source` empty to count
`default_faelligkeit_tage` from creation. With `payload`, set
`deadline_reference` to a declared Date field (ISO YYYY-MM-DD). A missing
date leaves the deadline empty. With `predecessor`, use the step key of
a direct predecessor. It is optional for a single predecessor. The first
released completion of that predecessor fixes the start day. Other gates
still apply. Offsets count calendar days in the site timezone.

Use `wait_until` on the local backend to complete once on the due day.
An optional `wait_when` condition changes the behavior. For example,
`{"all":[{"field":"payload.amount","op":">=","value":100}]}` completes
as soon as the declared input reaches the threshold. Until then the due
date opens a review on the same task. Reschedule to override the date
without adding a graph edge. Cancellation ends scheduling and cancels the
ToDo. A cancelled required task continues to block successors and completion.

Checks run after commit under the starter's current write permission.
The five-minute scheduler recovers missed checks. A ToDo status change
cannot complete a wait. Use the instance actions with write permission to
reschedule or cancel it.

### Rechecking a terminal wait

Set `reopen_on_false: 1` on one local `wait_until` step with `wait_when`,
no outputs and no dependent steps. Register
`ProcessPluginRegistry.register_wait_checker(process_type, step_key, checker)`
in the runtime. The server-side `checker(doc)` must verify source identity,
permissions and current evidence on each call. Return a dictionary of typed
condition fields without the `payload.` prefix, or `None` for no evidence.

Lock source records first. In a trusted action, call `recheck_wait(doc)`
from `process_engine.process_engine.processes` before the normal instance
save. A true return value means the check was staged. The save reopens a
completed wait only on confirmed false in a running instance. Delayed callers
must supply `expected_generation` captured when the action originated.
Let validation errors roll back the transaction. Retry a database deadlock
at the transaction boundary with the original generation.

For this opt-in, dates prompt review only. Complete the wait through a
generation-bound delivery or server-side
`deadlines.wake(name, step_key, values, expected_generation=generation)`
using the generation captured at signal creation. Supply all condition
fields. Shared payload changes and unbound document events cannot complete it.

### Document events

On a process type, leave a trigger's `source_event` empty for a Desk button.
Otherwise select `after_insert`, `on_update`, `on_submit`, `on_cancel` or
`on_update_after_submit`. Frappe also calls `on_update` during insertion.
Use a stable key unique within the source DocType. The label remains required.
The worker reads the current committed document under the initiating user,
applies the template and input mapping, then evaluates `visibility_when`.
Only System Managers may add, change or remove automatic rules, toggle
their process type or activate a version of that type. Desk buttons remain
editable with normal type permissions. Review the destination audience before
copying source data into a process. The event requires source read access and the usual local instance permissions.

* `start` starts once per trigger key, source DocType and document name.
  Closing the instance does not release the key.
* `wake` selects the single active instance of this type for the source.
  Set `wait_step` to an unlocked, open `wait_until` step key. The event
  replaces the timer. If `wait_when` is set, the merged payload must satisfy
  it. A failed check leaves the payload unchanged.
* `follow_up` starts a new instance once, linking the only completed instance
  of `previous_type` for this source. The worker needs read access to it.

Missing or ambiguous matches do nothing. Local process actions and worker
jobs suppress event capture during their own writes. Events are queued
after commit. Queue delivery requires a running worker.

Each trigger delivery is stored in the internal Prozess Ereignis outbox in
the source transaction. Every five minutes the scheduler retries pending
deliveries, including those missed during a queue outage. Workers lock and
consume the entry in the same transaction as the process change. Replaying a
consumed ID has no effect. Worker failures are marked for investigation and
excluded from the sweep. A signal preserves condition inputs of other open
waits until their inputs change again, including checks queued before the signal.

### Repeated follow-ups

Register a pure occurrence identifier through the existing
`process_engine_runtimes` hook. For example, a server-controlled revision
ID changes only when a new revision is issued.

```python
from process_engine.process_engine.processes import ProcessPluginRegistry

def revision(doc, method):
    before = doc.get_doc_before_save()
    if before and doc.revision_id != before.revision_id:
        return doc.revision_id

def register():
    ProcessPluginRegistry.register_event_cause("revision_issued", revision)
```

Set `event_action=follow_up`, `previous_type` to the root process type,
`source_doctype` to the shared source, `source_event=on_update`, and
`event_cause_key=revision_issued` on the successor type. Use a single stable
trigger key. Leave the provider key empty for the original one-time behavior.
The root may use the same type and can be created independently.

Return a stable nonempty opaque string for a new occurrence or None.
Use trusted, immutable identifiers. Ordinary saves and persistent states
must not generate new IDs. Providers only identify the occurrence during
capture. They must have no side effects or workflow logic. Rules targeting
the same type and source share an occurrence namespace. Within one capture,
exactly one rule for an occurrence must match. Zero or multiple matches
consume the occurrence without a start, regardless of rule order.

The source transaction reserves a hash of the occurrence, source and target
and binds the only completed chain tip. An occurrence during an open step
is consumed immediately. The worker rechecks the rule, source, permissions
and chain under the initiating user. A delayed delivery cannot advance to
another predecessor. Completed receipts retain only a digest for deduplication.

### Events from related documents

For example, one inspection report may cover several devices. Configure
`source_doctype=Inspection Report`, `source_event=on_cancel`,
`event_source_key=inspected_devices` and `event_cause_key=report_cancelled`.
Configure `wake` with a wait step, `follow_up` with the root type, or both.
For a pair, use two distinct trigger keys on the same process type, with
identical producer DocType, event, source adapter and cause provider.
The adapter must return the same evidence for both rows. Only an eligible
open wait can wake. Only a fully closed chain can receive a successor.
The engine selects exactly one eligible action under lock. A delayed wake
cannot become a follow-up, or vice versa. Both actions share one receipt.
The following example assumes immutable report lines, unique server-issued
line identifiers, and a report that can be cancelled only once.

```python
from process_engine.process_engine.processes import EventSourceRef, ProcessPluginRegistry

def cancelled(report, method):
    if method == "on_cancel" and report.docstatus == 2:
        return "cancelled"

def devices(report, method, cause):
    for line in report.devices:
        yield EventSourceRef(name=line.device, evidence=line.name)

def verified(report, method, cause, ref, device):
    matches = [line for line in report.devices if line.name == ref.evidence]
    return (cancelled(report, method) == cause and len(matches) == 1
            and matches[0].device == ref.name == device.name and bool(device.requires_review))

def register():
    ProcessPluginRegistry.register_event_cause("report_cancelled", cancelled)
    ProcessPluginRegistry.register_event_source(
        "inspected_devices", trigger_doctype="Inspection Report", source_doctype="Device",
        resolve=devices, verify=verified, version="1",
    )
```

Register through `process_engine_runtimes`. Use stable callables and bump
the adapter version whenever the meaning of the proof or cause changes.
The trigger DocType is the event producer. The adapter's source DocType
is the existing process source and supplies `src` for mapping and conditions.
Enter source-relative paths directly in the Input Mapping JSON field.
The producer field picker is disabled for routed events.
No related-document mode is available for `start` or Desk buttons.

The cause is a stable nonempty string unique per occurrence on the producer.
For routed events, the cause provider and resolver both run at capture
and again in the worker. They must reproduce the occurrence and exact
target evidence from persisted data even when the producer timestamp is
unchanged. A provider relying solely on get_doc_before_save() is unsuitable.
Repeated follow-ups without an adapter retain their capture-only provider.
Each evidence string must identify one relationship unambiguously. Never
infer links from similarity. Both callbacks must be read-only and check
access to any intermediate documents they consult. Verification must
return exactly True for every proof for a target, both during capture
and after commit as the initiating user. Recheck the event, relationship
and business eligibility against authoritative data. If cancellation
removes a link, use independent durable evidence or decline the action.
The pre-save document alone cannot prove a link to a worker.

One target and process type receive at most one action for the same
producer and occurrence. Apart from the pair above, ambiguous rules,
ineligible targets and open successor chains consume their receipts.
Separate targets are evaluated independently. A queued job is bound to
the captured document revisions, rule, adapter version, payload and
specific wait generation or closed predecessor. Newer states require a
new occurrence. Opaque identifiers are held in the internal outbox until
consumption. Keep secrets and personal data out of identifiers.

Return False for a rejected proof. Raise an exception for a technical
outage. During capture, adapter outages are recorded in the error log.
An unavailable verifier marks the target receipt failed for investigation.
Without a verified snapshot there is no safe automatic replay. In the
worker a technical outage leaves the original verified binding pending
for the existing sweep. Denied access, changed evidence or a different
cause prevent the action permanently.

### Buttons on saved Desk forms

As System Manager, open **Prozess Typ → Trigger** on an active type with a
valid active version. Add a unique key, source DocType, button label and group.
Leave the event and template empty. Choose **Verhalten im Desk** and save.
Reload Desk to register a new source DocType. Save changes to the source before
using a button. Cancelled sources and cancelled instances are excluded.

* **Neu starten** confirms each independent start. If a response is lost,
  repeat the pending request in the same tab to recover the original result.
  If the source or rule has changed, check existing instances before discarding
  the saved request. Discarding sends no start. Click again for a fresh action.
* **Vorhandenen öffnen** opens the only readable open match, offers a choice
  for multiple matches and reports when none is available. It never creates.
* **Starten oder öffnen** also starts when there are no open matches and the
  user can start. An unreadable or uncertain match prevents a replacement.
  Saved drafts, In Bearbeitung and Abschlusspruefung count as open. Opening
  a draft leaves it unchanged. Existing instances keep their own version.
* **Auswählen** lists readable matches by instance number and status, including
  completed history for viewing. Pick one explicitly or confirm a permitted
  new start. No action reactivates an instance.
* An empty setting keeps the original new-document form and mapping behavior.

For example, configure a **Material request** using source **Note**, key
`request`, group **Requests** and **Neu starten**. In the active version
declare Data inputs `reference` and `subject`. Under **Input-Mapping bearbeiten**
choose **Pfad vom Objekt** and map them to `name` (Dokumentname) and `title`.
To show it only on a particular note, set **Sichtbar wenn** to
`{"all":[{"field":"doc.title","op":"==","value":"Materials"}]}`.
Save a Note titled Materials. Two separately confirmed starts create two requests.

For **Equipment inspection**, use another type with key `inspect`, the same
source and mappings, title condition Equipment and **Starten oder öffnen**.
A second click opens the first inspection. No form script is needed.
Only declared inputs are copied into the payload. Use readable stored fields,
Link paths or fixed values. Generated outputs and completion requirements stay
with their steps. Opening requires read access, starting also requires create
and write access and passes the normal engine checks.

# whatifd-phoenix

Arize Phoenix and OpenInference trace source for whatifd.

## Install

```bash
pip install whatifd-phoenix
pip install 'whatifd-phoenix[live]' pandas  # for the DataFrame example
```

The adapter accepts plain span records and leaves authentication, querying, and pagination to the supplied provider.

## Read a Phoenix export

```python
from phoenix.client import Client
from whatifd_phoenix import PhoenixTraceSource

client = Client(base_url="http://localhost:6006")


def spans_provider():
    frame = client.spans.get_spans_dataframe(project_identifier="default")
    if frame.index.name in ("context.span_id", "span_id") and frame.index.name not in frame.columns:
        frame = frame.reset_index()
    return frame.to_dict(orient="records")


def classify(spans):
    return "failure" if any(span.get("attributes.tag.failed") for span in spans) else "baseline"


source = PhoenixTraceSource(spans_provider=spans_provider, cohort_classifier=classify)
```

Keep trace and span identifiers and parent links in the export. Use a query and page size that include the root and all of its children. The adapter also accepts records returned by `client.spans.get_spans()` and normalized OpenInference records.

| Meaning | DataFrame columns | Nested SDK records |
|---|---|---|
| Identity | `context.trace_id`, `context.span_id` | `context` with `trace_id` and `span_id` |
| Tree and span kind | `parent_id`, `span_kind` | `parent_id`, `span_kind` |
| Replay content | `attributes.input.value`, `attributes.output.value` | `attributes` with `input.value` and `output.value` |

Input and output values are normalized to `input.value` and `output.value` and wrapped as `Sensitive[str]` before the classifier receives them. A present root `session.id` supplies the cluster key. A missing or ambiguous root, missing root content, duplicate span IDs, and orphaned or cyclic parent links mark a trace unusable. A record without a trace identity fails the snapshot because the adapter cannot attribute it to a trace.

For conflicting or unencodable span records, the classifier receives only the span’s identity and kind, a wrapped session ID when present, and explicit boolean failure flags.

See the [Phoenix client spans reference](https://arize-phoenix.readthedocs.io/projects/client/api/spans.html) for query parameters. The regression fixtures cover both exported shapes and exercise the DataFrame response with the optional Phoenix SDK.

## License

Apache-2.0.

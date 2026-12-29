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
from whatifd.adapters.protocols import TraceSourceError
from whatifd_phoenix import PhoenixTraceSource

client = Client(base_url="http://localhost:6006")
span_limit = 5_000


def spans_provider():
    frame = client.spans.get_spans_dataframe(project_identifier="default", limit=span_limit + 1)
    if frame is None:
        return
    if len(frame) > span_limit:
        raise TraceSourceError(TraceSourceError.Reason.SPAN_LIMIT)
    index_name = frame.index.name
    for index, row in frame.iterrows():
        record = row.to_dict()
        if index_name in ("context.span_id", "span_id"):
            record.setdefault(index_name, index)
        yield record


def classify(spans):
    failed = any(
        span.get(key) is True for span in spans for key in ("tag.failed", "attributes.tag.failed")
    )
    return "failure" if failed else "baseline"


source = PhoenixTraceSource(
    spans_provider=spans_provider, cohort_classifier=classify, max_source_spans=span_limit
)
```

Keep trace and span identifiers and parent links in the export. Use a query and page size that include the root and all of its children. Limit the query in the client as shown because the SDK allocates the DataFrame before the adapter sees it. The adapter also accepts records returned by `client.spans.get_spans()` and normalized OpenInference records.

| Meaning | DataFrame columns | Nested SDK records |
|---|---|---|
| Identity | `context.trace_id`, `context.span_id` | `context` with `trace_id` and `span_id` |
| Tree and span kind | `parent_id`, `span_kind` | `parent_id`, `span_kind` |
| Replay content | `attributes.input.value`, `attributes.output.value` | `attributes` with `input.value` and `output.value` |

Input and output values are normalized to `input.value` and `output.value` and wrapped as `Sensitive[str]` before the classifier receives them. A present root `session.id` supplies the cluster key. A missing or ambiguous root, missing root content, duplicate span IDs, and orphaned or cyclic parent links mark a trace unusable. A record without a trace identity fails the snapshot because the adapter cannot attribute it to a trace.

The adapter normalizes `tag.failed` in flat records and nested attributes, including the `attributes.tag.failed` DataFrame column. It accepts booleans and the strings `"true"` and `"false"` regardless of case or surrounding whitespace. Missing, null and floating-point NaN placeholders supply no flag. Numbers, other strings and contradictory aliases on one span invalidate the snapshot before replay. The default CLI classifier assigns a trace to the failure cohort if any span explicitly reports true.

For conflicting or unencodable span records, the classifier receives only the span’s identity and kind, a wrapped session ID when present, normalized tags and explicit boolean failure flags.

See the [Phoenix client spans reference](https://arize-phoenix.readthedocs.io/projects/client/api/spans.html) for query parameters. The regression fixtures cover both exported shapes and exercise the DataFrame response with the optional Phoenix SDK.

## Selection tags

The CLI filter `tag:retail` matches the exact, case-sensitive label `retail` on the root span. Each of these records supplies the same selection metadata.

```json
[
  {"tags": ["retail"]},
  {"attributes.tags": ["retail"]},
  {"attributes": {"tags": ["retail"]}}
]
```

The adapter accepts lists and tuples of nonempty strings without surrounding whitespace. It sorts and deduplicates the labels as `RawTrace.metadata["tags"]`. An empty list, an absent value, null or a floating-point NaN supplies no tags. Only the root determines selection. Child tags cannot add the trace to a cohort, and `tag.failed` controls cohort classification separately.

Malformed tag collections or conflicting aliases make the snapshot Inconclusive. A tag filter also requires an identifiable root. Unfiltered runs retain missing or ambiguous roots as unusable traces. When a unique root lacks replayable content, its tags still count for selection and missing-outcome accounting.

## License

Apache-2.0.

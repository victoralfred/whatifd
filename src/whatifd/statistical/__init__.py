"""`whatifd.statistical` — Phase E statistical layer.

Houses the real bootstrap implementation and (in later sub-phases)
Holm correction + observed-MDE power warnings. v0.1 / v0.2 baseline
ships an empirical-percentile shortcut in `whatifd.pipeline`; this
module's `paired_percentile_bootstrap` is the doctrinally-correct
replacement.

Phase E.1 (this module's first delivery): bootstrap algorithm +
property tests. The pipeline-side disclosure flip and the
walkthrough-fixture regeneration are deferred to Phase E.2 — that
PR's focus IS the regeneration churn, kept separate so the
algorithm review and the documentation churn are independently
reviewable.

## Wire-boundary pattern (read this before calling)

`BootstrapResult` carries plain Python `float` values for `median`,
`ci_lower`, and `ci_upper`. The wire-canonical view of those
quantities is `DecimalString` (cardinal #4 determinism — only the
wire shape is byte-stable across platforms; in-memory floats are
not). Callers wiring this into `whatifd.types.cohort.CohortResult`
or `whatifd.report.models_v01.ReportV01` MUST format the float to
`DecimalString` at the boundary, e.g.:

```python
from whatifd.statistical import paired_percentile_bootstrap, decision_decimal

result = paired_percentile_bootstrap(deltas, seed=42)
median = decision_decimal(result.median)
ci_lower = decision_decimal(result.ci_lower)
ci_upper = decision_decimal(result.ci_upper)
```

`decision_decimal` preserves the value used by policy. Use
`to_decimal_string` for fixed-precision display only.
"""

from whatifd.statistical.bootstrap import (
    BootstrapResult,
    paired_percentile_bootstrap,
)
from whatifd.statistical.wire_boundary import decision_decimal, to_decimal_string
from whatifd.types.primitives import DecimalString

# Phase E.2 statistical-layer constants. Single source of truth for
# every bootstrap parameter that crosses the cardinal #10
# disclosure boundary. `whatifd.pipeline` imports these to drive
# the bootstrap call; `whatifd.cli` imports the same constants to
# populate `MethodologyDisclosure.bootstrap.{seed, resamples,
# ci_level}`. Living in `whatifd.statistical` (not pipeline) so
# `whatifd.cli` can import them at module-level without dragging
# the pipeline → adapters import graph into the core load path.
BOOTSTRAP_SEED = 4_872_109
BOOTSTRAP_RESAMPLES = 2000
BOOTSTRAP_CI_LEVEL = 0.95
# Pre-formatted wire-shape view of `BOOTSTRAP_CI_LEVEL`. Provided as
# a constant (rather than a `DecimalString(f"{BOOTSTRAP_CI_LEVEL:.3f}")`
# expression at each call site) so the format spec lives in exactly
# one place. A future change to ci_level's display precision updates
# both the disclosure surface and any docs example at once.
BOOTSTRAP_CI_LEVEL_DECIMAL = DecimalString(f"{BOOTSTRAP_CI_LEVEL:.3f}")

__all__ = [
    "BOOTSTRAP_CI_LEVEL",
    "BOOTSTRAP_CI_LEVEL_DECIMAL",
    "BOOTSTRAP_RESAMPLES",
    "BOOTSTRAP_SEED",
    "BootstrapResult",
    "decision_decimal",
    "paired_percentile_bootstrap",
    "to_decimal_string",
]

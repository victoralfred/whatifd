# whatifd for GitLab CI/CD

A GitLab **CI/CD Catalog component** that runs `whatifd fork` in a pipeline,
verifies the report bundle, gates on the accepted verdict, and can post
a verdict note on the merge request.

Canonical source: `integrations/gitlab/templates/whatifd-fork.yml` in the
whatifd monorepo. **Publication** lives in a dedicated GitLab project (a
catalog resource) — see "Publishing" below; that part is owner-only (this repo
can't create GitLab projects).

## Usage (consumer `.gitlab-ci.yml`)

```yaml
include:
  - component: $CI_SERVER_FQDN/<group>/whatifd-gitlab/whatifd-fork@1
    inputs:
      config: whatifd.config.yaml
      pip-install: "whatifd whatifd-langfuse"   # + the adapter you use

# Provide adapter credentials and any note token through protected, masked CI variables.
```

Use a whatifd build that includes `whatifd verify-bundle` and returns
`bundle_dir` from `fork --print-paths`. Pin that version and its adapters in
`pip-install` before using the component as a required check.

### Inputs

| Input | Default | Purpose |
|---|---|---|
| `stage` | `test` | Pipeline stage to run in. |
| `image` | `python:3.12-slim` | Image (Python 3.11+). |
| `config` | `whatifd.config.yaml` | whatifd config path. |
| `pip-install` | `whatifd` | Space-separated install spec; add your adapter, e.g. `whatifd whatifd-datadog[live]`. |
| `fail-on-dont-ship` | `true` | Fail the job on Don't-Ship/Inconclusive (exit 1/2). |
| `comment-on-mr` | `true` | Post a verified verdict and evaluated revision when a trusted MR job has `GITLAB_TOKEN`. |

### Behavior

- The CLI exit, reported verdict, and bundle must agree. Missing or invalid
  bundles yield Inconclusive and exit 2 with gating enabled. Verified
  outcomes use exits 0 for Ship, 1 for Don't Ship, and 2 for Inconclusive.
- The job uploads only `.whatifd-gitlab/$CI_JOB_ID/verdict.json`, with the
  verdict, exit code, and bundle verification result. Full report bundles
  stay in the evaluation job. Use a separate, access-controlled retention
  step if your evaluation policy requires keeping them.
- MR notes contain the verified verdict and evaluated revision. The component
  uses the `<!-- whatifd-fork -->` marker to update its rolling note on reruns.

### Tokens for MR notes

Use a protected, masked `GITLAB_TOKEN` with Notes API write permission.
GitLab's standard job token allows reading MR notes. Posting and updating
notes requires a write-capable token. Without one, the job still verifies
the bundle and reports the verdict. Run credentialed evaluations only in
trusted pipelines with trusted configuration and runners.
[GitLab job token permissions](https://docs.gitlab.com/ci/jobs/ci_job_token/#job-token-access)

The component uses Python's standard library for JSON and note publication.

## Publishing (owner-only)

GitLab CI/CD Catalog components must live in their own project marked as a
catalog resource:

1. Create a GitLab project `<group>/whatifd-gitlab` (public, or internal per
   your org).
2. Add `templates/whatifd-fork.yml` (copy from this monorepo path) + a README
   at the project root. The component path becomes
   `whatifd-fork` (file `templates/whatifd-fork.yml`).
3. In the project: **Settings → General → Visibility → CI/CD Catalog project**
   — enable "CI/CD Catalog resource".
4. Release the bundle-aware whatifd package before publishing the component.
   Create a component release (tag `v1.0.0` + a release via the `release:` keyword or the
   UI). Publishing a release lists/updates the component in the Catalog at the
   version + the `@1` major alias.
5. Consumers then `include: component: $CI_SERVER_FQDN/<group>/whatifd-gitlab/whatifd-fork@1`.

Keep `templates/whatifd-fork.yml` in sync with the monorepo source on each
release (manual copy, or a mirror job analogous to the GitHub
`sync-action.yml`).

## Status

| Surface | State |
|---|---|
| Component template (verify, gate, and verdict artifact) | Implemented |
| MR note with a configured `GITLAB_TOKEN` | Implemented |
| Catalog project + publication | ❌ owner-only (steps above) |

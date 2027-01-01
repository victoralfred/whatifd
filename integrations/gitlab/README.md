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
| `image` | `python:3.12-slim` | Image (Python 3.11.5+). |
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

1. Create the GitLab project `<group>/whatifd-gitlab` with a project description. Copy this README, `.gitlab-ci.yml`, and `templates/whatifd-fork.yml` to the project root, preserving the `templates/` path.
2. Enable **CI/CD Catalog resource** in **Settings → General → Visibility**.
3. For the matching release, wait until all five Python packages are available on PyPI, then push the component tag `v0.3.1` to the Catalog project. The tag pipeline installs all five packages at the tagged version, checks their requirements, and verifies a demo bundle before creating the Catalog release.
4. Smoke-test a consumer pipeline. Include `$CI_SERVER_FQDN/<group>/whatifd-gitlab/whatifd-fork@0.3.1` and give its `pip-install` input `whatifd==0.3.1` plus the required adapter at the same version.

Keep the template and release pipeline in sync with this directory for each release.

## Status

| Surface | State |
|---|---|
| Component template (verify, gate, and verdict artifact) | Implemented |
| MR note with a configured `GITLAB_TOKEN` | Implemented |
| Catalog project + publication | ❌ owner-only (steps above) |

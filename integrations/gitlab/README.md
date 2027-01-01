# whatifd for GitLab CI/CD

A GitLab **CI/CD Catalog component** that runs `whatifd fork` in a pipeline,
verifies the report bundle, gates on the accepted verdict, and can post
a verdict note on the merge request.

The template in this directory is the source for the published component. See the [GitLab Catalog project](https://gitlab.com/explore/catalog/victoralfred32/whatifd-gitlab).

## Usage (consumer `.gitlab-ci.yml`)

```yaml
include:
  - component: $CI_SERVER_FQDN/victoralfred32/whatifd-gitlab/whatifd-fork@v0.3.2rc1
    inputs:
      config: whatifd.config.yaml
      pip-install: "whatifd==0.3.2rc1 whatifd-langfuse==0.3.2rc1"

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
| `pip-install` | `whatifd==0.3.2rc1` | Space-separated requirements. Pin adapters to the same release. |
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

## Publishing

Sync this README, `.gitlab-ci.yml`, and `templates/whatifd-fork.yml` to
the [Catalog project](https://gitlab.com/victoralfred32/whatifd-gitlab),
preserving the template path and the project's existing security jobs.
Once all five Python packages are available on PyPI, tag that commit
`v0.3.2rc1`. The tag pipeline installs and checks the published packages,
verifies a demo bundle, and creates the Catalog release. Then smoke-test
the published component in a consumer merge request.

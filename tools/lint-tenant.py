#!/usr/bin/env python3
"""Lint the tenant config for the rules the stackhpc forks rely on.

Checks, all from git (no Zuul API):

- every stackhpc/X fork is shadowed by its openstack/X entry
- every github project skips branch protection checks and lists
  include-branches (protection checks exhausted the GitHub App's GraphQL
  rate limit)
- upstream release branch lists track the current branch names
  (stable/<release> is renamed to unmaintained/<release>)
- forks whose upstream imports jobs carry every release the forks use
- no job, project-template or nodeset is defined in two projects without
  shadowing (Zuul config errors)
- every entry in zuul.d/fork-overrides.yaml is a job the fork requests on
  that branch (otherwise the entry adds a job)
"""

import argparse
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import yaml  # noqa: E402

from forkci import layout as layout_mod  # noqa: E402
from forkci import repos as repos_mod  # noqa: E402
from forkci import tenant as tenant_mod  # noqa: E402

OVERRIDES = os.path.join(tenant_mod.REPO_ROOT, "zuul.d/fork-overrides.yaml")
RELEASE_BRANCH = re.compile(r"(stable|unmaintained)/(\d{4}\.\d)")


def check_shadow(tenant, forks):
    for fork, upstream in sorted(forks.items()):
        if fork not in tenant.get(upstream).shadow:
            yield f"{upstream} does not shadow {fork}"


def check_github(tenant):
    for p in tenant.projects:
        if p.connection != "github":
            continue
        unprotected = p.exclude_unprotected_branches
        if unprotected is None:
            unprotected = tenant.exclude_unprotected_branches
        if unprotected:
            yield (f"{p.name}: set exclude-unprotected-branches: false "
                   "(branch protection checks use the GraphQL API)")
        if p.include_branches is None:
            yield f"{p.name}: no include-branches"


def check_release_branches(tenant, repos, releases):
    for p in tenant.projects:
        if p.connection != "opendev" or not p.include_branches:
            continue
        listed = [b for b in p.include_branches if RELEASE_BRANCH.fullmatch(b)]
        if not listed:
            continue
        heads = repos.heads(tenant.url(p))
        if not any(RELEASE_BRANCH.fullmatch(h) for h in heads):
            # Branchless (e.g. tempest plugins) sharing the release list.
            continue
        for b in listed:
            if b not in heads:
                yield f"{p.name}: include-branches lists {b}, which does not exist"
        for release in releases:
            for b in (f"stable/{release}", f"unmaintained/{release}"):
                if b in heads and b not in p.include_branches:
                    yield f"{p.name}: include-branches is missing {b}"


def check_shadowed_imports(tenant, forks, layout, releases):
    for fork, upstream in sorted(forks.items()):
        if "job" not in tenant.get(upstream).include:
            continue
        loaded = set(layout.branches.get(fork, []))
        for release in releases:
            if f"stackhpc/{release}" not in loaded:
                yield (f"{fork}: {upstream} imports jobs that {fork} "
                       f"shadows, but stackhpc/{release} is not loaded")


def check_overrides(layout, path):
    if not os.path.exists(path):
        return
    with open(path) as f:
        docs = yaml.safe_load(f) or []
    for doc in docs:
        project = doc["project"]
        for pipeline in layout_mod.PIPELINES:
            for entry in (project.get(pipeline) or {}).get("jobs") or []:
                job = next(iter(entry))
                branch = entry[job]["branches"].strip("^$").replace("\\", "")
                if job not in layout.requested(project["name"], branch,
                                               pipeline):
                    yield (f"{path}: {project['name']} {pipeline} {job} on "
                           f"{branch} is not requested by the fork, so the "
                           "entry would add it")


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--tenant-config", default=tenant_mod.TENANT_CONFIG)
    parser.add_argument("--overrides", default=OVERRIDES)
    parser.add_argument("--workdir",
                        help="Reuse this directory for git clones")
    args = parser.parse_args()

    tenant = tenant_mod.load_tenant(args.tenant_config)
    forks = tenant_mod.forks(tenant)
    repos = repos_mod.Repos(args.workdir)
    layout = layout_mod.Layout(tenant, repos).load()
    releases = sorted({b.split("/", 1)[1]
                       for f in forks for b in layout.branches.get(f, [])
                       if re.fullmatch(r"stackhpc/\d{4}\.\d", b)})

    problems = []
    problems += check_shadow(tenant, forks)
    problems += check_github(tenant)
    problems += check_release_branches(tenant, repos, releases)
    problems += check_shadowed_imports(tenant, forks, layout, releases)
    problems += layout.errors
    problems += check_overrides(layout, args.overrides)

    for p in problems:
        print(f"ERROR: {p}")
    print(f"{len(problems)} problem(s); forks: {len(forks)}, "
          f"releases: {', '.join(releases)}")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())

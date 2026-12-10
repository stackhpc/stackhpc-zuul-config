"""Rebuild the parts of a Zuul layout that decide which jobs run.

References are to Zuul 14.2.0:
- branch matchers: change_matcher.BranchMatcher / ImpliedBranchMatcher
- job matchers: model.Job.getBranchMatcher
- template/project matchers: model.ProjectConfig.getBranchMatcher
- shadowing: model.Layout.addJob
- variant collection: model.Layout.collectJobs / _collectJobVariants
"""

import dataclasses
import re

from forkci import repos as repos_mod
from forkci.tenant import REPO_ROOT

PIPELINES = ("check", "gate")
# Files in the config repo that the model leaves out (the generated
# overrides must not influence what forks request natively).
GENERATED = ("zuul.d/fork-overrides.yaml",)


class NoMatch(Exception):
    pass


@dataclasses.dataclass(frozen=True)
class Regex:
    pattern: str
    negate: bool = False
    exact: bool = False  # implied matchers compare names exactly

    def matches(self, branch):
        if self.exact:
            hit = self.pattern == branch
        else:
            try:
                hit = re.match(self.pattern, branch) is not None
            except re.error:
                hit = self.pattern == branch
        return hit != self.negate


def explicit_matcher(value):
    if value is None:
        return None
    result = []
    for v in value if isinstance(value, list) else [value]:
        if isinstance(v, dict):
            result.append(Regex(v["regex"], v.get("negate", False)))
        else:
            result.append(Regex(str(v)))
    return tuple(result)


def matches(matcher, branch):
    return matcher is None or any(m.matches(branch) for m in matcher)


@dataclasses.dataclass
class SourceContext:
    project: str
    branch: str
    path: str
    trusted: bool
    single_branch: bool
    tpc_implied: object  # tenant implied-branch-matchers option
    pragma_implied: object = None  # pragma implied-branch-matchers
    pragma_branches: tuple = None  # pragma implied-branches

    def implied(self):
        """Implied matcher for a job or template, or None."""
        if self.pragma_branches is not None:
            implied = self.pragma_branches
        else:
            implied = (Regex(self.branch, exact=True),)
        use = self.pragma_implied
        if use is None:
            use = self.tpc_implied
        if use is True:
            return implied
        if use is False or self.trusted or self.single_branch:
            return None
        return implied


@dataclasses.dataclass
class Variant:
    name: str
    ctx: SourceContext
    matcher: tuple
    parent: object  # str, None (base job), or DEFAULT
    override: str
    job_vars: dict = dataclasses.field(default_factory=dict)


DEFAULT_PARENT = object()


@dataclasses.dataclass
class PipelineEntry:
    job: str
    matcher: tuple  # explicit branches only
    override: str


@dataclasses.dataclass
class ProjectConfig:
    """A project stanza or project template variant."""
    name: str
    ctx: SourceContext
    matcher: tuple
    templates: tuple
    pipelines: dict  # pipeline -> [PipelineEntry]


class Layout:
    def __init__(self, tenant, repos=None, local_config_repo=REPO_ROOT,
                 skip_generated=True):
        self.tenant = tenant
        self.repos = repos or repos_mod.Repos()
        self.local_config_repo = local_config_repo
        self.skip_generated = skip_generated
        self.branches = {}  # project -> [loaded branches]
        self.jobs = {}  # name -> [Variant], winners after shadowing
        self.templates = {}  # name -> [ProjectConfig]
        self.projects = []  # [ProjectConfig] for project stanzas
        self.errors = []  # model-level config errors
        self._job_defs = {}  # name -> {project: [Variant]}
        self._template_defs = {}  # name -> {project: [ProjectConfig]}
        self._nodeset_defs = {}  # name -> {project}

    # Loading ----------------------------------------------------------

    def _includes_branch(self, tpc, branch):
        if tpc.include_branches is not None:
            return any(re.fullmatch(r, branch) for r in tpc.include_branches)
        if tpc.exclude_branches is not None:
            return not any(re.fullmatch(r, branch)
                           for r in tpc.exclude_branches)
        return True

    def load(self):
        work = []
        for tpc in self.tenant.projects:
            if not tpc.loads_config:
                continue
            if tpc.trusted:
                self.branches[tpc.name] = ["master"]
                continue
            url = self.tenant.url(tpc)
            branches = sorted(b for b in self.repos.heads(url)
                              if self._includes_branch(tpc, b))
            self.branches[tpc.name] = branches
            work.extend((url, b) for b in branches)
        checkouts = self.repos.fetch(work)
        for tpc in self.tenant.projects:
            if not tpc.loads_config:
                continue
            branches = self.branches[tpc.name]
            for branch in branches:
                if tpc.trusted:
                    root = self.local_config_repo
                else:
                    root = checkouts[(self.tenant.url(tpc), branch)]
                for path, docs in repos_mod.config_files(root):
                    if tpc.trusted and self.skip_generated and \
                            path in GENERATED:
                        continue
                    ctx = SourceContext(
                        project=tpc.name, branch=branch, path=path,
                        trusted=tpc.trusted,
                        single_branch=len(branches) == 1,
                        tpc_implied=tpc.implied_branch_matchers)
                    self._load_file(tpc, ctx, docs)
        self._resolve_shadowing()
        return self

    def _load_file(self, tpc, ctx, docs):
        for doc in docs:
            if not isinstance(doc, dict):
                continue
            if "pragma" in doc:
                pragma = doc["pragma"] or {}
                if "implied-branch-matchers" in pragma:
                    ctx.pragma_implied = pragma["implied-branch-matchers"]
                if "implied-branches" in pragma:
                    ctx.pragma_branches = explicit_matcher(
                        pragma["implied-branches"])
            elif "job" in doc and "job" in tpc.include:
                self._add_job(ctx, doc["job"])
            elif "nodeset" in doc and "nodeset" in tpc.include:
                self._nodeset_defs.setdefault(
                    doc["nodeset"]["name"], set()).add(ctx.project)
            elif "project-template" in doc and \
                    "project-template" in tpc.include:
                self._add_project(ctx, doc["project-template"], True)
            elif "project" in doc and "project" in tpc.include:
                self._add_project(ctx, doc["project"], False)

    def _add_job(self, ctx, conf):
        if "branches" in conf:
            matcher = explicit_matcher(conf["branches"])
        else:
            matcher = ctx.implied()
        parent = conf["parent"] if "parent" in conf else DEFAULT_PARENT
        variant = Variant(conf["name"], ctx, matcher, parent,
                          conf.get("override-checkout"),
                          conf.get("vars") or {})
        self._job_defs.setdefault(conf["name"], {}).setdefault(
            ctx.project, []).append(variant)

    def _add_project(self, ctx, conf, is_template):
        pipelines = {}
        for pipeline in PIPELINES:
            entries = []
            for entry in (conf.get(pipeline) or {}).get("jobs") or []:
                if isinstance(entry, str):
                    name, attrs = entry, {}
                else:
                    name = next(iter(entry))
                    attrs = entry[name] or {}
                entries.append(PipelineEntry(
                    name, explicit_matcher(attrs.get("branches")),
                    attrs.get("override-checkout")))
            pipelines[pipeline] = entries
        if "branches" in conf:
            matcher = explicit_matcher(conf["branches"])
        elif is_template or ctx.trusted:
            matcher = ctx.implied() if is_template else None
        else:
            # A project's own stanza always matches its source branch
            # (ProjectConfig.getBranchMatcher, same_project).
            matcher = (Regex(ctx.branch, exact=True),)
        name = conf.get("name") or ctx.project
        pc = ProjectConfig(name, ctx, matcher,
                           tuple(conf.get("templates") or ()), pipelines)
        if is_template:
            self._template_defs.setdefault(name, {}).setdefault(
                ctx.project, []).append(pc)
        else:
            self.projects.append(pc)

    def _resolve_shadowing(self):
        shadow = {p.name: set(p.shadow) for p in self.tenant.projects}
        for name, by_project in self._job_defs.items():
            projects = list(by_project)
            if len(projects) > 1:
                # Drop a project's definitions when it shadows another
                # project that also defines the job (Layout.addJob).
                kept = [p for p in projects
                        if not shadow.get(p, set()) & set(projects)]
                if len(kept) > 1:
                    self.errors.append(
                        f"job {name} defined in {', '.join(kept)} "
                        "without shadow")
                projects = kept[:1] or projects[:1]
            self.jobs[name] = [v for p in projects for v in by_project[p]]
        for name, by_project in self._template_defs.items():
            projects = list(by_project)
            if len(projects) > 1:
                self.errors.append(
                    f"project-template {name} defined in "
                    f"{', '.join(projects)}")
            self.templates[name] = by_project[projects[0]]
        for name, projects in self._nodeset_defs.items():
            if len(projects) > 1:
                self.errors.append(
                    f"nodeset {name} defined in {', '.join(sorted(projects))}")

    # Queries ----------------------------------------------------------

    def _project_matches(self, pc, project):
        name = pc.name
        if name.startswith("^"):
            return re.match(name, project) is not None
        return name == project or name.split("/")[-1] == project

    def requested(self, project, branch, pipeline):
        """Return {job: [PipelineEntry]} a change on branch requests."""
        result = {}
        for pc in self.projects:
            if not self._project_matches(pc, project) or \
                    not matches(pc.matcher, branch):
                continue
            sources = [pc]
            for t in pc.templates:
                for tv in self.templates.get(t, []):
                    if matches(tv.matcher, branch):
                        sources.append(tv)
            for src in sources:
                for entry in src.pipelines.get(pipeline, []):
                    if matches(entry.matcher, branch):
                        result.setdefault(entry.job, []).append(entry)
        return result

    def runs(self, job, branch, entries=(), override=None):
        """Whether a job would freeze for a change on branch.

        Returns (True, "") or (False, reason).  override sets
        override-checkout as if from the project pipeline entry.
        """
        try:
            self.chain(job, branch, entries, override)
        except NoMatch as e:
            return False, str(e)
        return True, ""

    def chain(self, job, branch, entries=(), override=None):
        """Return the job variants that match on branch, parents included.

        Raises NoMatch if the job would not freeze; see runs().
        """
        overrides = {}
        if override:
            overrides[None] = override
        for e in entries:
            if e.override:
                overrides[None] = e.override
        found = []
        self._collect(job, branch, overrides, [], set(), found)
        return found

    def _collect(self, name, branch, overrides, stack, seen, found):
        if name in seen:
            return
        seen.add(name)
        variants = self.jobs.get(name)
        if not variants:
            raise NoMatch(f"{name} not defined in the tenant")
        project = variants[0].ctx.project
        override = overrides.get(project, overrides.get(None))
        if override not in self.branches.get(project, []):
            override = None
        matched = [v for v in variants
                   if matches(v.matcher, override or branch)]
        if not matched:
            raise NoMatch(f"{name} has no variant matching "
                          f"{override or branch}")
        found.extend(matched)
        for v in matched:
            local = dict(overrides)
            if v.override:
                local[None] = v.override
            if v.parent is DEFAULT_PARENT:
                parent = None if name == "base" else "base"
            else:
                parent = v.parent
            if parent and parent not in stack:
                self._collect(parent, branch, local, stack + [name], seen,
                              found)

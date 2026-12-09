"""Parse the tenant config and the Zuul connections from group_vars."""

import dataclasses
import os

import yaml

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))))
GROUP_VARS = os.path.join(REPO_ROOT, "ansible/inventory/group_vars/all")
TENANT_CONFIG = os.path.join(GROUP_VARS, "zuul-operator-tenant-config")
ZUUL_CONFIG = os.path.join(GROUP_VARS, "zuul")

# Config classes untrusted projects load by default (configloader
# TenantParser.job_classes in Zuul 14.2.0).
UNTRUSTED_DEFAULT_INCLUDE = frozenset([
    "job", "nodeset", "secret", "project", "project-template",
    "semaphore", "queue", "image", "flavor", "label", "section",
    "provider",
])
CONFIG_CLASSES = frozenset(["job", "project", "project-template"])


@dataclasses.dataclass
class TenantProject:
    name: str
    connection: str
    trusted: bool
    include: frozenset
    shadow: tuple = ()
    include_branches: tuple = None
    exclude_branches: tuple = None
    exclude_unprotected_branches: bool = None
    implied_branch_matchers: bool = None

    @property
    def loads_config(self):
        return bool(self.include & CONFIG_CLASSES)


@dataclasses.dataclass
class Tenant:
    name: str
    exclude_unprotected_branches: bool
    projects: list  # TenantProject, in tenant config order
    connections: dict  # name -> clone URL prefix

    def get(self, name):
        for p in self.projects:
            if p.name == name:
                return p
        return None

    def url(self, project):
        return f"{self.connections[project.connection]}/{project.name}"


def _as_list(value):
    if value is None:
        return []
    return value if isinstance(value, list) else [value]


def load_connections(path=ZUUL_CONFIG):
    with open(path) as f:
        cr = yaml.safe_load(yaml.safe_load(f)["zuul_operator_cr"])
    urls = {}
    for name, conn in cr["spec"]["connections"].items():
        if conn["driver"] == "github":
            urls[name] = f"https://{conn.get('server', 'github.com')}"
        elif conn["driver"] == "git":
            urls[name] = conn["baseurl"].rstrip("/")
    return urls


def _projects(entries, connection, trusted, default_include):
    for entry in entries:
        if isinstance(entry, dict) and "projects" in entry:
            include = default_include
            if entry.get("include") is not None:
                include = frozenset(_as_list(entry["include"]))
            include -= frozenset(_as_list(entry.get("exclude")))
            yield from _projects(entry["projects"], connection, trusted,
                                 include)
            continue
        if isinstance(entry, str):
            name, opts = entry, {}
        else:
            name = next(iter(entry))
            opts = entry[name] or {}
        include = default_include
        if opts.get("include") is not None:
            include = frozenset(_as_list(opts["include"]))
        include -= frozenset(_as_list(opts.get("exclude")))
        ib = opts.get("include-branches")
        eb = opts.get("exclude-branches")
        yield TenantProject(
            name=name, connection=connection, trusted=trusted,
            include=include,
            shadow=tuple(_as_list(opts.get("shadow"))),
            include_branches=tuple(_as_list(ib)) if ib is not None else None,
            exclude_branches=tuple(_as_list(eb)) if eb is not None else None,
            exclude_unprotected_branches=opts.get(
                "exclude-unprotected-branches"),
            implied_branch_matchers=opts.get("implied-branch-matchers"),
        )


def load_tenant(path=TENANT_CONFIG, name="stackhpc"):
    with open(path) as f:
        config = yaml.safe_load(f)["zuul_operator_tenant_config"]
    conf = next(i["tenant"] for i in config
                if "tenant" in i and i["tenant"]["name"] == name)
    projects = []
    for connection, source in conf["source"].items():
        projects.extend(_projects(source.get("config-projects", []),
                                  connection, True, CONFIG_CLASSES))
        projects.extend(_projects(source.get("untrusted-projects", []),
                                  connection, False,
                                  UNTRUSTED_DEFAULT_INCLUDE))
    return Tenant(
        name=name,
        exclude_unprotected_branches=conf.get(
            "exclude-unprotected-branches", False),
        projects=projects,
        connections=load_connections(),
    )


def forks(tenant):
    """Return {fork project: upstream project} for stackhpc/X of openstack/X."""
    names = {p.name for p in tenant.projects}
    result = {}
    for p in tenant.projects:
        if p.connection != "github" or not p.name.startswith("stackhpc/"):
            continue
        upstream = "openstack/" + p.name.split("/", 1)[1]
        if upstream in names:
            result[p.name] = upstream
    return result

"""Fetch branch lists and Zuul config files with git."""

import concurrent.futures
import os
import re
import subprocess
import tempfile

import yaml

# Zuul config can contain custom tags (e.g. encrypted secrets).
yaml.SafeLoader.add_multi_constructor("!", lambda loader, suffix, node: None)

# Zuul's ZUUL_CONF_ROOT, in the order Zuul reads them.
CONF_ROOTS = ("zuul.yaml", "zuul.d", ".zuul.yaml", ".zuul.d")


class Repos:
    def __init__(self, workdir=None, jobs=16):
        self.workdir = workdir or tempfile.mkdtemp(prefix="forkci-")
        os.makedirs(self.workdir, exist_ok=True)
        self.jobs = jobs
        self._heads = {}

    def heads(self, url):
        """Return {branch: sha} for a remote."""
        if url not in self._heads:
            out = subprocess.run(["git", "ls-remote", "--heads", url],
                                 check=True, capture_output=True,
                                 text=True).stdout
            heads = {}
            for line in out.splitlines():
                sha, ref = line.split("\t")
                heads[ref[len("refs/heads/"):]] = sha
            self._heads[url] = heads
        return self._heads[url]

    def _dest(self, url, branch, sha):
        name = re.sub(r"[^\w.-]", "_", f"{url}@{branch}")
        return os.path.join(self.workdir, f"{name}@{sha[:12]}")

    def _clone(self, url, branch, sha):
        dest = self._dest(url, branch, sha)
        if os.path.isdir(dest):
            return dest
        tmp = dest + ".tmp"
        subprocess.run(["rm", "-rf", tmp], check=True)
        subprocess.run(["git", "clone", "-q", "--depth", "1",
                        "--filter=blob:none", "--no-checkout", "-b", branch,
                        url, tmp], check=True)
        subprocess.run(["git", "-C", tmp, "sparse-checkout", "set",
                        "--no-cone"] + ["/" + r for r in CONF_ROOTS],
                       check=True)
        subprocess.run(["git", "-C", tmp, "checkout", "-q"], check=True)
        os.rename(tmp, dest)
        return dest

    def fetch(self, items):
        """Clone (url, branch) pairs in parallel.

        Returns {(url, branch): checkout dir}.
        """
        work = {}
        for url, branch in items:
            work[(url, branch)] = self.heads(url)[branch]
        result = {}
        with concurrent.futures.ThreadPoolExecutor(self.jobs) as ex:
            futures = {ex.submit(self._clone, url, branch, sha): (url, branch)
                       for (url, branch), sha in work.items()}
            for f in concurrent.futures.as_completed(futures):
                result[futures[f]] = f.result()
        return result


def config_files(root):
    """Return [(path, docs)] for a checkout, in Zuul's load order."""
    result = []
    for conf_root in CONF_ROOTS:
        full = os.path.join(root, conf_root)
        if os.path.isfile(full):
            paths = [conf_root]
        elif os.path.isdir(full):
            # Zuul reads config dirs recursively, sorted by path.
            paths = sorted(
                os.path.relpath(os.path.join(d, f), root)
                for d, _, files in os.walk(full)
                for f in files if f.endswith((".yaml", ".yml")))
        else:
            continue
        for path in paths:
            with open(os.path.join(root, path)) as f:
                docs = yaml.safe_load(f) or []
            result.append((path, docs))
    return result

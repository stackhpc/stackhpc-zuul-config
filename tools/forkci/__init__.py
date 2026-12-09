"""Model the stackhpc Zuul tenant from git, without the Zuul API.

Shared by tools/fork-overrides.py and tools/lint-tenant.py.  The model
follows Zuul 14.2.0's configloader and model code for the parts that
decide whether a job runs on a branch: which branches the tenant loads,
implied branch matchers, pragmas, shadowing and include/exclude.
"""

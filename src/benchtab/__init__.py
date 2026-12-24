"""benchtab: a self-filling results table for benchmark runs."""

__version__ = "0.1.0.dev0"

# One place for every user-visible name, so env vars and folders never drift (D21).
NAME = "benchtab"
ENV_PREFIX = "BENCHTAB_"          # BENCHTAB_DIR, BENCHTAB_PARAM_*, BENCHTAB_RUN_ID, BENCHTAB_RUN_DIR, BENCHTAB_REPOS
STORE_DIRNAME = "benchtab"        # inside $(git rev-parse --git-common-dir)
NON_GIT_STORE_DIRNAME = ".benchtab"
SCHEMA_VERSION = 1

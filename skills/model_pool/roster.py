"""The machine's model roster: which provider serves which model, and which tier
each model belongs to.

Read the way the server reads it: one community checkout on `main`, and
`GONGGA_PROVIDERS_CATALOG` naming some other file instead. A credential is not in
the roster -- it lives in the keystore beside it, `~/.agents/keys.toml`, which git
does not track.
"""

import importlib.util
import os
import tomllib

# The two roots the server resolves, by the same names: `GONGGA_AGENTS_HOME` for
# `~/.agents`, `GONGGA_AGENTS_DIR` for the community checkout under it.
AGENTS_HOME_ENV = "GONGGA_AGENTS_HOME"
AGENTS_DIR_ENV = "GONGGA_AGENTS_DIR"
AGENTS = os.environ.get(AGENTS_HOME_ENV) or os.path.join(os.path.expanduser("~"), ".agents")
# One roster, from the community checkout, not a second file -- so nothing here
# merges two lists.
CATALOG = os.path.join(
    os.environ.get(AGENTS_DIR_ENV) or os.path.join(AGENTS, "gongga-agents"),
    "providers.toml",
)
CATALOG_ENV = "GONGGA_PROVIDERS_CATALOG"
# The keystore: `[keys]` maps a provider id to its key. Never in git, edited in
# place, re-read whenever its mtime moves -- the same stamp the server watches.
KEYS = os.path.join(AGENTS, "keys.toml")


class RosterError(Exception):
    """A catalog that cannot be read at all."""


# The keystore's last read, keyed by path: `{path: (mtime, [keys])}`. Re-reading
# is what makes a rotation take effect on the next draw, so the stamp is the
# mtime, not "have I read this file yet".
_KEYSTORE = {}


def keystore(path=None):
    """`[keys]` from `~/.agents/keys.toml`: the provider id to its key.

    A file that is missing, unreadable or not TOML reads as no keys at all --
    never as an error: a machine with only environment variables is a machine
    that still draws.
    """
    path = path or KEYS
    try:
        stamp = os.stat(path).st_mtime_ns
    except OSError:
        _KEYSTORE[path] = (None, {})
        return {}
    seen = _KEYSTORE.get(path)
    if seen and seen[0] == stamp:
        return seen[1]
    try:
        with open(path, "rb") as handle:
            table = tomllib.load(handle).get("keys") or {}
    except (OSError, tomllib.TOMLDecodeError):
        table = {}
    keys = {name: value for name, value in table.items() if isinstance(value, str) and value}
    _KEYSTORE[path] = (stamp, keys)
    return keys


def read_catalog(path):
    with open(path, "rb") as handle:
        return tomllib.load(handle)


def catalog_path():
    """The one roster file: an override, else the community checkout."""
    return os.environ.get(CATALOG_ENV) or CATALOG


class Roster:
    """The merged catalog, plus the lookups a draw needs."""

    def __init__(self, catalog, path):
        self.catalog = catalog
        self.path = path
        self.providers = [
            provider for provider in layers(path).providers(catalog) if provider.get("id")
        ]
        self.by_id = {provider["id"]: provider for provider in self.providers}
        self.retired = {
            model_id
            for provider in self.providers
            for model in provider.get("model") or []
            for model_id in model.get("retired_ids") or []
        }

    def credential(self, provider):
        """The provider's API credential, from the one place a key may live.

        # Invariant

        Only two sources, and the keystore wins: `~/.agents/keys.toml`, keyed by
        provider id, then the variable the roster's `key_env` names. The keystore
        must beat the environment, not the other way round -- a variable is copied
        into a process once, at creation, so a stale one would shadow every edit to
        the file. The server orders them this way, and a draw that disagreed would
        hand a spawn a model the server then refuses, or hide one it would run.

        A `key` written in the roster is **ignored**, exactly as the server ignores
        it: the roster is a git checkout, and a key in one is a key in git.
        """
        kept = keystore().get(provider.get("id"))
        if kept:
            return kept
        name = provider.get("key_env")
        from_environment = os.environ.get(name) if name else None
        return from_environment or None

    def script_path(self, script):
        """The quota script, relative to the roster that named it."""
        if not script:
            return None
        candidate = os.path.join(os.path.dirname(self.path), script)
        return candidate if os.path.isfile(candidate) else None

    def quota_targets(self, provider):
        """Every quota query the roster gives a script for, in file order.

        # Invariant

        File order is preference order, which is the rule the server reads the
        same table by (`crates/server/src/quota.rs`, `run`): a provider may carry
        more than one product -- a subscription plan, then a wallet, then the
        credits a lapsed plan still spends -- and the first reader that answers is
        the one the allowance is read from. Taking only the first would make a
        provider whose plan ended unreadable even when a second reader could have
        said what is left.
        """
        return [query for query in provider.get("quota_query") or [] if query.get("script")]

    def quota_credential(self, provider, query):
        """The credential the quota script takes.

        # Invariant

        The keystore wins, exactly as it does for a request: `self.credential`
        answers from `~/.agents/keys.toml` before the environment, because a
        variable a process inherited at creation is stale the moment the file is
        edited. The variable `script_env` names is read only when the keystore and
        the route's own `key_env` say nothing -- that is the console cookie or the
        second account a script looks up for itself, never a shadow of the file.
        """
        kept = self.credential(provider)
        if kept:
            return kept
        name = query.get("script_env")
        from_environment = os.environ.get(name) if name else None
        return from_environment or None

    def models(self, provider_id=None):
        """Every live model as a `(provider, model)` row.

        An id another entry retired is not live, and a provider that serves no
        models (a proxy, an index) contributes nothing.
        """
        for provider in self.providers:
            if provider_id and provider["id"] != provider_id:
                continue
            for model in provider.get("model") or []:
                model_id = model.get("id")
                if model_id and model_id not in self.retired:
                    yield provider, model

    def tier_of(self, model):
        """The tier the roster states for one model, or `None` when it states none.

        A model with no `tier` is not placed by this tool at all: the roster is
        the one place the judgement is written down (`providers.toml`, `model.tier`),
        so an unstated tier is a gap to report, never a guess to make.
        """
        tier = model.get("tier")
        return tier.strip().lower() if isinstance(tier, str) and tier.strip() else None


def layers(path):
    """The roster's own expansion of `[[model]]` / `[[route]]` / `[[serving]]`.

    # Invariant

    Read from the checkout beside the catalog it reads, because both readers of
    that file must fold the three tables the same way the server does
    (`crates/server/src/providers/layers.rs`). A catalog with no `providers/`
    directory beside it is read as the plain `[[provider]]` rows it states, which
    is what every roster was before the layers existed.
    """
    script = os.path.join(os.path.dirname(os.path.abspath(path)), "providers", "layers.py")
    if not os.path.isfile(script):
        return _PLAIN
    spec = importlib.util.spec_from_file_location("gongga_roster_layers", script)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load layers module spec: {script}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _Plain:
    """The reader for a roster that states no layers: its own provider rows."""

    @staticmethod
    def providers(catalog):
        return list(catalog.get("provider") or [])


_PLAIN = _Plain()


def load():
    """The roster this machine reads, or `None` when there is no file."""
    path = catalog_path()
    if not os.path.isfile(path):
        return None
    try:
        catalog = read_catalog(path)
    except (OSError, tomllib.TOMLDecodeError) as error:
        raise RosterError(f"{path}: {error}") from error
    return Roster(catalog, path)

"""Which provider/model/effort each AI role runs on, and where that is stored.

Three roles do the work: ``boss`` (the cockpit chat), ``worker`` (writes the
code) and ``critic`` (reviews it). Each role resolves to one
``{"provider", "model", "effort"}`` triple -- globally, with an optional
per-project override -- and the whole thing is a plain JSON file under the
cockpit home (``ai_settings.json``, 0600, atomic replace), so a change applies
to the very next message or task without restarting anything.

The catalog is declarative: adding a provider or one of its models is ONE entry
in ``DEFAULT_CATALOG`` (or ONE entry in the optional ``<home>/ai_catalog.json``
overlay, which merges over the built-in one). Nothing else knows the names.
Mistral through the Vibe CLI (``mistral-large-4-0``) can serve every role and is
the fallback when a provider is down, out of quota or missing.

Each model entry also records its real ``context_window``, which the chat usage
strip divides the current session's context by and which the runaway guard's
default token budget scales with, and ``provider_quotas`` reports a remaining
plan/quota per provider -- a figure only when a real source exposes one, never a
guess.

Stdlib only.
"""

import copy
import json
import os
import tempfile

from redact import sanitize_line

ROLES = ("boss", "worker", "critic")
SETTINGS_NAME = "ai_settings.json"
CATALOG_NAME = "ai_catalog.json"
# The provider/model every role falls back to when its own is unavailable. It
# runs through the operator's existing Vibe plan, so no extra key is needed.
FALLBACK = {"provider": "vibe", "model": "mistral-large-4-0", "effort": "high"}
# How much of a provider's own failure reason the chat note shows: enough to
# say what broke, short enough to stay one readable line.
FALLBACK_REASON_CHARS = 120
# Runners advertise the registry name of the Antigravity provider
# (config/workers.json: "antigravity"), while the CLI and everyone who types a
# provider by hand call it "agy". One canonical form here, so a task pinned to
# "agy" matches the runner that advertises "antigravity" and the reverse.
PROVIDER_ALIASES = {"agy": "antigravity"}

# The providers the chat usage strip reports a remaining quota for, in the
# order it shows them: the short names the CLIs and the operator use.
QUOTA_PROVIDERS = ("agy", "vibe", "claude")

# How much NEW work one run may spend before the runaway safety guard stops it.
# "New" means output plus the input that was not served from the provider's
# prompt cache: a cached prompt read is re-sent on every tool turn of a long
# run and costs a fraction, so charging it would end a healthy run that had
# barely started editing. The default budget is this many context windows' worth
# of new tokens, clamped between the floor (the guard's long-standing flat
# default, so a small or unknown window keeps exactly the old budget) and the
# ceiling (a hard backstop no model can raise). An explicit operator override
# (ORCH_RUNAWAY_TOKENS, the cockpit's --runaway-tokens) always wins over it.
# workers/_vibe_loop.py carries the same four numbers because it runs under
# `python3 -I` and cannot import this module; test_ai_config asserts they agree.
RUNAWAY_TOKEN_MULTIPLIER = 4
RUNAWAY_TOKEN_FLOOR = 2000000
RUNAWAY_TOKEN_CEILING = 16000000
# When a chat session is replaced by a fresh one: this share of the model's
# context window, never below the old flat threshold.
ROLLOVER_WINDOW_PERCENT = 70
ROLLOVER_TOKEN_FLOOR = 140000
# The context window assumed when the active model's is unknown or unset: 128k,
# the smallest window of any supported model, which lands on the floor.
DEFAULT_CONTEXT_WINDOW = 131072

# One entry per provider; one entry per model inside it. ``efforts`` lists what
# the model may be asked for (a single value means it is fixed, as the Gemini
# names are), ``supports_effort_flag`` says whether the CLI takes an --effort,
# and ``roles`` says which of the three roles the model may serve.
DEFAULT_CATALOG = {
    "antigravity": {
        "label": "Antigravity (agy)",
        "models": {
            "Gemini Neon (High)": {
                "context_window": 1048576,
                "roles": ["boss", "worker", "critic"],
                "efforts": ["high"],
                "supports_effort_flag": False,
            },
            "Gemini Neon (XHigh)": {
                "context_window": 1048576,
                "roles": ["boss", "worker", "critic"],
                "efforts": ["xhigh"],
                "supports_effort_flag": False,
            },
            "Gemini 4 Carbon (High)": {
                "context_window": 1048576,
                "roles": ["boss", "worker", "critic"],
                "efforts": ["high"],
                "supports_effort_flag": False,
            },
            "Gemini 4 Hydrogen (High)": {
                "context_window": 1048576,
                "roles": ["boss", "worker", "critic"],
                "efforts": ["high"],
                "supports_effort_flag": False,
            },
            "Orchestrator (Neon)": {
                "context_window": 1048576,
                "roles": ["boss", "critic"],
                "efforts": ["high"],
                "supports_effort_flag": False,
            },
        },
    },
    "vibe": {
        "label": "Mistral (vibe)",
        "models": {
            "deepseek-v4-1-flash-1017": {
                "context_window": 1048576,
                "roles": ["boss", "worker", "critic"],
                "efforts": ["low", "medium", "high", "xhigh", "max"],
                "supports_effort_flag": True,
            },
            "mistral-large-4-0": {
                "context_window": 1048576,
                "roles": ["boss", "worker", "critic"],
                "efforts": ["low", "medium", "high", "xhigh", "max"],
                "supports_effort_flag": True,
            },
            "mistral-medium-latest": {
                "context_window": 262144,
                "roles": ["boss", "worker", "critic"],
                "efforts": ["low", "medium", "high", "xhigh", "max"],
                "supports_effort_flag": True,
            },
            "zai-glm-5-3": {
                "context_window": 1048576,
                "roles": ["boss", "worker", "critic"],
                "efforts": ["low", "medium", "high", "xhigh", "max"],
                "supports_effort_flag": True,
            },
            "zai-glm-5-3-flash": {
                "context_window": 1048576,
                "roles": ["boss", "worker", "critic"],
                "efforts": ["low", "medium", "high", "xhigh", "max"],
                "supports_effort_flag": True,
            },
        },
    },
    # Claude Code is a planner and a critic, never a writer: ``sonnet`` and
    # ``opus`` may serve a project's ``boss`` conversation (a read-only planner
    # chat with the human), every Claude model reviews, and none of them is
    # ever offered to the ``worker``.
    "claude": {
        "label": "Claude Code (claude)",
        "models": {
            "sonnet": {
                "context_window": 200000,
                "roles": ["boss", "critic"],
                "efforts": ["low", "medium", "high", "max"],
                "supports_effort_flag": True,
            },
            "haiku": {
                "context_window": 200000,
                "roles": ["critic"],
                "efforts": ["low", "medium", "high", "max"],
                "supports_effort_flag": True,
            },
            "opus": {
                "context_window": 200000,
                "roles": ["boss", "critic"],
                "efforts": ["low", "medium", "high", "max"],
                "supports_effort_flag": True,
            },
        },
    },
}

# What a fresh install starts on: proven on vivobook (see the round 2 scout).
# The worker runs DeepSeek through the same Mistral/Vibe plan as everything
# else, so there is no separate DeepSeek key to hold. Claude is the critic only
# by default and stays light; a project may also put its read-only planner
# boss on Claude (a per-project override), never the admin boss.
DEFAULT_SETTINGS = {
    "boss": {"provider": "antigravity", "model": "Gemini Neon (High)",
             "effort": "high"},
    "worker": {"provider": "vibe", "model": "deepseek-v4-1-flash-1017", "effort": "high"},
    "critic": {"provider": "claude", "model": "sonnet", "effort": "medium"},
}

_MODEL_KEYS = {"context_window", "roles", "efforts", "supports_effort_flag"}


class SettingsError(ValueError):
    """The settings or the catalog do not make sense: an unknown provider,
    model, role or effort (the HTTP layer answers 400 with this text)."""


def canonical_provider(name):
    """The name runners advertise for one provider (``agy`` -> ``antigravity``)."""
    return PROVIDER_ALIASES.get(name, name)


def short_provider(name):
    """The name the CLI and the operator use (``antigravity`` -> ``agy``)."""
    canonical = canonical_provider(str(name or ""))
    for short, full in PROVIDER_ALIASES.items():
        if full == canonical:
            return short
    return canonical


# The providers that only ever plan and read in the cockpit: they may answer a
# *project's* boss conversation (the human talks a design through with them),
# and they never run the pinned admin boss, which keeps its admin powers on
# Neon through agy (see ``admin_boss_role``).
READ_ONLY_PLANNER_PROVIDERS = ("claude",)
#: The pinned admin boss conversation's own role. A per-project override that
#: selects a read-only planner for the boss role never moves it.
ADMIN_BOSS = {"provider": "antigravity", "model": "Gemini Neon (High)",
              "effort": "high"}


def is_read_only_planner(provider):
    """True when one provider only ever plans/reads in a project conversation."""
    return short_provider(provider) in READ_ONLY_PLANNER_PROVIDERS


def admin_boss_role(role, catalog=None):
    """The boss triple the pinned admin conversation runs, from any resolved one.

    A project override may put the boss role on a read-only planner (Claude),
    which is what a project's planner conversation wants. The pinned admin boss
    -- the ``★`` conversation in ``agent-orchestrator`` -- keeps its admin
    powers, and those live on Neon through ``agy``: a planner there would be a
    boss that cannot act at all. Every role that can act is returned unchanged,
    so this is a no-op for the providers the admin boss normally runs on.
    """
    if not isinstance(role, dict) or not is_read_only_planner(role.get("provider")):
        return role
    catalog = load_catalog() if catalog is None else catalog
    try:
        return validate_role(ADMIN_BOSS, "boss", catalog)
    except SettingsError:
        return dict(ADMIN_BOSS)


def default_settings():
    """The starting settings: {'defaults': {role: triple}, 'projects': {}}."""
    return {"defaults": copy.deepcopy(DEFAULT_SETTINGS), "projects": {}}


def settings_path(home):
    """<home>/ai_settings.json, the one file a settings change rewrites."""
    return os.path.join(str(home), SETTINGS_NAME)


def catalog_path(home):
    """<home>/ai_catalog.json: the optional overlay over the built-in catalog."""
    return os.path.join(str(home), CATALOG_NAME)


def _merge_model(base, extra):
    model = dict(base)
    for key, value in extra.items():
        if key in ("roles", "efforts"):
            model[key] = list(value)
        else:
            model[key] = value
    return model


def merge_catalog(base, overlay):
    """``base`` with ``overlay`` merged over it, one entry at a time.

    A provider the overlay names but the base does not is added whole; a model
    it names replaces that model's entry; anything it does not name is kept.
    ``extra`` must already be a validated catalog dict (see clean_catalog).
    """
    merged = copy.deepcopy(base)
    for provider, entry in (overlay or {}).items():
        if provider not in merged:
            merged[provider] = copy.deepcopy(entry)
            continue
        target = merged[provider]
        if isinstance(entry.get("label"), str) and entry["label"].strip():
            target["label"] = entry["label"].strip()
        for model, model_entry in (entry.get("models") or {}).items():
            if model in target["models"]:
                target["models"][model] = _merge_model(target["models"][model],
                                                      model_entry)
            else:
                target["models"][model] = copy.deepcopy(model_entry)
    return merged


def clean_catalog(doc, partial=False):
    """Validate one catalog document and return it in canonical form.

    Every provider is an object with optional ``label`` and a ``models`` object;
    every model an object with optional ``context_window`` (positive int),
    optional ``roles`` (subset of ROLES, default all), ``efforts`` (list of
    non-empty strings, default ["high"]) and ``supports_effort_flag`` (bool,
    default True). Raises SettingsError on anything else.

    ``partial`` keeps only the fields the document actually states, which is
    what an ``ai_catalog.json`` overlay is: its gaps are filled from the
    built-in entry it merges over, never with this module's defaults (those
    would overwrite the label and the effort flag of a provider the overlay
    only meant to extend).
    """
    if not isinstance(doc, dict) or not doc:
        raise SettingsError("a catalog must be a non-empty object")
    clean = {}
    for provider, entry in doc.items():
        if not isinstance(provider, str) or not provider.strip():
            raise SettingsError("a catalog provider must be a non-empty string")
        if not isinstance(entry, dict):
            raise SettingsError("provider %s must be an object" % provider)
        unknown = set(entry) - {"label", "models"}
        if unknown:
            raise SettingsError("unknown keys for provider %s: %s"
                                % (provider, ", ".join(sorted(unknown))))
        models = entry.get("models")
        if not isinstance(models, dict) or not models:
            raise SettingsError("provider %s has no models" % provider)
        clean_models = {}
        for model, model_entry in models.items():
            clean_models[model] = _clean_model(provider, model, model_entry,
                                              partial=partial)
        item = {"models": clean_models}
        label = entry.get("label")
        if isinstance(label, str) and label.strip():
            item["label"] = label.strip()
        elif not partial:
            item["label"] = provider
        # "agy" and "antigravity" are one provider: an overlay that names
        # either (or both) extends the same entry.
        name = canonical_provider(provider)
        if name in clean:
            merged = clean[name]
            merged["models"].update(clean_models)
            merged.update({key: value for key, value in item.items()
                           if key != "models"})
        else:
            clean[name] = item
    return clean


def _clean_model(provider, model, entry, partial=False):
    if not isinstance(model, str) or not model.strip():
        raise SettingsError("a model name of %s must be a non-empty string" % provider)
    if not isinstance(entry, dict):
        raise SettingsError("model %s of %s must be an object" % (model, provider))
    unknown = set(entry) - _MODEL_KEYS
    if unknown:
        raise SettingsError("unknown keys for model %s of %s: %s"
                            % (model, provider, ", ".join(sorted(unknown))))
    window = entry.get("context_window", 0)
    if isinstance(window, bool) or not isinstance(window, int) or window < 0:
        raise SettingsError("context_window of %s must be a non-negative integer"
                            % model)
    roles = entry.get("roles", list(ROLES))
    if not isinstance(roles, list) or not roles:
        raise SettingsError("roles of %s must be a non-empty list" % model)
    for role in roles:
        if role not in ROLES:
            raise SettingsError("model %s declares unknown role %s" % (model, role))
    efforts = entry.get("efforts", ["high"])
    if not isinstance(efforts, list) or not efforts:
        raise SettingsError("efforts of %s must be a non-empty list" % model)
    for effort in efforts:
        if not isinstance(effort, str) or not effort.strip():
            raise SettingsError("efforts of %s must be non-empty strings" % model)
    flag = entry.get("supports_effort_flag", True)
    if not isinstance(flag, bool):
        raise SettingsError("supports_effort_flag of %s must be true or false" % model)
    clean = {"context_window": int(window), "roles": [str(r) for r in roles],
             "efforts": [str(e).strip() for e in efforts],
             "supports_effort_flag": flag}
    if partial:
        # Only what the overlay stated: anything else it inherits.
        return {key: value for key, value in clean.items() if key in entry}
    return clean


def _read_json(path):
    try:
        with open(str(path), "r", encoding="utf-8") as handle:
            return json.load(handle)
    except FileNotFoundError:
        return None
    except (OSError, UnicodeDecodeError, ValueError):
        # An unreadable overlay/settings file must never wedge the cockpit: the
        # built-in catalog and the starting defaults still work.
        return None


def load_catalog(home=None):
    """The built-in catalog, merged under an optional ``<home>/ai_catalog.json``.

    A missing overlay is normal. An overlay is validated field by field and
    merged onto the built-in entry it extends *before* the defaults are filled
    in, so extending a provider never costs it its label, its context window
    or its ``supports_effort_flag``. An overlay that does not validate is
    ignored rather than fatal, so one bad hand edit cannot take the settings
    screen (or the chat) down.
    """
    catalog = clean_catalog(DEFAULT_CATALOG)
    if not home:
        return catalog
    overlay = _read_json(catalog_path(home))
    if not isinstance(overlay, dict) or not overlay:
        return catalog
    try:
        return clean_catalog(merge_catalog(DEFAULT_CATALOG,
                                          clean_catalog(overlay, partial=True)))
    except SettingsError:
        return catalog


def model_entry(catalog, provider, model):
    """One model's catalog entry, or None when the provider/model is unknown."""
    entry = (catalog or {}).get(canonical_provider(provider))
    if not isinstance(entry, dict):
        return None
    found = entry.get("models", {}).get(model)
    return found if isinstance(found, dict) else None


def models_for(catalog, provider, role):
    """Every model of ``provider`` that may serve ``role``, in catalog order."""
    entry = (catalog or {}).get(canonical_provider(provider)) or {}
    return [name for name, model in (entry.get("models") or {}).items()
            if role in (model.get("roles") or ())]


def providers_for(catalog, role=None):
    """The providers of the catalog (that serve ``role`` when one is given)."""
    names = []
    for provider in (catalog or {}):
        if role is None or models_for(catalog, provider, role):
            names.append(provider)
    return names


def efforts_for(catalog, provider, model):
    """The efforts ``model`` may be asked for ([] when unknown)."""
    entry = model_entry(catalog, provider, model)
    return list(entry.get("efforts") or ()) if entry else []


def supports_effort_flag(catalog, provider, model):
    """True when the provider's CLI takes an --effort/--thinking for ``model``."""
    entry = model_entry(catalog, provider, model)
    return bool(entry.get("supports_effort_flag")) if entry else False


def context_window(catalog, provider, model):
    """The model's context window in tokens (0 when it is not recorded)."""
    entry = model_entry(catalog, provider, model)
    return int(entry.get("context_window") or 0) if entry else 0


def runaway_token_budget(context_window_tokens=None):
    """The default runaway budget for one model: how many NEW tokens (output plus
    uncached input) a run may spend, from a context window.

    It is RUNAWAY_TOKEN_MULTIPLIER context windows, clamped to
    [RUNAWAY_TOKEN_FLOOR, RUNAWAY_TOKEN_CEILING]. A missing, zero or unusable
    window means DEFAULT_CONTEXT_WINDOW, which lands on the floor: an unknown
    model keeps the old flat budget instead of getting an unbounded one.
    """
    try:
        window = int(context_window_tokens or 0)
    except (TypeError, ValueError):
        window = 0
    if window <= 0:
        window = DEFAULT_CONTEXT_WINDOW
    return min(RUNAWAY_TOKEN_CEILING,
               max(RUNAWAY_TOKEN_FLOOR, window * RUNAWAY_TOKEN_MULTIPLIER))


def runaway_tokens_for(role=None, catalog=None):
    """The default runaway budget for one role's model (``{"provider", "model"}``).

    The catalog is the one in force when the caller has it; otherwise the
    built-in catalog answers. A role with no model, or a model whose window is
    not recorded (an overlay-only model, an unknown provider), gets the floor.
    """
    window = 0
    if isinstance(role, dict) and isinstance(role.get("model"), str):
        catalog = load_catalog() if catalog is None else catalog
        window = context_window(catalog, role.get("provider"), role.get("model"))
    return runaway_token_budget(window)


def rollover_token_budget(role=None, catalog=None):
    """How many new tokens a chat session may spend before it is replaced.

    ROLLOVER_WINDOW_PERCENT of the context window of the model ``role`` names,
    never below ROLLOVER_TOKEN_FLOOR. New tokens enter the context at most once,
    so a session that spent less than this cannot have filled the window. An
    unknown model keeps the floor.
    """
    window = 0
    if isinstance(role, dict) and isinstance(role.get("model"), str):
        catalog = load_catalog() if catalog is None else catalog
        window = context_window(catalog, role.get("provider"), role.get("model"))
    return max(ROLLOVER_TOKEN_FLOOR, window * ROLLOVER_WINDOW_PERCENT // 100)


def validate_role(entry, role, catalog):
    """One role's triple, checked against the catalog; raises SettingsError."""
    if role not in ROLES:
        raise SettingsError("unknown role %r" % (role,))
    if not isinstance(entry, dict):
        raise SettingsError("role %s must be an object" % role)
    unknown = set(entry) - {"provider", "model", "effort"}
    if unknown:
        raise SettingsError("unknown keys for role %s: %s"
                            % (role, ", ".join(sorted(unknown))))
    provider = entry.get("provider")
    model = entry.get("model")
    if isinstance(provider, str):
        # "agy" is how the CLI and the operator name Antigravity; the catalog
        # and every runner speak the registry name ("antigravity").
        provider = canonical_provider(provider)
    if not isinstance(provider, str) or provider not in (catalog or {}):
        raise SettingsError("unknown provider %r for role %s" % (provider, role))
    if not isinstance(model, str) or model not in (
            (catalog[provider].get("models") or {})):
        raise SettingsError("unknown model %r for provider %s" % (model, provider))
    allowed_roles = (catalog[provider]["models"][model].get("roles") or ())
    if role not in allowed_roles:
        raise SettingsError("model %s of %s cannot serve role %s"
                            % (model, provider, role))
    efforts = list(catalog[provider]["models"][model].get("efforts") or ())
    effort = entry.get("effort")
    if effort is None:
        effort = efforts[0] if efforts else "high"
    if not isinstance(effort, str) or not effort.strip():
        raise SettingsError("effort for role %s must be a non-empty string" % role)
    effort = effort.strip()
    if efforts and effort not in efforts:
        raise SettingsError("%s of %s does not take effort %r (one of %s)"
                            % (model, provider, effort, ", ".join(efforts)))
    return {"provider": provider, "model": model, "effort": effort}


def validate_settings(settings, catalog):
    """A whole settings document in canonical form; raises SettingsError."""
    if not isinstance(settings, dict):
        raise SettingsError("settings must be an object")
    unknown = set(settings) - {"defaults", "projects"}
    if unknown:
        raise SettingsError("unknown keys in settings: %s"
                            % ", ".join(sorted(unknown)))
    defaults = settings.get("defaults", {})
    if not isinstance(defaults, dict):
        raise SettingsError("defaults must be an object")
    clean_defaults = {}
    for role in ROLES:
        if role not in defaults:
            raise SettingsError("defaults is missing role %s" % role)
        clean_defaults[role] = validate_role(defaults[role], role, catalog)
    unknown = set(defaults) - set(ROLES)
    if unknown:
        raise SettingsError("unknown roles in defaults: %s"
                            % ", ".join(sorted(unknown)))
    projects = settings.get("projects", {})
    if not isinstance(projects, dict):
        raise SettingsError("projects must be an object")
    clean_projects = {}
    for name, overrides in projects.items():
        if not isinstance(name, str) or not name:
            raise SettingsError("a project name must be a non-empty string")
        if not isinstance(overrides, dict):
            raise SettingsError("project %s overrides must be an object" % name)
        unknown = set(overrides) - set(ROLES)
        if unknown:
            raise SettingsError("unknown roles for project %s: %s"
                                % (name, ", ".join(sorted(unknown))))
        clean_projects[name] = {role: validate_role(overrides[role], role, catalog)
                                for role in ROLES if role in overrides}
    return {"defaults": clean_defaults, "projects": clean_projects}


def load_settings(home=None, catalog=None):
    """The stored settings, or the starting defaults when there is no file.

    A corrupt or half-written file falls back to the defaults rather than
    stopping the cockpit: the next save rewrites it.
    """
    catalog = load_catalog(home) if catalog is None else catalog
    doc = _read_json(settings_path(home)) if home else None
    if not isinstance(doc, dict):
        return default_settings()
    try:
        return validate_settings(doc, catalog)
    except SettingsError:
        return default_settings()


def atomic_write_text(path, text, mode=0o600):
    """Write ``text`` to ``path`` atomically, 0600, in a 0700 parent."""
    folder = os.path.dirname(os.path.abspath(str(path)))
    os.makedirs(folder, mode=0o700, exist_ok=True)
    handle, temp = tempfile.mkstemp(dir=folder, prefix=".ai_settings-")
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temp, mode)
        os.replace(temp, str(path))
    except BaseException:
        try:
            os.unlink(temp)
        except OSError:
            pass
        raise
    os.chmod(folder, 0o700)


def save_settings(home, settings, catalog=None):
    """Validate and store ``settings`` atomically (0600); returns the clean doc."""
    catalog = load_catalog(home) if catalog is None else catalog
    clean = validate_settings(settings, catalog)
    atomic_write_text(settings_path(home),
                      json.dumps(clean, indent=2, sort_keys=True) + "\n")
    return clean


def resolve_role(settings, role, project=None, catalog=None):
    """The triple ``role`` runs with: the project override, else the default."""
    catalog = load_catalog() if catalog is None else catalog
    settings = settings or default_settings()
    overrides = ((settings.get("projects") or {}).get(project) or {}
                 if project else {})
    entry = overrides.get(role) or (settings.get("defaults") or {}).get(role)
    if entry is None:
        raise SettingsError("no setting for role %s" % role)
    return validate_role(entry, role, catalog)


def effective(settings, catalog, project=None):
    """Every role resolved for one scope (``project`` None means global)."""
    return {role: resolve_role(settings, role, project=project, catalog=catalog)
            for role in ROLES}


def fallback_note(role, failed_provider, fallback_model, reason=None):
    """One plain-words line saying what a role fell back to, and why.

    ``reason`` is the provider's own failure in one calm line -- a missing
    recorded session, a CLI that is not installed, a non-zero exit, a quota
    error. It is sanitized (control characters and newlines collapsed, any
    secret redacted) and capped, because it comes from a CLI's own output.
    Without a reason -- or with one that says nothing -- the note keeps the
    generic "unavailable or out of quota" wording, so every three-argument
    caller reads exactly as it always did.
    """
    detail = sanitize_line(reason, FALLBACK_REASON_CHARS)
    if detail:
        failure = "failed (%s)" % detail
    else:
        failure = "is unavailable or out of quota"
    return ("%s provider %s %s - switched to Mistral (%s) for this %s."
            % (str(role).capitalize(), failed_provider, failure, fallback_model,
               "reply" if role == "boss" else role))


def quota_text(value):
    """A provider's real remaining quota as display text, or None.

    Only two answer shapes count as a real figure: a non-empty string (the
    provider's own words, shown verbatim apart from control characters and
    interior newlines, which are collapsed so one figure can never push the
    usage strip onto a second line) and a fraction ``0..1`` (rendered as a whole
    percentage). Everything else -- None, a bool, a non-number, NaN/inf, a
    number outside ``0..1``, a negative -- is None, which the strip renders as
    "not available". A figure is never derived, rounded up or guessed here.
    """
    if isinstance(value, str):
        text = "".join(char if char.isprintable() else " " for char in value)
        return " ".join(text.split()) or None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if value != value or value in (float("inf"), float("-inf")):
        return None
    if value < 0 or value > 1:
        return None
    return "%d%%" % int(round(100.0 * value))


def provider_quotas(probe=None, providers=None):
    """The remaining plan/quota of each provider, from a real source only.

    ``probe`` is the injectable source and the only way a figure can appear: a
    callable taking one short provider name (``"agy"``, ``"vibe"``, ``"claude"``)
    and returning that provider's real remaining quota -- a string, shown
    verbatim, or a fraction ``0..1`` -- or None when the provider exposes no such
    figure. The default is no probe at all, because none of the three CLIs has a
    quota command: asking a model instead would cost a billable request and the
    answer would still be a guess. A probe that raises, or that answers
    something which is not a figure, counts as "not available".

    Returns ``{short provider name: text or None}`` for every provider in
    ``QUOTA_PROVIDERS`` (or in ``providers``), in that order.
    """
    quotas = {}
    for name in providers or QUOTA_PROVIDERS:
        short = short_provider(name)
        value = None
        if probe is not None:
            try:
                value = probe(short)
            except Exception:
                value = None
        quotas[short] = quota_text(value)
    return quotas

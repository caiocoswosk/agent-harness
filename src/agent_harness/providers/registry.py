"""
URI-based Dependency Inversion Provider Registry for Harness v2.

Resolves `TaskBoardProvider`, `LeaseCoordinator`, `DeliveryProvider`, and
`CiProvider` adapters from URIs without coupling `.harness/core/` to concrete
storage, hosting, or CI backends:
  - Built-in schemes: `markdown://docs/tasks`, `git://origin`, `github://`
  - Dynamic plugins: `plugin://module.path:ClassName[/target][?key=val]`
  - Configuration precedence: explicit URI > env (`HARNESS_BOARD`,
    `HARNESS_COORDINATOR`, `HARNESS_DELIVERY`, `HARNESS_CI`) >
    `.harness/local.json` > defaults.
"""

from __future__ import annotations

import importlib
import inspect
import json
import os
import pathlib
import re
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any, Callable, Mapping
from urllib.parse import parse_qsl

from agent_harness.core.ports import (
    CiProvider,
    DeliveryProvider,
    LeaseCoordinator,
    ProviderConfigError,
    TaskBoardProvider,
)


DEFAULT_BOARD_URI = "markdown://docs/tasks"
DEFAULT_COORDINATOR_URI = "git://origin"
DEFAULT_DELIVERY_URI = "github://"
DEFAULT_CI_URI = "github://"

ENV_BOARD_URI = "HARNESS_BOARD"
ENV_COORDINATOR_URI = "HARNESS_COORDINATOR"
ENV_DELIVERY_URI = "HARNESS_DELIVERY"
ENV_CI_URI = "HARNESS_CI"
LOCAL_CONFIG_REL = pathlib.Path(".harness") / "local.json"

_SCHEME_RE = re.compile(r"^[a-z][a-z0-9+.-]*$")
_DOTTED_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*)*$")

ProviderFactory = Callable[..., Any] | str


@dataclass(frozen=True)
class ProviderURI:
    """Parsed representation of a harness provider URI."""

    raw: str
    scheme: str
    target: str = ""
    plugin_spec: str | None = None
    params: Mapping[str, str] = field(default_factory=lambda: MappingProxyType({}))

    def __post_init__(self) -> None:
        object.__setattr__(self, "params", MappingProxyType(dict(self.params)))


def parse_provider_uri(uri: str) -> ProviderURI:
    """
    Parse a provider URI string into a `ProviderURI`.

    Supported forms:
      - `markdown://docs/tasks`
      - `markdown:///abs/path/to/tasks?create=true`
      - `git://origin?offline=1`
      - `plugin://my_pkg.adapters:GitHubBoard`
      - `plugin://my_pkg.adapters:GitHubBoard/owner/repo?token_env=GH_TOKEN`
    """
    if not isinstance(uri, str) or not uri.strip():
        raise ProviderConfigError("Provider URI must be a non-empty string")
    raw = uri.strip()
    if "://" not in raw:
        raise ProviderConfigError(f"Provider URI missing '://' scheme separator: {raw!r}")

    scheme_raw, rest = raw.split("://", 1)
    scheme = scheme_raw.strip().lower()
    if not _SCHEME_RE.match(scheme):
        raise ProviderConfigError(f"Invalid provider URI scheme: {scheme_raw!r}")

    if "?" in rest:
        body, query = rest.split("?", 1)
        params = dict(parse_qsl(query, keep_blank_values=True))
    else:
        body = rest
        params = {}

    if scheme == "plugin":
        if "/" in body:
            plugin_spec, target = body.split("/", 1)
        else:
            plugin_spec, target = body, ""
        _validate_plugin_spec(plugin_spec)
        return ProviderURI(
            raw=raw,
            scheme=scheme,
            target=target,
            plugin_spec=plugin_spec,
            params=params,
        )

    return ProviderURI(
        raw=raw,
        scheme=scheme,
        target=body,
        plugin_spec=None,
        params=params,
    )


def _validate_plugin_spec(spec: str) -> tuple[str, str]:
    """Validate and split `module.path:ClassName` plugin specification."""
    if ":" not in spec:
        raise ProviderConfigError(
            f"Plugin URI must use 'plugin://module.path:ClassName' format, got: {spec!r}"
        )
    module_path, attr_path = spec.split(":", 1)
    if not _DOTTED_IDENT_RE.match(module_path):
        raise ProviderConfigError(f"Invalid plugin module path: {module_path!r}")
    if not _DOTTED_IDENT_RE.match(attr_path):
        raise ProviderConfigError(f"Invalid plugin attribute name: {attr_path!r}")
    return module_path, attr_path


def import_symbol(spec: str) -> Any:
    """Dynamically import `module.path:ClassName` and return the referenced object."""
    module_path, attr_path = _validate_plugin_spec(spec)
    try:
        module = importlib.import_module(module_path)
    except Exception as exc:
        raise ProviderConfigError(f"Failed to import plugin module {module_path!r}: {exc}") from exc

    obj: Any = module
    for attr in attr_path.split("."):
        if not hasattr(obj, attr):
            raise ProviderConfigError(
                f"Plugin symbol {attr_path!r} not found in module {module_path!r}"
            )
        obj = getattr(obj, attr)
    return obj


def _instantiate_provider(
    factory: Any,
    parsed: ProviderURI,
    *,
    root: pathlib.Path | None = None,
    **extra_kwargs: Any,
) -> Any:
    """
    Instantiate a provider class or factory callable from a `ProviderURI`.

    Resolution order:
      1. If `factory` defines a `from_uri(uri, root=..., **kwargs)` callable, call it.
      2. Otherwise inspect `factory`'s signature and pass matching keyword arguments
         from `root`, `target`, `uri`, `params`, `parsed.params`, and `extra_kwargs`.
    """
    if hasattr(factory, "from_uri") and callable(factory.from_uri):
        from_uri_fn = factory.from_uri
        return _call_with_accepted_kwargs(
            from_uri_fn,
            positional=(parsed,),
            candidate_kwargs={"root": root, **extra_kwargs},
        )

    if not callable(factory):
        raise ProviderConfigError(f"Provider target {factory!r} is not callable")

    candidate_kwargs: dict[str, Any] = {
        **dict(parsed.params),
        "uri": parsed,
        "target": parsed.target,
        "params": dict(parsed.params),
        "root": root,
        **extra_kwargs,
    }
    return _call_with_accepted_kwargs(factory, positional=(), candidate_kwargs=candidate_kwargs)


def _call_with_accepted_kwargs(
    fn: Callable[..., Any],
    *,
    positional: tuple[Any, ...],
    candidate_kwargs: dict[str, Any],
) -> Any:
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return fn(*positional, **candidate_kwargs)

    params = sig.parameters
    accepts_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
    if accepts_var_kw:
        return fn(*positional, **candidate_kwargs)

    accepted_names = [
        name
        for name, p in params.items()
        if p.kind in (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY)
    ]
    # Skip parameter names already satisfied by positional args.
    positional_only_or_kw = [
        name
        for name, p in params.items()
        if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
    ]
    bound_positional = set(positional_only_or_kw[: len(positional)])
    filtered = {
        k: v
        for k, v in candidate_kwargs.items()
        if k in accepted_names and k not in bound_positional
    }
    return fn(*positional, **filtered)


def _missing_protocol_members(instance: Any, protocol_cls: type) -> list[str]:
    required = [
        name
        for name, val in protocol_cls.__dict__.items()
        if not name.startswith("_") and callable(val)
    ]
    return [name for name in required if not callable(getattr(instance, name, None))]


class PluginRegistry:
    """
    Registry resolving `TaskBoardProvider`, `LeaseCoordinator`, `DeliveryProvider`,
    and `CiProvider` implementations from built-in schemes (`markdown://`,
    `git://`, `github://`) or external `plugin://` URIs.
    """

    def __init__(self, *, register_builtins: bool = True) -> None:
        self._board_schemes: dict[str, ProviderFactory] = {}
        self._coordinator_schemes: dict[str, ProviderFactory] = {}
        self._delivery_schemes: dict[str, ProviderFactory] = {}
        self._ci_schemes: dict[str, ProviderFactory] = {}
        if register_builtins:
            self.register_board("markdown", "agent_harness.providers.markdown_board:MarkdownBoardProvider")
            self.register_coordinator("git", "agent_harness.providers.git_branch_lease:GitBranchLeaseCoordinator")
            self.register_delivery("github", "agent_harness.providers.github_delivery:GitHubDeliveryProvider")
            self.register_ci("github", "agent_harness.providers.github_delivery:GitHubCiProvider")

    def register_board(self, scheme: str, factory: ProviderFactory) -> None:
        """Register a `TaskBoardProvider` factory or lazy `'module:Class'` string for a scheme."""
        key = scheme.strip().lower()
        if not _SCHEME_RE.match(key) or key == "plugin":
            raise ProviderConfigError(f"Invalid board scheme name: {scheme!r}")
        self._board_schemes[key] = factory

    def register_coordinator(self, scheme: str, factory: ProviderFactory) -> None:
        """Register a `LeaseCoordinator` factory or lazy `'module:Class'` string for a scheme."""
        key = scheme.strip().lower()
        if not _SCHEME_RE.match(key) or key == "plugin":
            raise ProviderConfigError(f"Invalid coordinator scheme name: {scheme!r}")
        self._coordinator_schemes[key] = factory

    def register_delivery(self, scheme: str, factory: ProviderFactory) -> None:
        """Register a `DeliveryProvider` factory or lazy `'module:Class'` string for a scheme."""
        key = scheme.strip().lower()
        if not _SCHEME_RE.match(key) or key == "plugin":
            raise ProviderConfigError(f"Invalid delivery scheme name: {scheme!r}")
        self._delivery_schemes[key] = factory

    def register_ci(self, scheme: str, factory: ProviderFactory) -> None:
        """Register a `CiProvider` factory or lazy `'module:Class'` string for a scheme."""
        key = scheme.strip().lower()
        if not _SCHEME_RE.match(key) or key == "plugin":
            raise ProviderConfigError(f"Invalid CI scheme name: {scheme!r}")
        self._ci_schemes[key] = factory

    @property
    def board_schemes(self) -> tuple[str, ...]:
        return tuple(sorted(self._board_schemes))

    @property
    def coordinator_schemes(self) -> tuple[str, ...]:
        return tuple(sorted(self._coordinator_schemes))

    @property
    def delivery_schemes(self) -> tuple[str, ...]:
        return tuple(sorted(self._delivery_schemes))

    @property
    def ci_schemes(self) -> tuple[str, ...]:
        return tuple(sorted(self._ci_schemes))

    def _resolve_factory(
        self,
        parsed: ProviderURI,
        registry_map: Mapping[str, ProviderFactory],
        role: str,
    ) -> Any:
        if parsed.scheme == "plugin":
            assert parsed.plugin_spec is not None
            return import_symbol(parsed.plugin_spec)

        if parsed.scheme not in registry_map:
            known = ", ".join(sorted(registry_map)) or "(none)"
            raise ProviderConfigError(
                f"Unknown {role} provider scheme {parsed.scheme!r} in {parsed.raw!r}. "
                f"Registered schemes: {known} (or use plugin://module.path:ClassName)."
            )
        entry = registry_map[parsed.scheme]
        if isinstance(entry, str):
            return import_symbol(entry)
        return entry

    def create_board(
        self,
        uri: str,
        *,
        root: pathlib.Path | str | None = None,
        **kwargs: Any,
    ) -> TaskBoardProvider:
        """Instantiate and validate a `TaskBoardProvider` from a URI."""
        parsed = parse_provider_uri(uri)
        factory = self._resolve_factory(parsed, self._board_schemes, "board")
        root_path = pathlib.Path(root) if root is not None else None
        try:
            instance = _instantiate_provider(factory, parsed, root=root_path, **kwargs)
        except ProviderConfigError:
            raise
        except Exception as exc:
            raise ProviderConfigError(
                f"Failed to instantiate board provider for {uri!r}: {exc}"
            ) from exc

        if not isinstance(instance, TaskBoardProvider):
            missing = _missing_protocol_members(instance, TaskBoardProvider)
            raise ProviderConfigError(
                f"Provider from {uri!r} ({type(instance).__name__}) does not implement "
                f"TaskBoardProvider; missing methods: {missing}"
            )
        return instance

    def create_coordinator(
        self,
        uri: str,
        *,
        root: pathlib.Path | str | None = None,
        **kwargs: Any,
    ) -> LeaseCoordinator:
        """Instantiate and validate a `LeaseCoordinator` from a URI."""
        parsed = parse_provider_uri(uri)
        factory = self._resolve_factory(parsed, self._coordinator_schemes, "coordinator")
        root_path = pathlib.Path(root) if root is not None else None
        try:
            instance = _instantiate_provider(factory, parsed, root=root_path, **kwargs)
        except ProviderConfigError:
            raise
        except Exception as exc:
            raise ProviderConfigError(
                f"Failed to instantiate lease coordinator for {uri!r}: {exc}"
            ) from exc

        if not isinstance(instance, LeaseCoordinator):
            missing = _missing_protocol_members(instance, LeaseCoordinator)
            raise ProviderConfigError(
                f"Provider from {uri!r} ({type(instance).__name__}) does not implement "
                f"LeaseCoordinator; missing methods: {missing}"
            )
        return instance

    def create_delivery(
        self,
        uri: str,
        *,
        root: pathlib.Path | str | None = None,
        **kwargs: Any,
    ) -> DeliveryProvider:
        """Instantiate and validate a `DeliveryProvider` from a URI."""
        parsed = parse_provider_uri(uri)
        factory = self._resolve_factory(parsed, self._delivery_schemes, "delivery")
        root_path = pathlib.Path(root) if root is not None else None
        try:
            instance = _instantiate_provider(factory, parsed, root=root_path, **kwargs)
        except ProviderConfigError:
            raise
        except Exception as exc:
            raise ProviderConfigError(
                f"Failed to instantiate delivery provider for {uri!r}: {exc}"
            ) from exc

        if not isinstance(instance, DeliveryProvider):
            missing = _missing_protocol_members(instance, DeliveryProvider)
            raise ProviderConfigError(
                f"Provider from {uri!r} ({type(instance).__name__}) does not implement "
                f"DeliveryProvider; missing methods: {missing}"
            )
        return instance

    def create_ci(
        self,
        uri: str,
        *,
        root: pathlib.Path | str | None = None,
        **kwargs: Any,
    ) -> CiProvider:
        """Instantiate and validate a `CiProvider` from a URI."""
        parsed = parse_provider_uri(uri)
        factory = self._resolve_factory(parsed, self._ci_schemes, "ci")
        root_path = pathlib.Path(root) if root is not None else None
        try:
            instance = _instantiate_provider(factory, parsed, root=root_path, **kwargs)
        except ProviderConfigError:
            raise
        except Exception as exc:
            raise ProviderConfigError(
                f"Failed to instantiate CI provider for {uri!r}: {exc}"
            ) from exc

        if not isinstance(instance, CiProvider):
            missing = _missing_protocol_members(instance, CiProvider)
            raise ProviderConfigError(
                f"Provider from {uri!r} ({type(instance).__name__}) does not implement "
                f"CiProvider; missing methods: {missing}"
            )
        return instance


def resolve_provider_uris(
    root: pathlib.Path | str | None = None,
    *,
    env: Mapping[str, str] | None = None,
) -> tuple[str, str]:
    """
    Resolve `(board_uri, coordinator_uri)` using canonical precedence:
      1. Environment variables `HARNESS_BOARD` and `HARNESS_COORDINATOR`
      2. `.harness/local.json` (`board_uri` / `coordinator_uri` or `providers.{board,coordinator}`)
      3. Zero-DB defaults (`markdown://docs/tasks`, `git://origin`)
    """
    environ = os.environ if env is None else env
    local_board: str | None = None
    local_coord: str | None = None

    if root is not None:
        cfg_path = pathlib.Path(root) / LOCAL_CONFIG_REL
        if cfg_path.is_file():
            try:
                data = json.loads(cfg_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as exc:
                raise ProviderConfigError(f"Failed to parse {cfg_path}: {exc}") from exc
            if isinstance(data, dict):
                providers_cfg = data.get("providers")
                if isinstance(providers_cfg, dict):
                    local_board = providers_cfg.get("board")
                    local_coord = providers_cfg.get("coordinator")
                local_board = data.get("board_uri") or local_board
                local_coord = data.get("coordinator_uri") or local_coord

    board_uri = environ.get(ENV_BOARD_URI) or local_board or DEFAULT_BOARD_URI
    coord_uri = environ.get(ENV_COORDINATOR_URI) or local_coord or DEFAULT_COORDINATOR_URI
    return board_uri, coord_uri


def resolve_delivery_and_ci_uris(
    root: pathlib.Path | str | None = None,
    *,
    env: Mapping[str, str] | None = None,
) -> tuple[str, str]:
    """
    Resolve `(delivery_uri, ci_uri)` using canonical precedence:
      1. Environment variables `HARNESS_DELIVERY` and `HARNESS_CI`
      2. `.harness/local.json` (`delivery_uri` / `ci_uri` or `providers.{delivery,ci}`)
      3. Built-in defaults (`github://`, `github://`)
    """
    environ = os.environ if env is None else env
    local_delivery: str | None = None
    local_ci: str | None = None

    if root is not None:
        cfg_path = pathlib.Path(root) / LOCAL_CONFIG_REL
        if cfg_path.is_file():
            try:
                data = json.loads(cfg_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as exc:
                raise ProviderConfigError(f"Failed to parse {cfg_path}: {exc}") from exc
            if isinstance(data, dict):
                providers_cfg = data.get("providers")
                if isinstance(providers_cfg, dict):
                    local_delivery = providers_cfg.get("delivery")
                    local_ci = providers_cfg.get("ci")
                local_delivery = data.get("delivery_uri") or local_delivery
                local_ci = data.get("ci_uri") or local_ci

    delivery_uri = environ.get(ENV_DELIVERY_URI) or local_delivery or DEFAULT_DELIVERY_URI
    ci_uri = environ.get(ENV_CI_URI) or local_ci or DEFAULT_CI_URI
    return delivery_uri, ci_uri


_DEFAULT_REGISTRY = PluginRegistry()


def default_registry() -> PluginRegistry:
    """Return the shared default `PluginRegistry` instance."""
    return _DEFAULT_REGISTRY


def load_board_provider(
    uri: str | None = None,
    *,
    root: pathlib.Path | str | None = None,
    registry: PluginRegistry | None = None,
    **kwargs: Any,
) -> TaskBoardProvider:
    """Convenience helper to resolve and instantiate the configured `TaskBoardProvider`."""
    resolved_uri = uri or resolve_provider_uris(root=root)[0]
    reg = registry or _DEFAULT_REGISTRY
    return reg.create_board(resolved_uri, root=root, **kwargs)


def load_lease_coordinator(
    uri: str | None = None,
    *,
    root: pathlib.Path | str | None = None,
    registry: PluginRegistry | None = None,
    **kwargs: Any,
) -> LeaseCoordinator:
    """Convenience helper to resolve and instantiate the configured `LeaseCoordinator`."""
    resolved_uri = uri or resolve_provider_uris(root=root)[1]
    reg = registry or _DEFAULT_REGISTRY
    return reg.create_coordinator(resolved_uri, root=root, **kwargs)


def load_delivery_provider(
    uri: str | None = None,
    *,
    root: pathlib.Path | str | None = None,
    registry: PluginRegistry | None = None,
    env: Mapping[str, str] | None = None,
    **kwargs: Any,
) -> DeliveryProvider:
    """Convenience helper to resolve and instantiate the configured `DeliveryProvider`."""
    resolved_uri = uri or resolve_delivery_and_ci_uris(root=root, env=env)[0]
    reg = registry or _DEFAULT_REGISTRY
    return reg.create_delivery(resolved_uri, root=root, **kwargs)


def load_ci_provider(
    uri: str | None = None,
    *,
    root: pathlib.Path | str | None = None,
    registry: PluginRegistry | None = None,
    env: Mapping[str, str] | None = None,
    **kwargs: Any,
) -> CiProvider:
    """Convenience helper to resolve and instantiate the configured `CiProvider`."""
    resolved_uri = uri or resolve_delivery_and_ci_uris(root=root, env=env)[1]
    reg = registry or _DEFAULT_REGISTRY
    return reg.create_ci(resolved_uri, root=root, **kwargs)

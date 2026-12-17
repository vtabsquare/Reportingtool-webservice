"""Reporting Service boundary used by both Desktop and Web clients.

The module deliberately keeps the existing VTAB project/report definition intact.
It validates and sanitizes a snapshot, then delegates the transactional publish to
Supabase/PostgreSQL.  No service-role credential is required by the Desktop app.
"""
from __future__ import annotations

import copy
import hashlib
import json
import math
import os
import tempfile
import threading
import time
from collections import OrderedDict
from pathlib import Path
from typing import Any


SERVICE_API_VERSION = "v1"
REPORT_SCHEMA_VERSION = "1.0"
MAX_REPORT_BYTES = int(os.environ.get("VTAB_MAX_REPORT_BYTES", 25 * 1024 * 1024))
PUBLISH_ROLES = {"Admin", "Member", "Contributor"}
_SECRET_KEYS = {
    "password", "passwd", "pwd", "secret", "clientsecret", "client_secret",
    "accesstoken", "access_token", "refreshtoken", "refresh_token", "apikey",
    "api_key", "credentials", "credential",
}

_SECURITY_CACHE_TTL = max(1, int(os.environ.get("VTAB_SECURITY_CACHE_TTL_SECONDS", "300")))
_AUTH_CACHE_MAX = max(32, int(os.environ.get("VTAB_AUTH_CACHE_MAX", "1024")))
_AUTH_CACHE: OrderedDict[str, tuple[float, dict[str, Any]]] = OrderedDict()
_AUTH_CACHE_LOCK = threading.Lock()
_HYDRATED_CACHE_MAX = max(8, int(os.environ.get("VTAB_HYDRATED_CACHE_MAX", "64")))
_HYDRATED_CACHE: OrderedDict[tuple[Any, ...], tuple[float, dict[str, Any]]] = OrderedDict()
_HYDRATED_CACHE_LOCK = threading.Lock()
_HYDRATION_LOCKS: dict[tuple[Any, ...], threading.Lock] = {}


def _token_cache_key(access_token: str) -> str:
    return hashlib.sha256(access_token.encode("utf-8")).hexdigest()


def clear_service_runtime_caches() -> None:
    """Clear bounded process caches used by the high-frequency viewer path."""
    with _AUTH_CACHE_LOCK:
        _AUTH_CACHE.clear()
    with _HYDRATED_CACHE_LOCK:
        _HYDRATED_CACHE.clear()
        _HYDRATION_LOCKS.clear()


_CACHE_INVALIDATOR: Any = None


def register_cache_invalidator(fn: Any) -> None:
    global _CACHE_INVALIDATOR
    _CACHE_INVALIDATOR = fn


def invalidate_report_cache(report_id: str) -> None:
    """Purge in-memory definition, hydrated snapshot, RLS, and DuckDB caches for a report."""
    if _CACHE_INVALIDATOR:
        try:
            _CACHE_INVALIDATOR(report_id)
        except Exception as error:
            print(f"VTAB registered cache invalidator error: {error}", flush=True)
    clear_service_runtime_caches()
    try:
        from .rls_runtime import clear_rls_cache
        clear_rls_cache()
    except Exception:
        pass
    try:
        from .semantic_engine import clear_cache
        clear_cache()
    except Exception:
        pass


class ServiceValidationError(ValueError):
    """Raised when a desktop report cannot safely be published."""


class ServiceConflictError(ServiceValidationError):
    """Raised when publishing would replace a report without confirmation."""


def _anon_client(access_token: str | None = None):
    url = os.environ.get("VITE_SUPABASE_URL", "")
    key = os.environ.get("VITE_SUPABASE_ANON_KEY", "")
    if not url or not key:
        raise RuntimeError("Reporting Service is not configured. Set VITE_SUPABASE_URL and VITE_SUPABASE_ANON_KEY.")
    from supabase import create_client

    client = create_client(url, key)
    if access_token:
        client.postgrest.auth(access_token)
    return client


def authenticate(access_token: str) -> dict[str, Any]:
    """Validate a Supabase access token with the auth service (not by decoding it)."""
    if not access_token:
        raise PermissionError("Sign in to the Reporting Service first.")
    cache_key = _token_cache_key(access_token)
    now = time.monotonic()
    with _AUTH_CACHE_LOCK:
        cached = _AUTH_CACHE.get(cache_key)
        if cached and now - cached[0] < _SECURITY_CACHE_TTL:
            _AUTH_CACHE.move_to_end(cache_key)
            return dict(cached[1])
        if cached:
            _AUTH_CACHE.pop(cache_key, None)
    try:
        response = _anon_client().auth.get_user(access_token)
    except Exception as error:
        raise PermissionError("Your Reporting Service session is invalid or expired. Sign in again.") from error
    user = getattr(response, "user", None)
    user_id = str(getattr(user, "id", "") or "")
    if not user_id:
        raise PermissionError("Your Reporting Service session is invalid or expired. Sign in again.")
    verified = {"id": user_id, "email": getattr(user, "email", None)}
    with _AUTH_CACHE_LOCK:
        _AUTH_CACHE[cache_key] = (now, verified)
        _AUTH_CACHE.move_to_end(cache_key)
        while len(_AUTH_CACHE) > _AUTH_CACHE_MAX:
            _AUTH_CACHE.popitem(last=False)
    return dict(verified)


def _key_token(value: Any) -> str:
    return str(value or "").replace("-", "").replace(" ", "").lower()


def _sanitize(value: Any) -> Any:
    if isinstance(value, list):
        return [_sanitize(item) for item in value]
    if not isinstance(value, dict):
        return value
    clean: dict[str, Any] = {}
    for key, item in value.items():
        if _key_token(key) in _SECRET_KEYS:
            continue
        clean[key] = _sanitize(item)
    return clean


def _optimize_base64_image(b64_str: str, max_dimension: int = 1920, quality: int = 85) -> str:
    """Compress and downscale oversized inline base64 images before cloud publish.

    Preserves small images (<= 150 KB) without recompression.
    Converts oversized uncompressed PNGs into high-quality WebP or JPEG.
    Safely falls back to the original string if PIL is unavailable or parsing fails.
    """
    if not isinstance(b64_str, str) or not b64_str.startswith("data:image"):
        return b64_str
    try:
        import base64
        from io import BytesIO
        from PIL import Image

        parts = b64_str.split(",", 1)
        if len(parts) != 2:
            return b64_str
        raw = base64.b64decode(parts[1])
        if len(raw) <= 150 * 1024:
            return b64_str
        img = Image.open(BytesIO(raw))
        w, h = img.size
        if max(w, h) > max_dimension:
            scale = max_dimension / max(w, h)
            new_w, new_h = max(1, int(w * scale)), max(1, int(h * scale))
            img = img.resize((new_w, new_h), Image.Resampling.LANCZOS)
        out = BytesIO()
        if img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info):
            img.save(out, format="WEBP", quality=quality)
            mime = "image/webp"
        else:
            if img.mode != "RGB":
                img = img.convert("RGB")
            img.save(out, format="JPEG", quality=quality, optimize=True)
            mime = "image/jpeg"
        opt_bytes = out.getvalue()
        if len(opt_bytes) < len(raw):
            return f"data:{mime};base64," + base64.b64encode(opt_bytes).decode("ascii")
    except Exception:
        pass
    return b64_str


def _optimize_report_images(project: dict[str, Any]) -> None:
    """Optimize embedded report background and visual images."""
    report = project.get("report")
    if not isinstance(report, dict):
        return
    for page in report.get("pages", []) or []:
        if not isinstance(page, dict):
            continue
        settings = page.get("settings")
        if isinstance(settings, dict) and "backgroundImage" in settings:
            settings["backgroundImage"] = _optimize_base64_image(settings["backgroundImage"])
        for visual in page.get("visuals", []) or []:
            if isinstance(visual, dict) and "imageSrc" in visual:
                visual["imageSrc"] = _optimize_base64_image(visual["imageSrc"])


def prepare_report_snapshot(project: dict[str, Any]) -> dict[str, Any]:
    """Validate the common report definition and remove inline credentials."""
    if not isinstance(project, dict):
        raise ServiceValidationError("Report definition must be a JSON object.")
    report = project.get("report")
    model = project.get("model")
    if not isinstance(report, dict):
        raise ServiceValidationError("The project does not contain a report definition.")
    if not isinstance(model, dict):
        raise ServiceValidationError("The project does not contain a Unified Data Model.")
    pages = report.get("pages")
    if not isinstance(pages, list) or not pages:
        raise ServiceValidationError("Add at least one report page before publishing.")
    page_ids: set[str] = set()
    visual_ids: set[str] = set()
    for index, page in enumerate(pages, start=1):
        if not isinstance(page, dict) or "visuals" not in page or not isinstance(page.get("visuals"), list):
            raise ServiceValidationError(f"Report page {index} has an invalid visual definition.")
        page_id = str(page.get("id") or "").strip()
        if not page_id:
            raise ServiceValidationError(f"Report page {index} is missing its persistent page id.")
        if page_id in page_ids:
            raise ServiceValidationError(f"Report page {index} duplicates page id {page_id}.")
        page_ids.add(page_id)
        settings = page.get("settings")
        if settings is not None and not isinstance(settings, dict):
            raise ServiceValidationError(f"Report page {index} has invalid page settings.")
        for visual_index, visual in enumerate(page["visuals"], start=1):
            if not isinstance(visual, dict):
                raise ServiceValidationError(f"Visual {visual_index} on report page {index} is invalid.")
            visual_id = str(visual.get("id") or "").strip()
            if not visual_id:
                raise ServiceValidationError(f"Visual {visual_index} on report page {index} is missing its persistent visual id.")
            if visual_id in visual_ids:
                raise ServiceValidationError(f"Visual id {visual_id} is duplicated in the report definition.")
            visual_ids.add(visual_id)
            if not isinstance(visual.get("bindings"), dict) or not isinstance(visual.get("format"), dict):
                raise ServiceValidationError(f"Visual {visual_id} is missing its data bindings or formatting definition.")
            geometry = [visual.get(key) for key in ("x", "y", "w", "h")]
            if any(isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) for value in geometry):
                raise ServiceValidationError(f"Visual {visual_id} has invalid x/y/width/height geometry.")
            if visual["w"] <= 0 or visual["h"] <= 0:
                raise ServiceValidationError(f"Visual {visual_id} must have a positive width and height.")
            if visual.get("geometryVersion") == 2:
                for optional_number in ("rotation", "zIndex"):
                    value = visual.get(optional_number)
                    if value is not None and (isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value)):
                        raise ServiceValidationError(f"Visual {visual_id} has an invalid {optional_number} value.")

    paginated_reports = project.get("paginatedReports") or []
    if not isinstance(paginated_reports, list):
        raise ServiceValidationError("Paginated reports must be an array.")
    paginated_ids: set[str] = set()
    for index, definition in enumerate(paginated_reports, start=1):
        if not isinstance(definition, dict):
            raise ServiceValidationError(f"Paginated report {index} is invalid.")
        definition_id = str(definition.get("id") or "").strip()
        if not definition_id or definition_id in paginated_ids:
            raise ServiceValidationError(f"Paginated report {index} has a missing or duplicate id.")
        paginated_ids.add(definition_id)
        page_definition = definition.get("page") or {}
        if page_definition.get("orientation") not in ("portrait", "landscape"):
            raise ServiceValidationError(f"Paginated report {index} has an invalid orientation.")
        for key in ("widthMm", "heightMm"):
            value = page_definition.get(key)
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0:
                raise ServiceValidationError(f"Paginated report {index} has an invalid {key}.")
        columns = (definition.get("table") or {}).get("columns") or []
        if not isinstance(columns, list):
            raise ServiceValidationError(f"Paginated report {index} has invalid table columns.")
        for column in columns:
            if not isinstance(column, dict) or not str(column.get("field") or "").strip():
                raise ServiceValidationError(f"Paginated report {index} contains an invalid table column.")

    from .storage import strip_project_secrets
    clean = _sanitize(strip_project_secrets(copy.deepcopy(project)))
    for k in ("report_json", "model_json", "transform_json", "security_json"):
        clean.pop(k, None)
    _optimize_report_images(clean)
    encoded = json.dumps(clean, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    if len(encoded) > MAX_REPORT_BYTES:
        raise ServiceValidationError(
            f"Report definition is {len(encoded) / 1024 / 1024:.1f} MB; the service limit is "
            f"{MAX_REPORT_BYTES / 1024 / 1024:.0f} MB. Publish large data through object storage."
        )
    return clean


def _extract_sheet_name(config: Any) -> str:
    """Extract a worksheet title from a Google Sheets sourceConfig/mapping dict."""
    if not isinstance(config, dict):
        return ""
    direct = str(config.get("sheet") or config.get("sheetName") or config.get("sheet_name") or "").strip()
    if direct:
        return direct
    sheet_range = str(config.get("sheetRange") or config.get("sheet_range") or "").strip()
    if "!" in sheet_range:
        return sheet_range.split("!", 1)[0].strip().strip("'\"").replace("''", "'")
    return ""


def _build_manifest_table_entry(
    table_name: str,
    source_object: str,
    query_text: str,
    storage_path: str,
    source_config: Any = None,
) -> dict[str, Any]:
    cfg = source_config if isinstance(source_config, dict) else {}
    sheet_name = _extract_sheet_name(cfg)
    table_url = str(cfg.get("url") or "").strip()
    entry: dict[str, Any] = {
        "modelTable": table_name,
        "sourceObject": str(source_object or sheet_name or "").strip(),
        "query": str(query_text or ""),
        "managedStoragePath": storage_path or None,
    }
    if sheet_name:
        entry["sheet"] = sheet_name
    if cfg.get("sheetRange"):
        entry["sheetRange"] = str(cfg.get("sheetRange"))
    if table_url:
        entry["url"] = table_url
    return entry


def enrich_source_manifest(definition: dict[str, Any]) -> dict[str, Any]:
    """Return a copy of sourceManifest enriched with per-table sourceConfig metadata."""
    manifest = copy.deepcopy((definition or {}).get("sourceManifest") or {"version": 1, "sources": []})
    model_tables = (definition or {}).get("tables") or {}
    for source in manifest.get("sources") or []:
        if not isinstance(source, dict):
            continue
        source_cfg = source.get("configuration") if isinstance(source.get("configuration"), dict) else {}
        for item in source.get("tables") or []:
            if not isinstance(item, dict):
                continue
            table_name = str(item.get("modelTable") or "").strip()
            table_def = model_tables.get(table_name) if isinstance(model_tables.get(table_name), dict) else {}
            table_cfg = table_def.get("sourceConfig") if isinstance(table_def.get("sourceConfig"), dict) else {}
            if not item.get("sheet"):
                sheet = _extract_sheet_name(item) or _extract_sheet_name(table_cfg)
                if sheet:
                    item["sheet"] = sheet
            if not item.get("sheetRange") and table_cfg.get("sheetRange"):
                item["sheetRange"] = str(table_cfg.get("sheetRange"))
            if not item.get("url"):
                url = str(table_cfg.get("url") or source_cfg.get("url") or "").strip()
                if url:
                    item["url"] = url
            if not item.get("sourceObject") and item.get("sheet"):
                item["sourceObject"] = item["sheet"]
    return manifest


def _attach_source_manifest(snapshot: dict[str, Any]) -> None:
    """Persist non-secret source lineage with the Unified Data Model.

    Desktop projects have evolved through several schema versions, so the
    manifest deliberately reads the known source/query locations without
    removing any existing project fields.  Credentials have already been
    removed by ``prepare_report_snapshot``.
    """
    model = snapshot.setdefault("model", {})
    table_names = list((model.get("tables") or {}).keys())
    transform = snapshot.get("transform") or {}
    queries = transform.get("queries") or snapshot.get("queries") or []
    data_sources = snapshot.get("dataSources") or snapshot.get("sources") or []
    if isinstance(data_sources, dict):
        data_sources = [{"id": key, **(value if isinstance(value, dict) else {"name": str(value)})} for key, value in data_sources.items()]

    sources: list[dict[str, Any]] = []
    source_by_id: dict[str, dict[str, Any]] = {}
    for index, raw in enumerate(data_sources if isinstance(data_sources, list) else []):
        if not isinstance(raw, dict):
            continue
        source_id = str(raw.get("id") or raw.get("name") or f"source-{index + 1}")
        if source_id in source_by_id:
            continue
        entry = {
            "id": source_id,
            "name": str(raw.get("name") or raw.get("displayName") or source_id),
            "type": str(raw.get("type") or raw.get("sourceType") or "unknown"),
            "configuration": _sanitize(raw.get("configuration") or raw.get("config") or {}),
            "tables": [],
        }
        sources.append(entry)
        source_by_id[source_id] = entry

    model_tables = model.get("tables") or {}
    for index, query in enumerate(queries if isinstance(queries, list) else []):
        if not isinstance(query, dict):
            continue
        source_ref = str(query.get("sourceId") or query.get("source") or query.get("sourceType") or f"query-source-{index + 1}")
        source = source_by_id.get(source_ref)
        if source is None:
            source = {
                "id": source_ref,
                "name": str(query.get("sourceName") or query.get("source") or source_ref),
                "type": str(query.get("sourceType") or "unknown"),
                "configuration": _sanitize(query.get("sourceConfig") or {}),
                "tables": [],
            }
            sources.append(source)
            source_by_id[source_ref] = source
        table_name = str(query.get("semanticName") or query.get("outputTable") or query.get("name") or "").strip()
        if table_name:
            table_definition = model_tables.get(table_name) or {}
            inferred_type = str(query.get("sourceType") or table_definition.get("sourceType") or source.get("type") or "unknown").lower()
            storage_path = str(table_definition.get("sourceStoragePath") or "").strip()
            if storage_path and inferred_type in ("", "unknown", "file", "csv", "excel", "json", "parquet", "xml"):
                inferred_type = "managed_file"
            if str(source.get("type") or "unknown").lower() in ("", "unknown", "file"):
                source["type"] = inferred_type
            table_cfg = query.get("sourceConfig") if isinstance(query.get("sourceConfig"), dict) else {}
            if not table_cfg and isinstance(table_definition.get("sourceConfig"), dict):
                table_cfg = table_definition.get("sourceConfig")
            source["tables"].append(
                _build_manifest_table_entry(
                    table_name=table_name,
                    source_object=str(query.get("sourceObject") or query.get("physicalTable") or query.get("physical") or ""),
                    query_text=str(query.get("sourceQuery") or query.get("query") or query.get("sql") or ""),
                    storage_path=storage_path,
                    source_config=_sanitize(table_cfg),
                )
            )

    mapped = {str(item.get("modelTable")) for source in sources for item in source.get("tables", [])}
    for table_name in table_names:
        if table_name not in mapped:
            table = (model.get("tables") or {}).get(table_name) or {}
            source_type = str(table.get("sourceType") or "unknown").lower()
            storage_path = str(table.get("sourceStoragePath") or "").strip()
            if storage_path and source_type in ("", "unknown", "file", "csv", "excel", "json", "parquet", "xml"):
                source_type = "managed_file"
            target_source = next((item for item in sources if item.get("type") == source_type), None)
            if target_source is None:
                target_source = {"id": f"source-{source_type}-{len(sources) + 1}", "name": "Managed files" if source_type == "managed_file" else source_type, "type": source_type, "configuration": {}, "tables": []}
                sources.append(target_source)
            target_source["tables"].append(
                _build_manifest_table_entry(
                    table_name=table_name,
                    source_object=str(table.get("physical") or table.get("physicalName") or table_name),
                    query_text="",
                    storage_path=storage_path,
                    source_config=_sanitize(table.get("sourceConfig") or {}),
                )
            )

    model["sourceManifest"] = {"version": 1, "sources": sources}
    parameters = transform.get("parameters") or snapshot.get("parameters") or model.get("parameters")
    if parameters:
        model["parameters"] = _sanitize(parameters)


def report_definition_hash(project: dict[str, Any]) -> str:
    """Return a stable digest proving the stored definition matches Desktop."""
    canonical = json.dumps(project, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


def hydrate_snapshot_sources(project: dict[str, Any], access_token: str, expires_in: int = 900, skip_auth_check: bool = False) -> dict[str, Any]:
    """Return a reusable hydrated snapshot for concurrent visual queries.

    Authentication is cached separately, while checked snapshots remain scoped
    to the verified user. The returned project is treated as immutable by the
    query and rendering layers; avoiding a deep copy per visual is important for
    large published definitions.
    """
    user = authenticate(access_token) if not skip_auth_check and access_token else {}
    report_id = str(((project or {}).get("report") or {}).get("id") or "").strip()
    tables = (((project or {}).get("model") or {}).get("tables") or {})
    storage_paths = tuple(sorted(
        str(table.get("sourceStoragePath") or "").strip()
        for table in tables.values() if isinstance(table, dict)
    ))
    access_scope = "trusted-route" if skip_auth_check else str(user.get("id") or "")
    cache_key = (report_id, id(project), storage_paths, access_scope)
    now = time.monotonic()
    with _HYDRATED_CACHE_LOCK:
        cached = _HYDRATED_CACHE.get(cache_key)
        if cached and now - cached[0] < _SECURITY_CACHE_TTL:
            _HYDRATED_CACHE.move_to_end(cache_key)
            return cached[1]
        lock = _HYDRATION_LOCKS.setdefault(cache_key, threading.Lock())
    with lock:
        now = time.monotonic()
        with _HYDRATED_CACHE_LOCK:
            cached = _HYDRATED_CACHE.get(cache_key)
            if cached and now - cached[0] < _SECURITY_CACHE_TTL:
                _HYDRATED_CACHE.move_to_end(cache_key)
                return cached[1]
        hydrated = _hydrate_snapshot_sources_uncached(project, access_token, expires_in, skip_auth_check)
        with _HYDRATED_CACHE_LOCK:
            _HYDRATED_CACHE[cache_key] = (now, hydrated)
            _HYDRATED_CACHE.move_to_end(cache_key)
            while len(_HYDRATED_CACHE) > _HYDRATED_CACHE_MAX:
                stale_key, _ = _HYDRATED_CACHE.popitem(last=False)
                _HYDRATION_LOCKS.pop(stale_key, None)
        return hydrated


def _hydrate_snapshot_sources_uncached(project: dict[str, Any], access_token: str, expires_in: int = 900, skip_auth_check: bool = False) -> dict[str, Any]:
    """Download authorized private snapshots to a content-addressed local cache.

    DuckDB's optional HTTP extension is not guaranteed to be present in a packaged
    Desktop or Services runtime.  Downloading through the authenticated Supabase
    client keeps RLS enforcement while making every query use a normal local
    Parquet path.
    """
    snapshot = copy.deepcopy(project)
    report_id = str((snapshot.get("report") or {}).get("id") or "").strip()
    if not report_id:
        raise ServiceValidationError("Published report id is missing from the snapshot.")
    client = _anon_client(access_token) if access_token else _anon_client()
    if not skip_auth_check:
        visible = client.table("published_reports").select("id").eq("id", report_id).limit(1).execute()
        if not getattr(visible, "data", None):
            raise PermissionError("You do not have access to this published report.")
    tables = (snapshot.get("model") or {}).get("tables") or {}
    
    url = os.environ.get("VITE_SUPABASE_URL", "").rstrip("/")
    key = os.environ.get("VITE_SUPABASE_ANON_KEY", "")
    service_role_key = (
        os.environ.get("SUPABASE_SERVICE_ROLE_KEY")
        or os.environ.get("VITE_SUPABASE_SERVICE_ROLE_KEY")
        or ""
    )
    admin_storage = None
    if service_role_key and url:
        try:
            from storage3._sync.client import SyncStorageClient
            admin_storage = SyncStorageClient(
                f"{url}/storage/v1/",
                {"apiKey": service_role_key, "Authorization": f"Bearer {service_role_key}"},
            ).from_("vtab-reports")
        except Exception:
            pass

    if url and key:
        # Build an explicitly viewer-authenticated storage client. Merely
        # applying a token to PostgREST does not update every supabase-py
        # sub-client, so the bearer must be attached to Storage as well.
        from storage3._sync.client import SyncStorageClient
        auth_header = f"Bearer {access_token}" if access_token else f"Bearer {service_role_key or key}"
        sb_storage = SyncStorageClient(
            f"{url}/storage/v1/",
            {"apiKey": key, "Authorization": auth_header},
        )
        storage = sb_storage.from_("vtab-reports")
    else:
        # This fallback supports an injected/configured Supabase client (and
        # keeps local tests independent of a live cloud project). Production
        # deployments are expected to take the explicit branch above.
        client_storage = getattr(client, "storage", None)
        if client_storage is None:
            raise RuntimeError(
                "Reporting Service storage is not configured. Set "
                "VITE_SUPABASE_URL and VITE_SUPABASE_ANON_KEY."
            )
        storage = client_storage.from_("vtab-reports")
    
    # Production servers should point this at persistent local storage (for
    # example /var/lib/vtab/snapshots or a Render persistent disk). Without it,
    # every restart/cold start downloads every Parquet snapshot again.
    configured_cache = os.environ.get("VTAB_SNAPSHOT_CACHE_DIR", "").strip()
    cache_root = Path(configured_cache) if configured_cache else Path(tempfile.gettempdir()) / "vtab-report-snapshots"
    cache_root.mkdir(parents=True, exist_ok=True)
    for table in tables.values():
        if not isinstance(table, dict):
            continue
        storage_path = str(table.get("sourceStoragePath") or "").strip()
        if not storage_path:
            raise ServiceValidationError(
                "This published report has no private data snapshot. Publish it again from Desktop 5.0.15 or newer."
            )
        suffix = Path(storage_path).suffix or ".parquet"
        cache_name = hashlib.sha256(storage_path.encode("utf-8")).hexdigest() + suffix
        cache_path = cache_root / cache_name
        if not cache_path.is_file() or cache_path.stat().st_size == 0:
            payload = None
            clients_to_try = []
            if skip_auth_check and admin_storage is not None:
                clients_to_try = [admin_storage, storage]
            elif admin_storage is not None:
                clients_to_try = [storage, admin_storage]
            else:
                clients_to_try = [storage]

            last_error: Exception | None = None
            for client_target in clients_to_try:
                try:
                    res = client_target.download(storage_path)
                    if isinstance(res, (bytes, bytearray)) and res:
                        payload = res
                        last_error = None
                        break
                except Exception as err:
                    last_error = err

            if last_error is not None or not isinstance(payload, (bytes, bytearray)) or not payload:
                raise RuntimeError(f"Could not download the private data snapshot: {storage_path}") from last_error
            temporary_path: Path | None = None
            try:
                with tempfile.NamedTemporaryFile(dir=cache_root, suffix=".tmp", delete=False) as temporary:
                    temporary.write(bytes(payload))
                    temporary_path = Path(temporary.name)
                try:
                    os.replace(temporary_path, cache_path)
                except PermissionError:
                    if not cache_path.is_file() or cache_path.stat().st_size == 0:
                        raise
            finally:
                if temporary_path and temporary_path.exists():
                    try:
                        temporary_path.unlink(missing_ok=True)
                    except PermissionError:
                        pass
        table["sourceUrl"] = str(cache_path)
    return snapshot


def publish_context(access_token: str) -> dict[str, Any]:
    user = authenticate(access_token)
    result = _anon_client(access_token).rpc("get_vtab_publish_context").execute()
    data = result.data or {}
    if isinstance(data, dict) and data.get("error"):
        raise PermissionError(data["error"])
    return {
        "user": user,
        # Return every visible workspace. The client uses canPublish to disable
        # Viewer destinations, while Contributor/Member roles remain valid.
        "workspaces": data.get("workspaces", []) if isinstance(data, dict) else [],
        "serviceApiVersion": SERVICE_API_VERSION,
        "reportSchemaVersion": REPORT_SCHEMA_VERSION,
    }


def list_workspace_reports(workspace_id: str, access_token: str) -> list[dict[str, Any]]:
    """Return reports visible in one publishable workspace for overwrite detection."""
    context = publish_context(access_token)
    workspace = next((item for item in context["workspaces"] if str(item.get("id")) == workspace_id), None)
    if not workspace:
        raise PermissionError("You are not a member of this workspace.")
    if not workspace.get("canPublish"):
        raise PermissionError("Your workspace role does not include publish permission.")
    response = (
        _anon_client(access_token)
        .table("published_reports")
        .select("id,name,workspace_id,updated_at,current_version_id,semantic_model_id")
        .eq("workspace_id", workspace_id)
        .order("updated_at", desc=True)
        .execute()
    )
    return response.data or []


def _workspace_access(workspace_id: str, access_token: str, require_manage: bool = False, require_semantic_model: bool = False) -> dict[str, Any]:
    """Resolve membership and enforce semantic-model access server-side."""
    user = authenticate(access_token)
    user_id = str(user.get("id") or "")
    from .supabase_store import _admin_client, is_admin_user
    sb = _admin_client()
    workspace = sb.table("workspaces").select("id,name,created_by,is_personal").eq("id", workspace_id).limit(1).execute()
    if not workspace.data:
        raise PermissionError("Workspace not found or you are not a member of this workspace.")
    is_creator = str(workspace.data[0].get("created_by") or "") == user_id
    is_admin = is_admin_user(user_id)
    membership = sb.table("workspace_members").select("role").eq("workspace_id", workspace_id).eq("user_id", user_id).limit(1).execute()
    if not is_creator and not is_admin and not membership.data:
        raise PermissionError("You are not a member of this workspace.")
    role = "Admin" if (is_creator or is_admin) else str(membership.data[0].get("role") or "Viewer")
    author_roles = ("Admin", "Member", "Contributor", "Owner", "Co-Owner")
    if require_manage and role not in author_roles:
        raise PermissionError("Only Co-Owners, Contributors, Members, and Owners are allowed to manage models in this workspace.")
    if require_semantic_model and role == "Viewer":
        raise PermissionError("Viewers are restricted to reports and dashboards. Unified Data Model access is not permitted.")
    return {"id": workspace_id, "role": role}


def list_workspace_semantic_models(workspace_id: str, access_token: str) -> list[dict[str, Any]]:
    """List first-class Unified Data Model assets visible in a workspace."""
    access = _workspace_access(workspace_id, access_token)
    if access.get("role") == "Viewer":
        return []
    client = _anon_client(access_token)
    response = (
        client.table("semantic_models")
        .select("id,workspace_id,report_id,name,description,status,schema_version,created_at,updated_at,current_version_id,metadata")
        .eq("workspace_id", workspace_id)
        .order("updated_at", desc=True)
        .execute()
    )
    models = response.data or []
    report_response = (
        client.table("published_reports")
        .select("id,name,semantic_model_id,updated_at,published_at")
        .eq("workspace_id", workspace_id)
        .execute()
    )
    reports_by_model: dict[str, list[dict[str, Any]]] = {}
    for report in report_response.data or []:
        model_id = str(report.get("semantic_model_id") or "")
        if model_id:
            reports_by_model.setdefault(model_id, []).append(report)
    for model in models:
        metadata = model.pop("metadata", None)
        if not isinstance(metadata, dict):
            metadata = {}
        model["tableCount"] = int(metadata.get("tableCount") or 0)
        model["measureCount"] = int(metadata.get("measureCount") or 0)
        model["relationshipCount"] = int(metadata.get("relationshipCount") or 0)
        model["reports"] = reports_by_model.get(str(model.get("id")), [])
    return models


def get_semantic_model(semantic_model_id: str, access_token: str) -> dict[str, Any]:
    """Return one model definition, version history and connected-report lineage."""
    authenticate(access_token)
    from .supabase_store import _admin_client
    client = _admin_client()
    result = (
        client.table("semantic_models")
        .select("id,workspace_id,report_id,name,description,status,schema_version,created_at,updated_at,current_version_id,definition,metadata")
        .eq("id", semantic_model_id)
        .limit(1)
        .execute()
    )
    rows = result.data or []
    if not rows:
        raise PermissionError("Unified Data Model was not found or you do not have access.")
    model = rows[0]
    workspace_id = str(model.get("workspace_id") or "")
    if workspace_id:
        _workspace_access(workspace_id, access_token, require_semantic_model=True)
    reports = (
        client.table("published_reports")
        .select("id,name,updated_at")
        .eq("semantic_model_id", semantic_model_id)
        .order("updated_at", desc=True)
        .execute()
    )
    model["reports"] = reports.data or []
    versions = (
        client.table("semantic_model_versions")
        .select("id,version_number,change_description,published_at,published_by")
        .eq("semantic_model_id", semantic_model_id)
        .order("version_number", desc=True)
        .execute()
    )
    model["versions"] = [
        {**item, "version": f"1.{max(0, int(item.get('version_number') or 1) - 1)}"}
        for item in (versions.data or [])
    ]
    return model


def update_semantic_model(semantic_model_id: str, payload: dict[str, Any], access_token: str) -> dict[str, Any]:
    """Update safe model metadata without accepting definitions or credentials."""
    current = get_semantic_model(semantic_model_id, access_token)
    _workspace_access(str(current["workspace_id"]), access_token, require_manage=True)
    updates: dict[str, Any] = {
        "name": str(current.get("name") or "").strip(),
        "description": str(current.get("description") or "").strip(),
    }
    if "name" in payload:
        name = str(payload.get("name") or "").strip()
        if not name:
            raise ServiceValidationError("Unified Data Model name is required.")
        if len(name) > 160:
            raise ServiceValidationError("Unified Data Model name must be 160 characters or fewer.")
        updates["name"] = name
    if "description" in payload:
        updates["description"] = str(payload.get("description") or "").strip()[:1000]
    result = _anon_client(access_token).rpc("update_vtab_semantic_model_metadata", {
        "p_semantic_model_id": semantic_model_id,
        "p_name": updates["name"],
        "p_description": updates["description"],
    }).execute()
    data = result.data or {}
    if isinstance(data, dict) and data.get("error"):
        raise PermissionError(data["error"])
    return get_semantic_model(semantic_model_id, access_token)


def publish_report(payload: dict[str, Any], access_token: str, service_base_url: str = "") -> dict[str, Any]:
    user = authenticate(access_token)
    workspace_id = str(payload.get("workspaceId") or "").strip()
    report_name = str(payload.get("reportName") or "").strip()
    desktop_version = str(payload.get("desktopVersion") or "").strip()
    schema_version = str(payload.get("reportSchemaVersion") or REPORT_SCHEMA_VERSION).strip()

    if not workspace_id:
        raise ServiceValidationError("Select a workspace before publishing.")
    if not report_name:
        raise ServiceValidationError("Report name is required.")
    if len(report_name) > 160:
        raise ServiceValidationError("Report name must be 160 characters or fewer.")
    if schema_version != REPORT_SCHEMA_VERSION:
        raise ServiceValidationError(
            f"Report schema {schema_version} is not supported by this service. Supported schema: {REPORT_SCHEMA_VERSION}."
        )

    snapshot = prepare_report_snapshot(payload.get("project") or {})
    _attach_source_manifest(snapshot)
    report = snapshot.setdefault("report", {})
    report_id = str(payload.get("reportId") or report.get("id") or "").strip()
    overwrite = bool(payload.get("overwrite", False))
    existing_reports = list_workspace_reports(workspace_id, access_token)
    existing_by_id = next((item for item in existing_reports if report_id and str(item.get("id")) == report_id), None)
    existing = existing_by_id
    if not existing:
        existing = next((item for item in existing_reports if str(item.get("name") or "").strip().casefold() == report_name.casefold()), None)
    # Re-publishing the same persisted report identity is an update, not a
    # conflicting new report. A name-only collision still requires confirmation.
    if existing and not overwrite and not existing_by_id:
        raise ServiceConflictError(
            f'A report named "{existing.get("name") or report_name}" already exists in this workspace. Confirm Replace to publish the updated version.'
        )
    if existing:
        report_id = str(existing["id"])
    else:
        # A desktop-local id can belong to no report (or a different workspace).
        # Never send that stale id to the transactional RPC for a new publish.
        report_id = ""
    report["name"] = report_name
    report["id"] = report_id or report.get("id")
    snapshot["name"] = report_name
    definition_hash = report_definition_hash(snapshot)

    semantic_model = dict(snapshot.get("model") or {})
    # RLS is a semantic-model capability. Publish role definitions with the
    # model while keeping Services membership assignments outside the report.
    semantic_model["security"] = snapshot.get("security") or {"roles": []}
    model_tables = semantic_model.get("tables") if isinstance(semantic_model.get("tables"), dict) else {}
    model_measures = semantic_model.get("measures") if isinstance(semantic_model.get("measures"), dict) else {}
    model_relationships = semantic_model.get("relationships") if isinstance(semantic_model.get("relationships"), list) else []
    summary_metadata = {
        **(payload.get("metadata") or {}),
        "reportDefinitionHash": definition_hash,
        "pageCount": len(report.get("pages") or []),
        "tableCount": len(model_tables),
        "measureCount": len(model_measures),
        "relationshipCount": len(model_relationships),
        "sourceType": snapshot.get("sourceType") or snapshot.get("dataSourceType"),
    }
    response = _anon_client(access_token).rpc("publish_vtab_report", {
        "p_workspace_id": workspace_id,
        "p_report_id": report_id or None,
        "p_report_name": report_name,
        "p_project_json": snapshot,
        "p_semantic_model": semantic_model,
        "p_metadata": summary_metadata,
        "p_desktop_version": desktop_version,
        "p_schema_version": schema_version,
        "p_change_description": str(payload.get("changeDescription") or "").strip(),
    }).execute()
    data = response.data or {}
    if isinstance(data, dict) and data.get("error"):
        message = data["error"]
        if "permission" in message.lower() or "member" in message.lower():
            raise PermissionError(message)
        raise ServiceValidationError(message)
    if not isinstance(data, dict) or not data.get("report_id"):
        raise RuntimeError("The Reporting Service returned an invalid publish response.")

    report_id = str(data["report_id"])
    model_id = str(data.get("semantic_model_id") or "")
    if model_id:
        try:
            from .supabase_store import _admin_client
            _admin_client().table("semantic_models").update({"name": f"{report_name} Unified Data Model"}).eq("id", model_id).execute()
        except Exception:
            pass
    base = service_base_url.rstrip("/")
    data.update({
        "ok": True,
        "publishStatus": "Published",
        "reportId": report_id,
        "workspaceId": str(data.get("workspace_id") or workspace_id),
        "versionId": str(data.get("version_id") or ""),
        "version": str(data.get("version") or "1.0"),
        "semanticModelId": model_id,
        "semanticModelName": f"{report_name} Unified Data Model",
        "semanticModelVersionId": str(data.get("semantic_model_version_id") or ""),
        "semanticModelVersion": str(data.get("semantic_model_version") or data.get("version") or "1.0"),
        "publishedAt": data.get("published_at"),
        "publishedBy": user.get("email") or user["id"],
        "reportUrl": f"{base}/?workspace=1&report={report_id}" if base else f"/?workspace=1&report={report_id}",
        "serviceApiVersion": SERVICE_API_VERSION,
        "reportSchemaVersion": REPORT_SCHEMA_VERSION,
        "reportDefinitionHash": definition_hash,
    })
    return data


def list_versions(report_id: str, access_token: str) -> list[dict[str, Any]]:
    authenticate(access_token)
    result = _anon_client(access_token).rpc("list_vtab_report_versions", {"p_report_id": report_id}).execute()
    data = result.data or {}
    if isinstance(data, dict) and data.get("error"):
        raise PermissionError(data["error"])
    return data.get("versions", []) if isinstance(data, dict) else []


def restore_version(report_id: str, version_id: str, access_token: str) -> dict[str, Any]:
    authenticate(access_token)
    result = _anon_client(access_token).rpc("restore_vtab_report_version", {
        "p_report_id": report_id,
        "p_version_id": version_id,
    }).execute()
    data = result.data or {}
    if isinstance(data, dict) and data.get("error"):
        raise PermissionError(data["error"])
    return data


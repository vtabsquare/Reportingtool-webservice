"""Refresh routing, credential handling and data routes for the connector platform."""
import io
import json

import pandas as pd
import pytest
from fastapi.testclient import TestClient

from app import connectors, credential_vault, data_bridge, refresh_worker, server, storage, supabase_store


# ---- refresh routing ---------------------------------------------------------

def test_every_new_source_type_is_refreshable():
    assert {"web", "web_api", "azure_blob", "adls_gen2", "s3", "aws_s3", "gcs"} <= data_bridge._CLOUD_SOURCE_TYPES
    assert {"supabase", "supabase_db", "oracle", "oracledb", "databricks", "bigquery", "mongodb"} <= data_bridge._SERVICE_REFRESH_TYPES


@pytest.mark.parametrize("source_type", ["oracle", "oracledb", "databricks", "bigquery", "mongodb"])
def test_source_frame_uses_native_reader(monkeypatch, source_type):
    seen = []
    monkeypatch.setattr(refresh_worker, "read_database_frame", lambda *args: seen.append(args) or pd.DataFrame({"a": [1]}))
    frame = refresh_worker.source_frame(source_type, {"password": "x"}, {"table": "T", "query": "SELECT a FROM t"})
    assert len(frame) == 1 and seen == [(source_type, {"password": "x"}, "SELECT a FROM t")]


def test_source_frame_restores_signed_storage_url(monkeypatch):
    seen = []
    monkeypatch.setattr(refresh_worker, "read_cloud_frame", lambda *args: seen.append(args) or pd.DataFrame({"a": [1]}))
    saved = "https://acct.blob.core.windows.net/data/one.csv?sv=1&sig=secret"
    refresh_worker.source_frame("azure_blob", {"url": saved}, {"url": "https://acct.blob.core.windows.net/data/one.csv"})
    refresh_worker.source_frame("azure_blob", {"url": saved}, {"url": "https://acct.blob.core.windows.net/data/two.csv"})
    refresh_worker.source_frame("azure_blob", {"url": saved}, {"url": "https://other.blob.core.windows.net/data/one.csv"})
    assert [args[1] for args in seen] == [saved, "https://acct.blob.core.windows.net/data/two.csv?sv=1&sig=secret", "https://other.blob.core.windows.net/data/one.csv"]


class _Response(io.BytesIO):
    headers = {"Content-Type": "application/json"}


def test_web_api_request_and_record_path(monkeypatch):
    requests = []
    monkeypatch.setattr(connectors, "_validate_remote_url", lambda _url: None)
    monkeypatch.setattr(connectors, "_open_remote", lambda request, timeout=60: requests.append(request) or _Response(b'{"data":{"items":[{"id":1},{"id":2,"x":"y"}]}}'))
    frame = connectors.read_cloud_frame("web_api", "https://api.example.com/v1", None, {
        "relativePath": "orders", "queryParameters": "status=paid\npage=1", "headers": "X-Team: bi", "bearerToken": "tok", "recordPath": "data.items"})
    assert len(frame) == 2
    assert requests[0].full_url == "https://api.example.com/v1/orders?status=paid&page=1"
    assert requests[0].get_header("Authorization") == "Bearer tok" and requests[0].get_header("X-team") == "bi"


def test_web_api_relative_path_cannot_change_host():
    with pytest.raises(ValueError):
        connectors._web_request_settings("https://api.example.com", {"relativePath": "//evil.example/x"})


# ---- secrets -----------------------------------------------------------------

def test_configuration_stripping_is_recursive_and_keeps_settings():
    config = {"catalog": "main", "httpPath": "/sql/1", "accessToken": "a", "apiKeyName": "api_key", "apiKeyValue": "b", "authMode": "api_key", "connectionMode": "uri",
              "authSource": "admin", "uri": "mongodb://u:p@h/db", "serviceAccountJson": "{}x", "nested": {"password": "c", "list": [{"token": "d", "name": "n"}]},
              "url": "https://b.s3.amazonaws.com/f.csv?X-Amz-Signature=zz"}
    text = json.dumps(storage.strip_sensitive_config(config))
    for secret in ('"a"', '"b"', '"c"', '"d"', "u:p", "zz", "{}x"):
        assert secret not in text
    safe = storage.strip_sensitive_config(config)
    for key in ("catalog", "httpPath", "apiKeyName", "authMode", "connectionMode", "authSource"):
        assert safe[key] == config[key]


@pytest.fixture()
def vault(monkeypatch):
    monkeypatch.setattr(credential_vault, "decrypt_credentials", lambda value: json.loads(value or "{}"))


def _row(config, credentials, source_type="databricks"):
    return {"source_type": source_type, "connection_config": config, "credentials_enc": json.dumps(credentials)}


def test_blank_credential_keeps_saved_value(vault):
    config = {"serverHostname": "h", "catalog": "a"}
    safe, credentials = supabase_store.resolve_connection_secrets(
        {"source_type": "databricks", "connection_config": {**config, "catalog": "b"}, "credentials": {"accessToken": ""}}, _row(config, {"accessToken": "old"}))
    assert safe["catalog"] == "b" and credentials == {"accessToken": "old"}


def test_saved_credential_is_not_sent_to_a_new_server(vault):
    _, credentials = supabase_store.resolve_connection_secrets(
        {"source_type": "databricks", "connection_config": {"serverHostname": "other"}, "credentials": {}}, _row({"serverHostname": "h"}, {"accessToken": "old"}))
    assert credentials == {}


def test_signed_url_is_kept_only_with_credentials(vault):
    signed = "https://acct.blob.core.windows.net/c/a.csv?sig=s"
    safe, credentials = supabase_store.resolve_connection_secrets({"source_type": "azure_blob", "connection_config": {"url": signed}}, None)
    assert "sig" not in safe["url"] and credentials["url"] == signed
    row = _row(safe, credentials, "azure_blob")
    assert supabase_store.resolve_connection_secrets({"source_type": "azure_blob", "connection_config": safe}, row)[1]["url"] == signed
    edited = {"url": "https://acct.blob.core.windows.net/c/b.csv"}
    assert "url" not in supabase_store.resolve_connection_secrets({"source_type": "azure_blob", "connection_config": edited}, row)[1]


def test_changed_sign_in_method_clears_old_secret(vault):
    config = {"url": "https://api.example.com", "authMode": "bearer"}
    payload = {"source_type": "web_api", "connection_config": {**config, "authMode": "none"}, "clear_credentials": ["bearerToken"]}
    assert supabase_store.resolve_connection_secrets(payload, _row(config, {"bearerToken": "t"}, "web_api"))[1] == {}


@pytest.mark.parametrize("value,source_type,expected", [("username_password", "postgresql", "database"), ("oauth_token", "snowflake", "oauth2"), ("anonymous", "google_sheets", "anonymous"), (None, "rest", "api_key"), (None, "databricks", "database")])
def test_authentication_method_satisfies_database_constraint(value, source_type, expected):
    assert supabase_store._authentication_method(value, source_type) == expected


def test_missing_native_query_is_reported_before_saving():
    payload = {"source_type": "databricks", "table_mappings": [{"table": "Orders", "query": ""}]}
    assert "Orders" in server._validate_native_query_mappings(payload)
    payload["table_mappings"][0]["query"] = "SELECT * FROM a.b.c"
    assert server._validate_native_query_mappings(payload) is None


# ---- data routes ---------------------------------------------------------------

@pytest.fixture()
def client(monkeypatch):
    original = server.store.get_project()
    project = {"id": original.get("id"), "name": "Connector test", "model": {"tables": {}, "measures": {}, "relationships": []}, "report": {"pages": []}, "transform": {"queries": []}}
    server.store.save_project(project)
    monkeypatch.setattr(server, "_workspace_user", lambda _authorization: {"id": "local"})
    yield TestClient(server.app)
    server.store.save_project(original)


def _import_orders(client, table="conn600_orders"):
    response = client.post("/api/v1/files/import", files={"file": (f"{table}.csv", b"id,amount\n1,10\n2,20\n", "text/csv")})
    assert response.status_code == 200, response.text
    name = response.json()["table"]
    project = server.store.get_project()
    project["model"]["tables"] = {"Orders": {"physical": name, "columns": {"id": "id", "amount": "amount"}}}
    project["model"]["measures"] = {"Total": "Total = SUM ( Orders[amount] )", "Double": "Double = [Total] * 2"}
    server.store.save_project(project)
    return name


def _rows(table):
    with_connection = server.connect()
    try:
        return with_connection.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0]
    finally:
        with_connection.close()


def test_file_rebind_replaces_rows_and_keeps_the_model(client):
    table = _import_orders(client)
    good = client.post("/api/v1/files/rebind", data={"physicalTable": table}, files={"file": ("new.csv", b"id,amount\n1,1\n2,2\n3,3\n", "text/csv")})
    assert good.status_code == 200, good.text
    assert _rows(table) == 3
    bad = client.post("/api/v1/files/rebind", data={"physicalTable": table}, files={"file": ("bad.csv", b"id,other\n1,1\n", "text/csv")})
    assert bad.status_code == 400 and _rows(table) == 3
    assert "Orders" in server.store.get_project()["model"]["tables"]


def test_reconnect_refresh_and_masked_connections(client, monkeypatch):
    table = _import_orders(client, "conn600_db")
    before = client.get("/api/v1/data/status").json()["sources"][0]
    assert before["physicalTable"] == table and before["refreshable"] is False
    project = server.store.get_project()
    project["dataSources"][0].update({"type": "databricks", "query": "SELECT * FROM orders"})
    server.store.save_project(project)
    monkeypatch.setattr(server, "test_connection", lambda payload: {"ok": True, "message": "ok"})
    monkeypatch.setattr(connectors, "read_database_frame", lambda *_args: pd.DataFrame({"id": [1, 2, 3, 4], "amount": [1, 2, 3, 4]}))
    config = {"serverHostname": "h", "httpPath": "/p", "catalog": "c", "schema": "s", "accessToken": "dapi-top-secret"}
    reconnect = client.post("/api/v1/database/connections/reconnect", json={"tables": [table], "sourceType": "databricks", "name": "DBX", "config": config, "refresh": True})
    assert reconnect.status_code == 200, reconnect.text
    assert _rows(table) == 4
    listed = client.get("/api/v1/database/connections")
    assert "dapi-top-secret" not in listed.text and "DBX" in listed.text
    assert "dapi-top-secret" not in json.dumps(server.store.get_project())
    assert client.post("/api/v1/data/status", json={"tables": [table]}).json()["refreshable"] == 1
    # A failed refresh must leave the active table as it was.
    monkeypatch.setattr(connectors, "read_database_frame", lambda *_args: pd.DataFrame({"id": [1]}))
    assert client.post("/api/v1/data/refresh", json={"tables": [table]}).status_code == 400
    assert _rows(table) == 4


def test_transform_query_rename_updates_measures(client):
    table = _import_orders(client, "conn600_rename")
    project = server.store.get_project()
    project["transform"]["queries"] = [{"id": "q1", "name": "Orders", "source": table, "steps": []}]
    server.store.save_project(project)
    response = client.put("/api/v1/transform/queries/q1/name", json={"name": "Sales Orders"})
    assert response.status_code == 200, response.text
    model = response.json()["project"]["model"]
    assert "Sales Orders" in model["tables"] and "'Sales Orders'[amount]" in model["measures"]["Total"]
    assert client.put("/api/v1/transform/queries/q1/name", json={"name": "a.b"}).status_code == 400


def test_measure_delete_protects_dependents(client):
    _import_orders(client, "conn600_measure")
    assert client.post("/api/v1/measures/delete", json={"name": "Total"}).status_code == 409
    assert client.post("/api/v1/measures/delete", json={"name": "Double"}).status_code == 200
    assert client.post("/api/v1/measures/delete", json={"name": "Total"}).status_code == 200
    assert server.store.get_project()["model"]["measures"] == {}


def test_saved_credentials_need_a_verified_administrator(client, monkeypatch):
    monkeypatch.setattr(server, "_workspace_user", lambda _authorization: {"id": "supabase-cloud-user"})
    monkeypatch.delenv("VTAB_DESKTOP_MODE", raising=False)
    monkeypatch.setattr(server, "service_authenticate", lambda _token: (_ for _ in ()).throw(PermissionError("bad token")))
    assert client.get("/api/v1/database/connections", headers={"Authorization": "Bearer eyJfake"}).status_code == 401
    monkeypatch.setattr(server, "service_authenticate", lambda _token: {"id": "u1"})
    monkeypatch.setattr(supabase_store, "is_admin_user", lambda _id: False)
    assert client.get("/api/v1/database/connections", headers={"Authorization": "Bearer eyJfake"}).status_code == 403


def test_discovery_accepts_new_database_types(client, monkeypatch):
    monkeypatch.setattr(server, "_supabase_user_id_from_token", lambda _authorization: "user-1")
    monkeypatch.setattr(connectors, "list_database_tables", lambda *_args: [])
    for source_type in ("supabase_db", "oracle", "databricks", "bigquery", "mongodb"):
        assert client.post("/api/v1/scheduler/discover-tables", json={"source_type": source_type, "credentials": {}}).status_code == 200

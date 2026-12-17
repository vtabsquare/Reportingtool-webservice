"""Driver-level tests for the connectors added with Desktop 6.0.0."""
import json
import sys
import types
from unittest.mock import MagicMock, Mock

import pytest

from app import connectors


def _cursor_connection(columns, rows):
    cursor = MagicMock()
    cursor.description = [(name,) for name in columns]
    cursor.fetchall.return_value = rows
    connection = MagicMock()
    connection.cursor.return_value = cursor
    return connection, cursor


DATABRICKS = {"serverHostname": "https://adb.example.net/", "httpPath": "/sql/1.0/warehouses/a", "accessToken": "dapi-secret", "catalog": "main", "schema": "sales"}


def test_databricks_sends_catalog_and_schema_and_disables_cloud_fetch(monkeypatch):
    connect = Mock(return_value="connection")
    monkeypatch.setattr("databricks.sql.connect", connect)
    assert connectors._databricks_connect(DATABRICKS) == "connection"
    assert connect.call_args.kwargs == {"server_hostname": "adb.example.net", "http_path": "/sql/1.0/warehouses/a", "access_token": "dapi-secret",
                                        "catalog": "main", "schema": "sales", "use_cloud_fetch": False}


@pytest.mark.parametrize("missing", ["serverHostname", "httpPath", "accessToken", "catalog", "schema"])
def test_databricks_requires_every_field(missing):
    with pytest.raises(ValueError, match="required"):
        connectors._databricks_connect({**DATABRICKS, missing: " "})


def test_databricks_frame_and_error_do_not_expose_the_token(monkeypatch):
    connection, _ = _cursor_connection(["id", "amount"], [(1, 2.5), (2, 3.5)])
    monkeypatch.setattr("databricks.sql.connect", Mock(return_value=connection))
    frame = connectors.read_database_frame("databricks", DATABRICKS, "SELECT * FROM `main`.`sales`.`orders`")
    assert list(frame.columns) == ["id", "amount"] and len(frame) == 2
    connection.close.assert_called_once()
    monkeypatch.setattr("databricks.sql.connect", Mock(side_effect=RuntimeError("denied for dapi-secret")))
    with pytest.raises(ValueError) as error:
        connectors.read_database_frame("databricks", DATABRICKS, "SELECT 1")
    assert "dapi-secret" not in str(error.value)


def test_native_queries_are_read_only():
    with pytest.raises(ValueError):
        connectors.read_database_frame("databricks", DATABRICKS, "DROP TABLE orders")


def test_oracle_supports_service_name_and_sid(monkeypatch):
    connect = Mock()
    monkeypatch.setattr("oracledb.connect", connect)
    base = {"host": "ora", "user": "reader", "password": "pw"}
    connectors._database_connect("oracle", {**base, "serviceName": "SALES"})
    assert connect.call_args.kwargs["service_name"] == "SALES" and connect.call_args.kwargs["port"] == 1521
    connectors._database_connect("oracledb", {**base, "sid": "ORCL", "port": "1522"})
    assert connect.call_args.kwargs["sid"] == "ORCL" and connect.call_args.kwargs["port"] == 1522
    with pytest.raises(ValueError, match="service name"):
        connectors._database_connect("oracle", base)


def test_supabase_uses_postgresql_with_tls(monkeypatch):
    connect = Mock()
    monkeypatch.setattr("psycopg.connect", connect)
    connectors._database_connect("supabase_db", {"host": "db.ref.supabase.co", "database": "postgres", "user": "postgres", "password": "pw"})
    assert connect.call_args.kwargs["sslmode"] == "require"


def test_bigquery_never_uses_ambient_credentials():
    with pytest.raises(ValueError, match="service account"):
        connectors._bigquery_client({"projectId": "p"})
    with pytest.raises(ValueError, match="valid JSON"):
        connectors._bigquery_client({"projectId": "p", "serviceAccountJson": "{not json"})


@pytest.mark.parametrize("query,collection", [("orders", "orders"), ("SELECT * FROM orders;", "orders"), ('SELECT * FROM "shop"."orders"', "orders"),
                                               (json.dumps({"collection": "orders", "filter": {"status": "paid"}}), "orders")])
def test_mongodb_query_forms(query, collection):
    assert connectors._mongodb_query(query)["collection"] == collection


@pytest.mark.parametrize("query", ["", "SELECT * FROM orders WHERE a=1", '{"filter":{}}',
                                   '{"collection":"o","pipeline":[{"$out":"x"}]}', '{"collection":"o","filter":{"$where":"1"}}'])
def test_mongodb_rejects_unsupported_or_writing_queries(query):
    with pytest.raises(ValueError):
        connectors._mongodb_query(query)


def test_mongodb_documents_become_a_table(monkeypatch):
    from bson import Decimal128, ObjectId
    documents = [{"_id": ObjectId(), "total": Decimal128("12.50"), "customer": {"name": "A"}, "tags": ["x"]}, {"_id": ObjectId(), "total": Decimal128("1")}]
    collection = MagicMock()
    collection.find.return_value = iter(documents)
    database = MagicMock()
    database.__getitem__.return_value = collection
    monkeypatch.setattr(connectors, "_mongodb_database", lambda _cfg: database)
    frame = connectors.read_database_frame("mongodb", {"uri": "mongodb://h/db"}, "orders")
    assert len(frame) == 2 and frame["total"].tolist() == [12.5, 1.0]
    assert "customer.name" in frame.columns
    database.client.close.assert_called_once()


def test_databricks_table_navigator_builds_three_part_names(monkeypatch):
    connection, _ = _cursor_connection([], [("sales", "orders", False)])
    monkeypatch.setattr("databricks.sql.connect", Mock(return_value=connection))
    assert connectors.list_database_tables("databricks", DATABRICKS)[0]["query"] == "SELECT * FROM `main`.`sales`.`orders`"
